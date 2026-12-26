---
title: "Sharing One fsync Between Many Writes: Group Commit in KVS"
description: "KVS used to call fsync for every write. Letting concurrent writes share a flush raised SET throughput about 20 times. How it works, and how reads and failed flushes are handled."
date: 2026-12-26T10:00:00+09:00
tags: [go, kvs, performance, fsync, raft]
---

In its durable mode, the key-value store KVS answers a write only after `fsync` has put it on disk. In my [last measurements](/en/posts/2026/10/05/kvs-fsync-raft-performance/), the median `SET` in this mode took 758ms with 200 connections. One disk write takes 3.75ms. KVS handled one write at a time, so the rest was time spent waiting for the writes ahead. Group commit records several concurrent writes with one `fsync`. KVS did not have it then. This post is about what happened after I added it.

With 50 connections, `SET` went from 256–271 a second to 5,424–6,605. The promise that an acknowledged write is on disk has not changed. The code is from [`733849e`](https://github.com/skyoo2003/kvs/tree/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2), v1.3.0.

## Don't hold the lock while waiting for the disk

The key is to let go of the store's lock while waiting for `fsync`. The old version took the store's write lock, wrote to the log, and released the lock when `fsync` finished. For the 3.7ms that `fsync` took, no other write could get in, and no read either.

The new structure splits the work in two.

1. Take the lock, change the memory, and put the log line in a buffer. Release the lock.
2. Outside the lock, wait until the change is on disk.

The second step is [`wait`](https://github.com/skyoo2003/kvs/blob/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2/pkg/kvs/log.go#L412-L438).

```go
for l.synced.Load() < rev {
	switch {
	case l.failure != nil:
		return l.failure
	case l.flushing:
		l.idle.Wait()
	default:
		l.flushLocked()
	}
}
```

`rev` is a number that goes up by one with each write, and `synced` is the last number that is on disk. In this post, a flush means writing the buffered log to the file and finishing its `fsync`. If nobody is flushing, the first write to arrive does it. If someone already is, the write waits for that flush to end. Writes that arrive in the meantime gather in the buffer, and one of the waiting writes wakes up and flushes them all together.

No timer waits on purpose to build a batch. When the disk is slow the batches grow, and a lone write is flushed at once. There is no setting to tune either.

### A batch holds about half the clients

You might expect 50 connections to make batches of 50. In practice a batch holds about half of that. I ran a program that keeps only the structure of `wait` and replaces `fsync` with a 3.7ms sleep. Each client sends its next write as soon as it gets an answer. Because sleep is not exact, a flush really takes about 4.2ms.

| Clients | Writes per second | Writes per flush | Median write time |
|---:|---:|---:|---:|
| 1 | 240 | 1.0 | 4.2ms |
| 2 | 359 | 1.5 | 4.2ms |
| 10 | 1,315 | 5.5 | 8.4ms |
| 50 | 6,022 | 25.3 | 8.4ms |
| 200 | 23,793 | 100.1 | 8.4ms |

When a flush ends, one of the waiting writes starts the next flush right away. The clients that just got their answers are still preparing their next writes, so those go into the flush after that. The clients split into two groups that take turns. A batch is half the clients, and one write takes two flushes.

The KVS numbers are close to this. At 3.7ms per flush, 5,424–6,605 writes a second means 20 to 24 writes in each flush.

Throughput grows almost in proportion to the number of clients, while **latency stops at two flushes.** The number of flushes stays at about 240 a second. Group commit puts more writes in each flush. It does not make the disk faster.

You could also wait on purpose to get everyone into one batch. [`commit_delay`](https://www.postgresql.org/docs/current/runtime-config-wal.html) in PostgreSQL does that, and its default is 0. As the documentation says, the delay is wasted if no other transaction follows. When you don't know how many clients write at once, not waiting is the better choice.

## A read waits only if its value is not on disk

Releasing the lock early creates a new problem. For a moment, the new value is in memory but not on disk. Another client may read it just before the server loses power. After the restart, a value that someone has already seen is gone.

Holding every read until after the flush would be safe, but reads would be slow again. KVS waits only when the value it is about to return is not on disk yet. Each value has the number of the write that made it, so KVS compares that with `synced`. Even during heavy writing, most reads return values that are already on disk, so they do not wait.

## After one failed flush, all writes are refused

When `fsync` returns an error, you cannot tell how much reached the disk. Even if a retry succeeds, you cannot trust that the part that failed before was written. So after a single failure, KVS refuses all writes until it is restarted. A restart reads the log again, so it begins from what is really on disk.

The reason a retry does not help is in the operating system. On Linux, many file systems drop a page whose write failed and mark it clean. The second `fsync` then has nothing to write, and it succeeds. The data is not on disk, but the answer says that it is. PostgreSQL developers made this problem public in 2018, and an [LWN article](https://lwn.net/Articles/752063/) covers it.

This decision matters more with group commit. When one flush fails, the outcome of dozens of writes is unknown at once. All of them get the error. The new values are already in memory. But a read that would return a value not yet on disk has to go through `wait`, so it gets the same error.

## In a cluster, up to 64 writes are proposed together

The cluster leader now handles writes in batches too. Before, it proposed the next write only after a majority had accepted the previous one. Sending 50 at once was no faster than sending them one by one. Now the leader collects up to 64 waiting writes and proposes them together. Raft puts up to 64 entries in a message by default, so one batch travels as one message.

Each write is still one Raft entry. The log format did not change, so nodes can be upgraded one at a time. A batch ends early at a write that changes a key some client is watching with `WATCH`. That way `WATCH` still sees the change.

Batches in a cluster have a problem that a single node does not. The leader works out the writes of a batch in order, so later ones build on the results of earlier ones. If a batch has two `INCR`s, the answer to the second is right only if the first succeeds. So when one write in a batch fails, KVS does not return [the answers after it](https://github.com/skyoo2003/kvs/blob/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2/internal/cluster/cluster.go#L438-L455) either. That includes requests that changed nothing. Their answers may be based on a change that never happened.

## Results

Concurrent writes are about 20 times as fast, and a client that writes alone is as fast as before. I ran the builds from before and after in turn on the same machine. The machine was busy with other work, so read these as ratios.

| Measurement | Before | After |
|---|---:|---:|
| Durable `SET`, 50 connections | 256–271 a second | 5,424–6,605 a second |
| Median `GET` meanwhile | 3.9ms | 0.07–0.10ms |
| Durable write, alone | 3.7ms | 3.7ms |
| Cluster write, 50 at once | 19–23ms | 2.1–2.3ms |
| Cluster write, alone | 22ms | 21–22ms |

Do not put the 758ms from the last post next to this table. That run used memtier with 200 connections and mixed `SET` and `GET` at 1:10. This time I measured `SET` with redis-benchmark on 50 connections, and the median `GET` with 10 more connections reading.

The two rows for a lone writer barely changed. **A client that writes alone gets no faster.** A flush costs the same as before, so there is a gain only when other writes share it. If you look only at a sequential benchmark, this change seems to do nothing.

Group commit does not help if your sequential work is slow. In that case, reduce the number of flushes yourself by putting several commands in an `MSET` or a transaction.

## Testing the tests with deliberate bugs

I put in four bugs on purpose, and the tests caught all of them. The most dangerous bug in a change like this is answering success before the write is on disk. It does not show in normal use, and it even makes performance look better. One of the four answered before the flush, and another let reads skip the wait.

Faking a slow disk takes little code. Wrap the log file's `Sync` so that it does not return until the test allows it. This is shortened from `pkg/kvs/groupcommit_test.go`.

```go
func (d *slowDisk) Sync() error {
	// ... note how far this Sync covers
	d.started <- struct{}{} // say that it has started
	err := <-d.release      // wait until the test lets go
	// ... on success, count everything up to there as on disk
}
```

Now the short moment when a value is in memory but not on disk lasts as long as the test wants. In that state, the tests check that the write does not return. They check that a read of the new value waits and that a read of an old value does not. Sending an error into `release` fakes a failed flush. This is faster than applying heavy load and hoping to hit the moment, and a failure always happens in the same place.

## If you measure it yourself

Before you compare `fsync` times with another program, check that both do the same work. On macOS, Go's `File.Sync` has used `F_FULLFSYNC` [since Go 1.12](https://go.dev/doc/go1.12). It asks the drive to empty its cache too, so it is slower than plain `fsync(2)`. The 3.7ms includes that cost. A program that uses plain `fsync` on the same Mac may be faster. If so, it may not be emptying the drive's cache.

Nor can you apply a laptop's flush time to a server. On server SSDs that protect their cache when the power goes out, a flush is usually shorter. The gain from group commit is smaller by that much. Before you adopt it, measure the time of one flush on the real disk and count how many clients write at once. Going by the sleep experiment above, throughput with several clients is about `(clients / 2) / flush time`. For a lone client it is `1 / flush time`.

## Wrapping up

The code that shares a flush is about forty lines, `wait` and `flushLocked` together. The rest of the work was in three places. Reads must not return values that are not on disk yet. The behavior after a failed flush had to be decided. And tests had to catch a write that answers before its flush.

The code is in [#299](https://github.com/skyoo2003/kvs/pull/299) and [#300](https://github.com/skyoo2003/kvs/pull/300), and the measurements are in the [performance documentation](https://github.com/skyoo2003/kvs/blob/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2/website/content/docs/performance.md).
