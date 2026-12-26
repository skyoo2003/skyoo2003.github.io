---
title: "The Restarted Node Said It Had No Keys: When a Raft Node May Start Serving Reads"
description: "Why a KVS node with 20,000 keys on disk answered DBSIZE 0 right after a restart, and why CommitIndex and AppliedIndex in hashicorp/raft cannot tell you when a node has caught up."
date: 2026-12-26T12:00:00+09:00
tags: [go, kvs, raft, distributed-systems]
---

I shut down all three nodes of a KVS cluster and started only one of them. KVS is a key-value store. The node still had 20,000 keys on disk, but `DBSIZE` was 0, and reading an existing key said that it did not exist. It stayed that way for as long as the other nodes were down.

In the [post on adding Raft to KVS](/en/posts/2026/10/03/kvs-append-log-raft/) I wrote that each node answers reads from its own state, so a value may be old. Old values were within what I had promised. Saying that an existing key is missing was not. A client can easily take "missing" to mean that it may create the key.

The code is from [`733849e`](https://github.com/skyoo2003/kvs/tree/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2), v1.3.0.

## Why it did not apply what was on disk

A restarted Raft node cannot tell on its own how much of the log on its disk is committed. The last entries may never have reached a majority and may be thrown away later. So a restarted node begins with an empty store, and applies the log up to the commit point once a leader names one. Without a majority there is no leader, so it applies nothing.

That behavior is correct. The mistake was answering reads from the empty store in the meantime. The node should refuse reads until it has caught up. The hard part was defining "caught up".

## `CommitIndex` and `AppliedIndex` cannot tell you

hashicorp/raft has `CommitIndex()` and `AppliedIndex()`. It is easy to think that everything is applied once the two are equal, but neither one works for this.

**`CommitIndex` never goes past the end of the node's own log.** Even if the leader says that it has committed up to 500, a node whose log ends at 300 gets 300. If it applies up to 300 and decides that it has caught up, it answers with 200 entries missing.

**`AppliedIndex` is not the position applied to the store.** It counts entries that have only been queued to be applied. A test caught a version that used this value answering with 164 of 292 keys.

This example shows the difference.

| Value | Position | Meaning |
|---|---:|---|
| The leader's commit point | 500 | Where the node really has to get to |
| This node's log | 300 | The last entry on disk |
| `CommitIndex` | 300 | Stops at the end of the log |
| `AppliedIndex` | 300 | Counts entries that are only queued |
| The actual store | **160** | What a read sees now |

## A new leader's commit point is not safe right away

Another way is to remember the commit point that the leader sent, and to allow reads once the store has applied that much. That can be wrong when the leader has just been elected.

A new leader starts from the commit point it knew as a follower. It may not have heard that the previous leader committed more. Those entries are in the new leader's log, but it does not know that they are committed. According to section 5.4.2 of the [Raft paper](https://raft.github.io/raft.pdf), a leader decides that entries are committed only when an entry of its own term is on a majority. The entries before it are committed along with it. Section 8 says that this is why a leader commits an empty entry at the start of its term.

So once the commit point reaches an entry of that leader's term, it covers everything committed before. KVS watches the leader's messages and remembers the first commit point that meets this condition. This is the end of [`learn`](https://github.com/skyoo2003/kvs/blob/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2/internal/cluster/cluster.go#L564-L591).

```go
if n.leaderEntry != 0 && request.LeaderCommitIndex >= n.leaderEntry {
	n.commitPoint.Store(request.LeaderCommitIndex)
}
```

The node then allows reads once the store has really applied the writes up to that point. In Raft, the code that applies committed entries to the store in order is called the state machine. Because `AppliedIndex` cannot be trusted for this, KVS tracks the last position that the state machine applied.

Until then, RESP answers `LOADING`, HTTP answers `503`, and gRPC answers `UNAVAILABLE`. `LOADING` is the error Redis uses while it loads its data, so existing clients recognize it.

### The state machine never sees empty entries

Comparing the last number the state machine applied with the commit point is not enough. Reads might never be allowed. The reason is the leader's empty entry from the previous section. Raft does not pass its internal entries to the state machine. If the commit point is 500 and entry 500 is empty, the last number the state machine sees stays at 499.

So [`holds`](https://github.com/skyoo2003/kvs/blob/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2/internal/cluster/cluster.go#L593-L612) walks back from the commit point and looks for writes that are still waiting.

```go
for ; index > max(snapshot, n.fsm.applied.Load()); index-- {
	var entry raft.Log
	if err := n.logs.GetLog(index, &entry); err != nil || entry.Type == raft.LogCommand {
		return false
	}
}
```

If there is even one write in the part not applied yet, the node keeps waiting. If there are only internal entries, it has caught up. It also keeps waiting when it cannot read the log. The walk stops at the snapshot, because what a snapshot covers is already in the store and may be gone from the log.

## Without a majority, a restarted node answers no reads

After the fix, a restarted node does not report too few keys. I put 20,000 keys on three processes, killed them all, and started them again. Each node answered `LOADING` or the right count, and never a smaller one.

The price is that a node restarted without a majority now answers no reads at all. A node that kept running still answers reads after losing the majority, as before. I accepted that difference because no answer is better than a wrong one.

When you connect this to a load balancer, keep two health checks apart. A node that is catching up answers `503` on `/readyz` but `200` on `/healthz`. Not ready means "send no traffic". It does not mean "restart me". If you restart nodes based on readiness, you keep restarting a node that is only waiting for a majority. It has to catch up from the start each time, and the majority takes longer to come back.

## How strong do your reads have to be?

This fix goes only as far as "no wrong answers right after a restart". Once it has caught up, each node answers from its own state again, so slightly old values are possible. When you build or choose a store on top of consensus, its read guarantee is usually one of these.

| Method | Cost of each read | When it can be wrong |
|---|---|---|
| Any node answers from its own state | none | A node that is behind returns old values |
| Only the leader answers | load on the leader | An old leader that does not know it was replaced can answer |
| The leader confirms with a majority that it still leads, then answers | one round trip | never |
| The read goes through the log too | one write | never |

The second, reading from the leader, looks safe but is not. A leader that was paused and woke up does not learn at once that another leader was elected, so it answers with old values in the meantime. The third is the method in section 8 of the Raft paper.

Products use different names, but they fit this table. etcd serves linearizable reads by default, which are guaranteed to be current. Choosing [`serializable`](https://etcd.io/docs/v3.5/learning/api_guarantees/) gives you the first row. Consul's [`stale`](https://developer.hashicorp.com/consul/api-docs/features/consistency) is the first row too. KVS uses the first row by default and the fourth for reads that must be current. You send the leader a transaction that has a write in it.

```text
MULTI
SET read-marker 1
GET greeting
EXEC
```

`EXEC` answers only after a majority agrees, so a leader that was replaced cannot answer here. Use it only for reads where an old value causes an accident, such as stock counts and locks.

## A first node that lost its disk creates a new cluster

There was one more case of a node misjudging its own state. The first node of a cluster starts without an address to join. If it loses its disk and restarts with the same command, it sees an empty directory and creates a new cluster. Its address has not changed, so the other nodes still know it as a member.

A Raft message carries a term and an index, and nothing that says which cluster it came from. Both clusters can have an entry 7 in term 2. After a restart of the whole cluster, the old nodes accepted entries from the new cluster, and the nodes ended up with different data.

So I [gave each cluster an ID](https://github.com/skyoo2003/kvs/blob/733849e9c71af1a3f29d6fc2d4e9f3b0306a2ee2/internal/cluster/identity.go). The first leader draws it at random, the nodes agree on it as they do on a write, and every message between nodes carries it. A message with a different ID is refused. Nodes on older versions send no ID and are let in, so the protection starts once every node is upgraded.

It does not stop the node that lost its disk from taking writes as a new cluster of its own. Nothing on that node says that it used to be a member.

## Checking answers while things fail

All of these problems gave wrong answers without an error, so a test that only checks whether nodes are alive could not find them. The test now runs three processes and injects failures in turn. It kills a node, pauses the leader, kills everything, and wipes a disk. It records every answer that clients get and checks them for linearizability with [Porcupine](https://github.com/anishathalye/porcupine), a tool that checks whether one order can explain all the answers.

### Recording a write whose outcome is unknown

The tricky part of such a check is the record. Failures leave requests that never got an answer. If you record those wrongly, the check reports bugs that do not exist or misses bugs that do.

| What the client got | What to record |
|---|---|
| A normal answer | The times of the request and the answer, as they are |
| A refusal from a node that is not the leader | Leave it out. It certainly did not run |
| A read with no answer | Leave it out. It changed nothing |
| A **write** with no answer | Record it **as not finished**, with an end time far in the future |

The last row is easy to get wrong. Suppose you treat an unanswered write as failed and leave it out, and its value is read later. A value that nobody wrote appears, and a correct system fails the check. If you record it as a success, the opposite happens. The check treats a write that was never applied as applied. With an end time in the future, the tool tries both possibilities.

The test also keeps changing keys. A linearizability check slows down sharply as the history of a key grows, so the test moves to new keys after each failure. The history splits into short pieces, and each piece is checked on its own.

I tested the check itself too. With a plain `GET` as the read, which does not promise the latest value, it fails as intended. A 45-second run with 12 failures passed, and CI runs it for 15 minutes every week.

## Wrapping up

`CommitIndex` and `AppliedIndex` are correct inside Raft. They do not tell you whether this node may answer reads. KVS decides that from the commit point the leader announced and the position the state machine applied, and it records both itself. Before you base a decision like this on a value from a library, find out exactly what the value counts.

The changes are in [#334](https://github.com/skyoo2003/kvs/pull/334), [#318](https://github.com/skyoo2003/kvs/pull/318), and [#327](https://github.com/skyoo2003/kvs/pull/327).
