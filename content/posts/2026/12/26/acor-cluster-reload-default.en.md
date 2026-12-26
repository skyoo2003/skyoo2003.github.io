---
title: "A Dependency Bump Turned a 10-Second Outage into 60: One go-redis Default"
description: "How go-redis v9.22.0 raised the default Redis Cluster state reload interval from 10 to 60 seconds, why that made writes stop longer after a master died, and how a real failover in CI confirmed the fix."
date: 2026-12-26T13:00:00+09:00
tags: [go, redis, valkey, acor, testing]
---

When a master in a Redis Cluster dies, a replica is promoted to take its place. In a local test the promotion took about 7 seconds. Writes from [ACOR](https://github.com/skyoo2003/acor), however, did not succeed again until 60 seconds had passed. ACOR is a Go keyword search library that stores its dictionary in Redis. For 53 seconds after the new master was ready, the client kept sending writes to the dead one.

The cause was a dependency update merged four months earlier. The code in this post is from [`9773d9e`](https://github.com/skyoo2003/acor/tree/9773d9ec7edd953eaf0254e28fbac340e06a9e80), the commit right after the ACOR v1.10.0 tag. The library code is the same as in v1.10.0, and it uses go-redis v9.23.0.

## The dependency update that passed every test

Neither the compiler nor the tests stopped the default change that made the outage longer. In August, Dependabot opened an [update PR](https://github.com/skyoo2003/acor/pull/233) that moved go-redis from v9.21.0 to v9.22.0. The tests passed, and I merged it.

The [v9.22.0 release notes](https://github.com/redis/go-redis/releases/tag/v9.22.0) open with a notice that default settings changed. The [PR that changed them](https://github.com/redis/go-redis/pull/3918) aligned the defaults of Redis clients across languages.

| Setting | Before | After |
|---|---:|---:|
| Retry backoff (min / max) | 8ms / 512ms | 10ms / 1s |
| Read and write timeout | 3s | 5s |
| **Cluster state reload interval** | **10s** | **60s** |

The TCP keep-alive defaults changed too. I left them out of the table because they play no part here.

The Dependabot PR quoted this notice in its body. But the API had not changed, so the code compiled and every test passed.

## When a master dies, the client waits for the next reload

After a master dies, the client finds the new one only at its next reload. The cluster state says which slot lives on which node, and the client keeps that slot map in memory. When the map is out of date, a node answers `MOVED` with the new location. On `MOVED` or `ASK`, go-redis reloads the map at once, whatever the interval. When slots move during normal operation, 60 seconds is fine.

A dead master is different. **A dead node cannot send `MOVED`.** It only refuses connections. The client keeps sending writes for that slot to the dead address, and it finds the new master only after the next periodic reload. So even when the promotion takes 7 seconds, writes stop until that reload.

### Why retrying does not find the new master

go-redis does retry after a connection error. [`ClusterClient.process`](https://github.com/redis/go-redis/blob/v9.23.0/osscluster.go) shows why that did not help. This is the relevant part of `osscluster.go` in go-redis v9.23.0, shortened.

```go
for attempt := 0; attempt <= c.opt.MaxRedirects; attempt++ {
	// Send the command. A failure ends up in lastErr.
	if moved || ask {
		c.state.LazyReload() // reload the map in the background
		// resend to the node named in the reply
		continue
	}
	if shouldRetry(lastErr, ...) {
		if attempt == 0 {
			continue // same node, once more
		}
		node.MarkAsFailing()
		node = nil // pick a node from the map again
		continue
	}
	return lastErr
}
```

A refused connection takes the lower branch. After the second failure, the client marks the node as failing and picks a node again. But it picks from the same old map. A write has to go to a master, and the map still names the dead node as the master of that slot, so the client picks it again. Nothing on this path calls `LazyReload`. More retries only send more requests to the dead address.

When a client caches routing information, ask who tells it that the information is wrong. If the other side tells it, and has to be alive to do so, you need another way for when the other side is dead. If that other way is a periodic reload, writes can stop for up to one full interval longer. DNS TTLs and service discovery caches work the same way.

## Setting the reload interval explicitly

The [fix](https://github.com/skyoo2003/acor/blob/9773d9ec7edd953eaf0254e28fbac340e06a9e80/pkg/acor/client.go#L14-L19) writes down the 10 seconds that ACOR had been getting by default.

```go
// A dead master refuses connections instead of answering MOVED, so only this
// reload finds its replacement. The go-redis default of 60s blocks writes that long.
redisClusterStateReloadInterval = 10 * time.Second
```

If you use go-redis directly, set it in `ClusterOptions`.

```go
client := redis.NewClusterClient(&redis.ClusterOptions{
	Addrs:                      addrs,
	ClusterStateReloadInterval: 10 * time.Second,
})
```

If you use `UniversalOptions`, call `opts.Cluster()` to get a `ClusterOptions`, as ACOR does. Change the value there and pass it to `NewClusterClient`.

ACOR does not expose the interval as an option. I know of no case where 10 seconds is wrong.

The cost is one `CLUSTER SLOTS` call per client every 10 seconds at most. go-redis has no background timer for this. It checks the age of the map when it sends a command, so an idle client never makes the call. Even 500 clients add up to 50 calls a second across the cluster, and that is the cost everyone paid before v9.22.0.

## Choosing a reload interval

The time that writes stop is the sum of two parts.

| Part | Set by | In this test |
|---|---|---:|
| Detecting the failure and promoting a replica | `cluster-node-timeout` on the server | about 7s |
| The client finding the new master | the reload interval on the client | 0s to one interval |

According to the [Redis Cluster specification](https://redis.io/docs/latest/operate/oss_and_stack/reference/cluster-spec/), a promotion usually takes `NODE_TIMEOUT` plus 1 or 2 seconds. I had lowered that timeout to 3 seconds for the test. The Redis default is 15 seconds, so the first part is longer in production.

The second part depends on when the client last read the map. If it read the map right before the promotion, it has just received the old map and waits a full interval. At worst, writes stop for the promotion time plus one interval. For the conditions of this test, that works out to about 17 seconds with a 10-second interval and about 67 seconds with a 60-second one.

There is no reason to keep lowering the interval. Suppose the first part takes 16 seconds and you cut the interval from 10 seconds to 1. The longest outage drops from 26 seconds to 17. In exchange, every client asks ten times as often all the time. If you need a shorter outage than that, look at `cluster-node-timeout` first. Lowering it has a risk of its own: a master that is only slow for a moment can be taken for dead.

## Testing a failover in CI

After the fix I added failover tests to CI. Until then, CI had only a single-node Redis. The documentation said ACOR supported Cluster, and failover was [listed as untested](/en/posts/2026/10/02/acor-v3-versioned-dictionaries/).

Now a [test script](https://github.com/skyoo2003/acor/pull/302) starts a six-node Cluster and a Sentinel setup. The tests then take away the master that holds the dictionary, in two ways. One stops the process. The other freezes it for 25 seconds, after which it starts answering again without knowing that a new master exists. Writes must resume within 45 seconds, and every write that was acknowledged must still be there.

These are the results on macOS with Redis 8.12.2, on a machine that was busy with other work.

| Case | Set to 10s (3 runs) | Default 60s (1 run) |
|---|---:|---:|
| Cluster, master stopped | 10.0–10.9s | 60.1s |
| Cluster, master silent | 16.3s | 25.1s |
| Sentinel, master stopped | 4.1–4.4s | not affected |
| Sentinel, master silent | 4.6–4.7s | not affected |

The 25.1 seconds in the silent case is when the frozen old master woke up and took writes again. The client had still not found the new one. The 45-second limit leaves room for slow CI machines. With the 60-second default, the stopped-master test goes over the limit and fails.

One result I cannot explain. In an earlier run, both settings took 22 to 24 seconds after the master stopped. The machine was under heavy load, and I did not confirm any other cause.

### Check that the failure happened

A failover test can pass even when no failure happened. If the stop command failed, or the wrong node died, writes never stop and the test reports a fast recovery. So the [failover test](https://github.com/skyoo2003/acor/blob/9773d9ec7edd953eaf0254e28fbac340e06a9e80/pkg/acor/cluster_integration_test.go) compares the port of the master that holds the dictionary before and after.

```go
if masterInfo(t, ctx, v, "tcp_port") == before {
	t.Fatalf("the node on port %s is still the master, so nothing was tested", before)
}
```

Before it starts, the test also checks that the replica has caught up. A replica that is not in sync cannot be promoted, so a test without this check fails now and then.

## Writes that resume quickly can still be lost

This fix shortens the time that writes stop. Whether acknowledged writes survive is a separate question.

Redis replicates after it answers the client. A master can lose its replica, keep taking writes, and then be replaced when that replica is promoted. The writes it took in between are gone, even though it acknowledged them. The failover tests above lost nothing, probably because replication was working until the master died. The same PR has a test that cuts replication on purpose, promotes the replica, and loses writes. It checks that every instance then moves to the dictionary of the new master.

To lose less, have a master without a replica refuse writes. The server settings `min-replicas-to-write 1` and `min-replicas-max-lag` do that. You can also wait for replication on each write with [`WAIT`](https://redis.io/docs/latest/commands/wait/). As its documentation says, that does not make Redis strongly consistent. It makes a loss less likely.

## Noticing the next default change

Even a project that cannot test a failover can notice a changed default. Create a client with empty options and go-redis fills in its defaults. Print them and save the output to a file. The snippet goes in `main` and imports `fmt`, `reflect`, `time`, and go-redis v9.

```go
opts := reflect.ValueOf(*redis.NewClusterClient(&redis.ClusterOptions{}).Options())
for i := range opts.NumField() {
	switch v := opts.Field(i).Interface().(type) {
	case time.Duration, int, bool:
		fmt.Println(opts.Type().Field(i).Name, v)
	}
}
```

Run it on v9.21.0 and on v9.22.0, and `diff` shows the lines that changed. I left out three fields that were new.

```diff
-MinRetryBackoff 8ms
-MaxRetryBackoff 512ms
+MinRetryBackoff 10ms
+MaxRetryBackoff 1s
-ReadTimeout 3s
-WriteTimeout 3s
+ReadTimeout 5s
+WriteTimeout 5s
-ClusterStateReloadInterval 10s
+ClusterStateReloadInterval 1m0s
```

Commit this output and compare it in CI, and a dependency update PR fails and shows you the changed lines. ACOR does not do this yet. I only set the one value that mattered. If you don't know which defaults you depend on, start by printing this list. Leave out values such as `PoolSize` that depend on the number of CPUs.

## Wrapping up

Most settings can stay at their defaults. A value that decides how long you are down after a failure is better written out. An update can't change it, and a comment can say why it has that value.

If you merge dependency updates automatically, I recommend two things. Search the release notes for "default". Then list what your system does during a failure that no test ever runs. In ACOR, that was a Cluster failover.

The fix is in [#300](https://github.com/skyoo2003/acor/pull/300) and the tests are in [#302](https://github.com/skyoo2003/acor/pull/302).
