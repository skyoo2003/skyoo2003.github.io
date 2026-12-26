---
title: "Torn Write or Damage? Deciding Which Log Data Is Safe to Drop"
description: "How KVS changed its log format to tell a write cut short by a crash from damage to acknowledged data, and tested it by cutting and flipping the log at every byte."
date: 2026-12-26T11:00:00+09:00
tags: [go, kvs, storage, durability, testing]
---

An append log is a log that adds each write to the end of a file. Suppose a store that uses one restarts and finds a part it cannot read. If the power went out during the last write, that fragment can be dropped. The write had not been acknowledged yet. If the disk was damaged, it must not be dropped. Cutting the log there also loses writes that were acknowledged.

The key-value store KVS could not tell the two apart. Its [first log format](/en/posts/2026/10/03/kvs-append-log-raft/) was one JSON record per line. When it met a line it could not read, it stopped and dropped the rest. One flipped bit near the start of the log lost everything after it, and it looked like a normal recovery after a crash.

The code in this post is from [`733849e`](https://github.com/skyoo2003/kvs/tree/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2), v1.3.0.

## A checksum is not enough

A checksum tells you that a record is broken, but not why. A record that was only half written fails its checksum, and so does one that was damaged later.

The clue is in the order. KVS starts a flush only after the previous one has finished. So if one batch follows another, the earlier one was already completely on disk. That gave me these rules.

- If the broken batch is the last one in the log, treat it as a write cut short by a crash. Drop it and start.
- If another batch follows the broken one, acknowledged data is damaged. Refuse to start.

## Each flush is one batch

For these rules, the log has to show where each flush begins and ends. The new format puts everything written by one flush into one batch, with a 20-byte header in front.

| Order | Content | Size |
|---:|---|---:|
| 1 | Start mark (`0xff`, `kvs`) | 4 bytes |
| 2 | Length of the records | 8 bytes |
| 3 | CRC-32C of the records | 4 bytes |
| 4 | CRC-32C of the header | 4 bytes |
| 5 | The records | varies |

The first byte, `0xff`, never appears in UTF-8 text. The records are JSON, so they cannot contain it. Logs from before the change start with `{`, so the first byte is enough to tell the formats apart.

The header has a checksum of its own because of the length. If the length is broken, you cannot tell where the next batch starts. When the header is right, KVS trusts the length and jumps to the next position. When the header is broken, it searches for `0xff` and looks for an intact header further on. If there is even one, the log is damaged.

A transaction goes into one batch as a whole. In the old format, a transaction cut in the middle came back half applied. That problem is gone too.

### What the file looks like

This is a log with one key, shown with `xxd`. You can see two batches.

```text
00000000: ff6b 7673 0000 0000 0000 0000 0000 0000  .kvs............
00000010: 175a ba14 ff6b 7673 0000 0000 0000 003d  .Z...kvs.......=
00000020: cfe9 48b1 9aca adaa 7b22 6f70 223a 2273  ..H.....{"op":"s
00000030: 6574 222c 226b 6579 223a 226b 222c 2276  et","key":"k","v
```

The first 20 bytes are a batch of length 0. The batch with the `SET` starts at the next `ff6b 7673`. Its length, `3d`, is 61 bytes. Only the header is binary, and the records are still readable JSON. If something goes wrong, you can open the file in an editor and see what is in it. The next section explains the empty batch.

## A compacted log is sealed

When the log gets long, KVS rewrites it with only the current state. It finishes the new file before it swaps it with the old one, so that part can never be cut short by a crash. If it is cut short, it is damaged.

The rules above cannot detect this case, so I put an **empty batch** at the end of the rewritten part. This empty batch is the seal. If KVS finds a broken spot before it reaches the seal, it refuses to start, even if that is the last batch. The [code that decides](https://github.com/skyoo2003/kvs/blob/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2/pkg/kvs/log.go#L307-L324) is short.

```go
switch {
case !sealed:
	return fmt.Errorf(refusal, l.path, at)
case follows:
	return fmt.Errorf(refusal+", or keep a copy of the file and cut it to %d bytes ...", l.path, at, at)
}
log.Printf("kvs: %s ends in a write that a crash cut short, dropping its %d bytes", l.path, size-at)
```

When KVS refuses, it does not touch the file. If it cleaned up the log while starting, the next start would find neither the traces of the damage nor the data. The error tells you to restore from a backup. It also says at how many bytes to cut the file if you want to keep only what came before the damage. If the damage is before the seal, it does not offer that.

I broke the file from the `xxd` output by hand and opened it. This is how KVS decided.

| How I broke it | Result |
|---|---|
| Cut 10 bytes off the end | Starts. Logs that it dropped 71 bytes |
| Flipped one bit in the last batch | Starts. Logs that it dropped 81 bytes |
| Flipped the same bit, with one more batch after it | **Refuses** |
| Flipped one bit in the seal | **Refuses** |
| Cut in the middle of the seal | **Refuses** |

In the second and third rows, exactly the same byte is broken. The only difference is what follows it.

## What other stores do

This is how Redis, RocksDB, and SQLite handle the same situation.

| Store | The end is cut short | The middle is broken |
|---|---|---|
| [Redis AOF](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/) | By default, cuts it off and starts | Refuses to start and points you to `redis-check-aof` |
| [RocksDB WAL](https://github.com/facebook/rocksdb/wiki/WAL-Recovery-Modes) | You choose a recovery mode | You choose a recovery mode |
| [SQLite WAL](https://www.sqlite.org/fileformat2.html) | Reads only up to the last valid frame | Checksums are cumulative, so every later frame is invalid |

RocksDB has four modes and lets you choose. One of them ignores errors at the end of the log. Its documentation calls this a heuristic, because the system cannot tell damage at the end of the log from an incomplete write. If you can fetch the data again from a replica, a mode that keeps everything up to a consistent point and starts may be right. If it is your only copy, the store should stop and ask a person.

For the same damage, the right answer depends on whether you have another copy. Find out which one your store does by default, and whether that suits you, before you have an accident.

## Testing every byte

With a small log, you can break every byte position one at a time. A test that breaks only a few chosen places easily misses the boundaries.

- Cut the log at every byte. Before the seal, KVS must refuse. After it, exactly the writes that finished before the cut must come back.
- At every byte, flip one bit, flip the whole byte, and fill 20 bytes with zeros from there. In the last batch, KVS must return to the state before it. Anywhere earlier, it must refuse.

I added the zeros because a crash can leave holes too. The operating system writes pages to disk in no fixed order. A later page may be on disk while an earlier one is still empty.

There are two crash tests as well. One kills a writing process with `kill -9` 15 times and checks that every acknowledged write is there. But when a process is killed, data that was never synced stays in the page cache of the operating system. **A `kill -9` test does not catch a missing `fsync`.**

So the other test wraps the file and remembers how far `Sync` has covered. It cuts the rest at a random point and makes holes in it, to imitate a power failure. If I delete the `Sync` call from the code, this test fails. The two tests take about 3 seconds together.

This is the part in `pkg/kvs/crash_test.go` that imitates the power failure.

```go
left := append([]byte(nil), f.written...)
loose := left[f.synced:] // the part Sync has not covered
cut, hole := rand.IntN(len(loose)+1), rand.IntN(len(loose))
clear(loose[hole:min(hole+64, len(loose))])
return left[:f.synced+cut]
```

It leaves everything that `Sync` covered alone, and cuts and punches holes anywhere after that. The test repeats this power failure 200 times while writes go on. Each time it reads the log again and checks that no acknowledged number is missing. This is weaker than cutting the power of a virtual machine, but it finishes in seconds, so CI can run it every time. If you can wrap the interface that writes to the file, you can use this method for other storage code.

## Damage in the last batch still looks like a crash

If the last batch is damaged later, KVS still takes it for a crash and drops it. In the file, the two look exactly the same. If even one more write follows, the damage is caught.

Writes cut short by a crash are common, and a server that refused to start every time would be unusable. So I chose to drop the batch and to log how many bytes were dropped.

The new format also makes it harder to go back. An older version cannot open a data directory that the new version has opened. If you might need to go back, make a backup before you upgrade.

## Wrapping up

If you design your own file format, a checksum is not enough. Decide first what to do when you find a broken spot. Then the format will contain the information you need to tell which data can be dropped. KVS looks at whether another batch follows and whether the seal is there.

The changes are in [#319](https://github.com/skyoo2003/kvs/pull/319) and [#326](https://github.com/skyoo2003/kvs/pull/326).
