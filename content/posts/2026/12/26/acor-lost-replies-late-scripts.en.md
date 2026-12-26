---
title: "The Write That Only Looked Failed: Two Ways Retries Break Redis Lua Scripts"
description: "Two ACOR bugs caused by automatic client retries: a successful write taken for a conflict, and an expired job that got its lock back and deleted data. How each was fixed and reproduced with a TCP proxy."
date: 2026-12-26T14:00:00+09:00
tags: [go, redis, acor, distributed-systems, concurrency]
---

No other command runs in the middle of a Redis Lua script. So it is easy to think that checking a version and writing in one script is safe. Inside the script, that is true. But how many times the script runs, and when, depends on the client and the network.

go-redis automatically resends a command when it gets no reply. A missing reply alone cannot tell you which of three things happened.

1. The request never reached Redis.
2. Redis ran it, and the reply was lost.
3. Redis has not run it yet, and will run it later.

[ACOR](https://github.com/skyoo2003/acor), a Go library that stores a keyword dictionary in Redis, had one bug from case 2 and one from case 3. The code is from [`9773d9e`](https://github.com/skyoo2003/acor/tree/9773d9ec7edd953eaf0254e28fbac340e06a9e80), the commit right after the v1.10.0 tag.

## Throwing away one reply

Lose a single reply and one `INCR` runs twice. I checked this with a proxy between the client and Redis. The proxy forwards the first `INCR` to Redis, drops only the reply, and closes the connection. This is what one `INCR` call did with go-redis v9.23.0.

| Setting | Reply received | Error | Value in Redis |
|---|---:|---|---:|
| Default (up to 3 retries) | 2 | none | **2** |
| `MaxRetries: -1` (no retries) | 0 | `EOF` | 1 |

With the defaults, one call produced 2 and no error. With retries off, the value is right but the caller gets `EOF`. A caller that reads the error as a failure and calls again ends up with 2 anyway. Turning retries off only moves the decision to resend to the caller.

So the write itself has to be safe to run again. Commands whose result is the same the second time, such as `SET` and `SADD`, can stay as they are. One caution: if another write lands between the two runs, `SET` overwrites it. Scripts that write based on a value they read need a fix of their own. That is where the ACOR bugs were.

## Taking its own write for someone else's

ACOR has three storage formats for a dictionary: V1, V2, and V3. V2 writes with optimistic locking. The client remembers the version when it reads the dictionary. The script checks that the version is still current, then saves the data with a new version. A different version means that another write finished first, so the script returns 0 and the client reads again and retries.

This is what happens when the reply is lost.

| Step | Client | Redis |
|---:|---|---|
| 1 | Sends a write (version A to B) | Saves it and sets the version to B |
| 2 | Gets no reply | The reply it sent is lost |
| 3 | Sends the same script again | Sees B instead of A and answers conflict (0) |
| 4 | Reads the dictionary again | The keyword is already there |
| 5 | Decides that it added 0 keywords | |

The script took version B, which it had just saved, for a version that another write had made. The client got a conflict, read the dictionary again, and found the keyword it wanted to add. So `Add` returned `(0, nil)`. That means "nothing new was added", with no error. But the keyword had been saved.

Because `Add` believed that it had added nothing, it did not tell the other instances to drop their caches either. Every instance kept searching with the old dictionary.

The fix was [one more condition in the script](https://github.com/skyoo2003/acor/blob/9773d9ec7edd953eaf0254e28fbac340e06a9e80/pkg/acor/v2_lua.go#L24-L57), in `pkg/acor/v2_lua.go`.

```lua
local currentVersion = redis.call('HGET', trieKey, 'version')
if currentVersion == newVersion then
    return 1
end
if currentVersion and currentVersion ~= oldVersion then
    return 0
end
```

If the version it is about to save is already there, the write is its own. For that to hold, no two writes may produce the same new version. With "current version + 1", two concurrent writes would produce the same value and this check would not work. An ACOR version is not a sequence number. Each write makes a new one from the time and random bits, so the check worked as it was.

Every retry can also fail, and then the client never learns the outcome. In that case it assumes that the write was saved, drops its own cache, and notifies the other instances. If that guess is wrong, the cost is one extra read of the dictionary.

One case remains. If another write changes the version again while the reply is missing, the script still returns 0. The stored data is right, and the other write's notification refreshes the caches.

### Data without a version

ACOR already stored a version, so one comparison was enough. For data without one, such as a counter, create a unique ID per request and store it with the write. This script is an illustration, not ACOR code.

```lua
-- KEYS[1]: the counter, KEYS[2]: the ID of this request, ARGV[1]: seconds to keep the ID
if redis.call('SET', KEYS[2], 1, 'NX', 'EX', ARGV[1]) then
	return redis.call('INCR', KEYS[1])
end
return tonumber(redis.call('GET', KEYS[1]))
```

With the proxy above dropping the reply, the result is still 1. Watch three things when you use this script.

- Create the ID once, outside the retry. If each resend makes a new ID, every request looks new.
- Keep the ID longer than the latest a request can arrive. If the ID disappears first, a late request runs again.
- In a Cluster, both keys must be in the same slot. Use a hash tag, as in `{counter}:requestID`.

The second run returns the value at that moment. If you need the answer of the first run, store that result in the ID key instead of `1`.

## An expired job gets its lock back

The second bug is case 3 in the list above, where the request runs later.

A V3 dictionary is stored in chunks, and `Prune` deletes the chunks that nothing uses. To keep `Prune` and writes apart, ACOR uses a lock that expires and a **fence**. A fence is a number that grows with each job. A job with a lower number is refused, which stops a slow job that does not know its lock has expired. Martin Kleppmann describes the method in his [post on distributed locking](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html).

Even with the fence, one order of events got through.

| Step | Who | What happened |
|---:|---|---|
| 1 | `Prune` (fence 5) | Requests a shard lock, times out, retries, and then stalls for a long time. The first request has not run yet |
| 2 | Redis | The lock of `Prune` expires |
| 3 | A write | Records 5 as the shard's fence and reuses a chunk that was about to be deleted |
| 4 | Redis | Runs the leftover first request now. The fence is 5 ≥ 5, so it grants the lock |
| 5 | `Prune` | Wakes up, believes that its lock is valid, and deletes the chunk |

The write had recorded 5, the current value of the global fence, on the shard. The expired `Prune` also held 5, so the number alone could not stop it. A chunk of the current dictionary was gone, and opening the dictionary failed with a corruption error.

If the write raised the shard's fence to 6, it could not be told apart from the next `Prune` (6). If every write raised the global fence, other writes in progress could be treated as expired. So I used a [value in between](https://github.com/skyoo2003/acor/blob/9773d9ec7edd953eaf0254e28fbac340e06a9e80/pkg/acor/versioned_shards.go#L281-L325).

```lua
return {e, (redis.call('GET', KEYS[3]) or '0')..'.5'}
```

The write records `5.5`. That is higher than any finished `Prune` (5 or lower) and lower than the next one (6). While a write is in progress, every `Prune` up to 5 is already over, so it is safe to block them. The existing scripts already compared fences with `tonumber`, so the storage format did not change.

### The same mistake elsewhere

The same PR fixed `MigrateV1ToV2`, which moves a V1 dictionary to V2. `MigrateV1ToV2` takes a 5-minute lock and starts. If the move takes longer than 5 minutes, the lock is gone and the job does not know. Another process may have finished the migration by then and started taking V2 writes. The late job then overwrote them with old data and reported success. When it deleted the lock at the end, it did not check whose lock it was, so it deleted someone else's.

Now the lock holds a value unique to its owner, and `WATCH` checks that the lock is still its own at the moment of the switch. If the lock changes between the check and the write, the transaction is cancelled.

Both bugs have the same cause. A lock that expires can be released after you get it, and a job can stall at any time. So the operation that changes the data has to check the lock again.

I also checked with a TLA+ model that `.5` is enough. The model has the steps of `Prune`, writes, and snapshots, and I checked every possible order. With the old fence it found an order that loses data. With the new fence it found none. The model is not in the repository.

## go-redis hooks cannot reproduce this

You have to fake a lost reply at the connection, not in a go-redis hook. A hook runs code before and after a command, so it looks like the right tool, but it cannot reproduce this bug. **Hooks run outside the retries.** An error from a hook changes only the final result, after the retries are over, and the same command is never sent twice.

So I put a small [TCP proxy](https://github.com/skyoo2003/acor/blob/9773d9ec7edd953eaf0254e28fbac340e06a9e80/pkg/acor/fault_proxy_test.go) between the client and Redis. It forwards the request to Redis and closes the connection before the reply arrives. That makes go-redis really resend. The old code fails this test.

The part of the proxy that drops a reply is short.

```go
// loseNextReply forwards the next request naming command and drops its reply.
func (p *faultProxy) loseNextReply(command string) {
	var done atomic.Bool
	hook := func(req []byte) bool {
		return isCommand(req, command) && done.CompareAndSwap(false, true)
	}
	p.onRequest.Store(&hook)
}
```

The proxy has to check the command name. go-redis sends commands of its own when it opens a connection. If you drop the reply to whatever comes first, the connection setup fails, not the write you wanted to test. It drops only one reply. If it kept dropping them, every retry would fail and the test would never reach the path where a success is taken for a conflict.

`onRequest` can also hold a request instead of dropping its reply. That gives you case 3, a request that runs late. Do what you want with another client in the meantime, then let the request through to Redis. A test that waits a fixed time to get the order right fails now and then on slow CI. With the proxy, the order is always the same.

## Wrapping up

If your client retries, assume that any write can run twice or run late, and check the following.

1. Does a write recognize its own work when it runs again? Store a value that is unique to each request.
2. When the outcome is unknown, do you take the safe side?
3. Is the number that blocks late requests higher than the number of the job it must block? Equal numbers do not block anything.
4. Do your tests cause a real retry? A test without one cannot find these bugs.

The Redis documentation on [distributed locks](https://redis.io/docs/latest/develop/clients/patterns/distributed-locks/) also recommends fencing tokens, which are the fences of this post. ACOR already had fences, but they did not stop a job with an equal number.

The changes are in [#296](https://github.com/skyoo2003/acor/pull/296) and [#287](https://github.com/skyoo2003/acor/pull/287). The posts on [versioned dictionaries](/en/posts/2026/10/02/acor-v3-versioned-dictionaries/) and [cache invalidation](/en/posts/2026/10/01/acor-distributed-cache-invalidation/) explain how V3 dictionaries and cache invalidation work.
