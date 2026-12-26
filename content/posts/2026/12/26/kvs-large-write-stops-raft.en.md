---
title: "One Write Stopped the Cluster: Large Entries in a Raft Log"
description: "One 128 MiB write stopped every write in a three-node KVS cluster. The cause was quadratic time in the Raft message decoder, and the fix limits the size of entries and messages."
date: 2026-12-26T09:00:00+09:00
tags: [go, kvs, raft, distributed-systems]
---

I sent one `SET` with a 128 MiB value to a three-node cluster of KVS, a key-value store written in Go. That write never finished, and neither did the writes of a few bytes that I sent after it. The whole cluster took no writes until I killed the leader process.

The [post on adding Raft to KVS](/en/posts/2026/10/03/kvs-append-log-raft/) covered how a write is replicated to a majority. It said nothing about how large an entry may be. This post fills that gap. The code is from [`733849e`](https://github.com/skyoo2003/kvs/tree/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2), KVS v1.3.0.

## The time went into decoding

The time went into turning the received bytes into a Go struct, not into the network. A faster network would not shorten it.

hashicorp/raft, which KVS uses, encodes the messages between nodes with go-msgpack. This is how that library reads a byte array. It is the core of the function in `codec/decode.go`, go-msgpack v2.1.5.

```go
len2 := decInferLen(clen, maxInitLen, 1)
bsOut = make([]byte, len2)
r.readb(bsOut)
for len2 < clen {
	len3 := decInferLen(clen-len2, maxInitLen, 1)
	bs3 := bsOut
	bsOut = make([]byte, len2+len3)
	copy(bsOut, bs3)
	r.readb(bsOut[len2:])
	len2 += len3
}
```

`clen` is the array length that the message claims. Allocating that much at once would let a fake message with a huge length use up the memory, so `decInferLen` limits each step to 256 KiB. The problem is how the array grows. For every 256 KiB it reads, it makes a new array and copies everything read so far. When the array is twice as long, there are twice as many steps, and the average copy is twice as large. The copying takes four times as long.

## Timing it by size

Decoding time grew much faster than the entry size. I encoded an `AppendEntriesRequest` with one entry and timed only the decoding. No disk or network is involved. I ran it three times per size on an Apple M4 with Go 1.26.12. Other work was running on the machine, so look at how the times grow and not at the absolute values.

| Entry size | Run 1 | Run 2 | Run 3 |
|---:|---:|---:|---:|
| 8 MiB | 0.03s | 0.02s | 0.02s |
| 16 MiB | 0.08s | 0.06s | 0.06s |
| 32 MiB | 0.22s | 0.17s | 0.20s |
| 64 MiB | 1.23s | 1.44s | 0.94s |
| 128 MiB | 4.62s | 4.17s | 4.33s |
| 228 MiB | 12.7s | 12.8s | 117.8s |

The last row, 228 MiB, corresponds to the write at the start of this post. KVS puts the value into a log line as base64, and then wraps that line in base64 again to make a Raft entry. Two rounds of base64 make the data about 1.78 times as large, so a 128 MiB value becomes an entry of about 228 MiB. I did not look into why the third run was so much slower.

The network transport of hashicorp/raft has a timeout, and KVS sets it to 10 seconds. A 228 MiB entry takes the receiver more than 10 seconds to decode. After the timeout, the leader treats the send as failed and sends the same entry again, and the follower starts decoding from the beginning. The result is the same however many times it tries.

### Reading 228 MiB copies about 100 GiB

For a length n and a step s, the copies add up to about n²/2s. With s at 256 KiB, reading 128 MiB copies 32 GiB, and reading 228 MiB copies about 100 GiB. That takes seconds even on a machine with a memory bandwidth of tens of GiB per second.

You can protect the memory and still copy less. Start with 256 KiB, then double the array each time. Memory still grows only as far as the sender really sent, and the copies never add up to more than 2n. I compared the two methods on their own, reading from memory. These are the fastest of three runs.

| Size | 256 KiB at a time | Doubling |
|---:|---:|---:|
| 8 MiB | 18.7ms | 1.0ms |
| 16 MiB | 71.1ms | 4.4ms |
| 32 MiB | 242ms | 6.0ms |
| 64 MiB | 682ms | 7.4ms |
| 128 MiB | 3,499ms | 36.7ms |

Go's `append` grows capacity by a ratio for the same reason. Code that grows a buffer by a fixed amount is hard to catch in review, because it makes almost no difference on small inputs. Look for `make([]byte, len(old)+constant)` in your own read loops. If you find one, try it with your largest input.

## Why the writes behind it stop too

A Raft log is ordered. A follower that has not received entry 100 cannot accept entry 101. If 100 never arrives, every write after it waits, whatever its size.

In an ordinary server, a slow large request is slow on its own. In a consensus log, a slow entry delays every write behind it. So a large write has to be refused before it enters the log. Once it is in, there is no way to take it out.

A faster decoder would have let 128 MiB through, but a larger value would hit the same wall. Even if the time only grows in proportion to the size, it passes 10 seconds at some point. Each retry starts over. Work that does not fit in the timeout never finishes, however often you try. So the limit is needed whatever the speed of the decoder.

## Limiting single entries was not enough

A limit on entry size sounds sufficient, but 64 writes of 8 MiB at once nearly stopped the cluster too. Only 1 of the 64 succeeded.

Raft packs up to 64 waiting entries into one message, and it counts entries, not bytes. Entries that are fine alone go over 10 seconds when 64 of them travel together. The same thing happened when a follower tried to catch up through a stretch of large entries. Once it fell behind, it never caught up.

So `internal/cluster/cluster.go` has two limits.

```go
maxEntry   = 16 << 20     // the Raft entry of one write
maxMessage = 4 * maxEntry // one message to a follower
```

A write whose entry is over 16 MiB is refused. The Redis protocol (RESP) returns `ERR write too large`, HTTP returns `413`, and gRPC returns `INVALID_ARGUMENT`. While the leader collects writes to propose together, it ends the batch when the entries reach 64 MiB.

A [size check](https://github.com/skyoo2003/kvs/blob/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2/internal/cluster/cluster.go#L460-L479) refuses the large writes, and when it runs matters too. The leader works out the results of several writes in order, then proposes them together. If it checked sizes after all of that and removed one write, the writes behind it would be wrong. They were worked out from a change that will never happen. So the leader checks the size right after it works out each write.

Suppose write A and transaction B arrive one after the other. A stores a large value in `report`. B reads the length of `report` and stores it in `size`.

| When it checks | A | The value B stores |
|---|---|---|
| After working out both | refused | The length of A. **That value does not exist** |
| Right after working out A | refused and undone | The length of the original `report` |

You can take a write out of a batch only before a later write has seen its result.

## Small writes still wait for large ones

With the fix, 64 writes of 8 MiB sent at once to three processes all succeed, in 47 seconds. A follower that was 104 large writes behind caught up in 61 seconds.

The cluster no longer stops, but it is no faster either. A small write still waits for the large writes ahead of it: up to 4 seconds behind one of 8 MiB, and up to 32 seconds behind 64 of them.

In exchange, a cluster no longer takes values over about 8 MiB of plain text or about 3 MiB of random bytes. Values up to about 32 MiB used to get through in a few seconds. In a cluster, changing part of a collection puts the whole collection in the entry. So a collection over the limit can only be read or deleted, or changed in a way that brings it back under the limit. A cluster that is already stuck on a large entry stays stuck after an upgrade until you restart its leader.

Other systems have similar limits. The [default request size limit](https://etcd.io/docs/v3.5/dev-guide/limit/) of etcd is 1.5 MiB, which is smaller than the KVS limit.

## Storing values over the limit

A system with a replicated log usually has three choices.

| Method | Advantage | Drawback |
|---|---|---|
| Set a limit and refuse | Other writes are safe | Whoever writes large values has to find a way |
| Split the value into several entries | Later writes can go in between | You have to hide half-written values and clean up abandoned pieces |
| Keep the value outside, and only its location in the log | The log stays small | You are responsible for replicating and cleaning up the outside store |

KVS does the first. The store could do the other two, but so can its user, by putting the large value in object storage and only its address in the key-value store. With a clear limit, users can design for that from the start. Always getting `ERR write too large` is easier to handle than a cluster that sometimes stops.

## Wrapping up

In a system with a replicated log, check three things.

1. Does a single entry have a size limit, and is it checked before the entry enters the log?
2. When you batch entries, do you count bytes as well as entries?
3. Does the largest entry arrive well within the transport timeout? Measure the serialization time along with the network time.

For the third, keep doubling the size and measure. If the time grows fourfold with each doubling, something is copying the same bytes again and again.

The change is in [#335](https://github.com/skyoo2003/kvs/pull/335).
