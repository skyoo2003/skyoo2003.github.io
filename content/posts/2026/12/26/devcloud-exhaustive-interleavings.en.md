---
title: "Don't Leave Concurrency Bugs to Luck: Testing Every Possible Order"
description: "After 200 concurrent ADDs left a value of 12 in DevCloud's DynamoDB, I fixed the writes and checked the fix by pausing the real handlers at each SQL step and running them in 11,142 different orders."
date: 2026-12-26T16:00:00+09:00
tags: [go, devcloud, dynamodb, concurrency, testing, sqlite]
---

DevCloud is a server that imitates AWS APIs on your machine. I sent its DynamoDB 200 concurrent `ADD v 1` requests, each adding 1 to a number. All 200 returned `200 OK`. The value was 12.

I also tried the common way to build a lock, a "create only if it does not exist" condition. I made requests race for 50 locks, and on 47 of them more than one request succeeded. My [post on DynamoDB expressions](/en/posts/2026/10/05/devcloud-dynamodb-expressions/) covered how to evaluate a condition correctly. But a correct evaluation is no use if the data changes right after it.

The code is from [`7636e29`](https://github.com/skyoo2003/devcloud/tree/7636e297b28b33c8f66a02ce440fb99af438edc5), v1.7.0.

## Read, decide, write

The cause was that another request could get in between the read, the decision, and the write. If two requests read the same value 5, both write 6.

Go's `-race` does not report this bug. The race detector finds code that touches the same memory without a lock. Here the requests collided on a database row, not on memory. SQLite ran each SQL statement safely. What was wrong was the assumption between the statements.

The fix puts each whole write request under [one lock](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/internal/services/dynamodb/provider.go#L56-L72). `TransactWriteItems`, which changes several items, runs in one SQLite transaction. Reads still run at the same time as each other. Writes are handled one at a time, and reads wait while a write runs. I accepted that cost because this is a server for local development. I did not measure how much throughput it lost.

Checking the fix was harder. The result of a test that sends 200 requests at once depends on luck. If it passes, you know only that the bug did not appear this time.

## How common are the wrong orders?

With just three overlapping requests, 84 of the 90 possible orders give a wrong result. I counted every order with a small program that only reads, adds 1, and writes. Each request has two steps, the read and the write.

| Concurrent requests | Possible orders | Orders with a wrong result |
|---:|---:|---:|
| 1 | 1 | 0 |
| 2 | 6 | 4 |
| 3 | 90 | 84 |
| 4 | 2,520 | 2,496 |

The only right orders are those where the requests run one after another, and there are just 1, 2, 6, and 24 of those. Counted by order, most are wrong. The bug is still hard to see in normal use, because the orders are not equally likely. When a request finishes quickly, requests usually run one after another. Under load they overlap, and adding 1 two hundred times leaves 12, as in the test above.

With two requests, four of the six orders are already wrong. You don't need more requests. Running every order of two is enough to find this bug.

## The test decides the order

A race depends on how the steps of the requests are mixed. So let the test choose the order instead of the operating system.

The only steps that affect another request, or are affected by one, are the SQL statements. So `interleaving_verify_test.go` wraps the database driver. It stops a request just before each SQL statement and makes it wait until the scheduler picks it.

```go
func (c *hookedConn) QueryContext(ctx context.Context, q string, args []driver.NamedValue) (driver.Rows, error) {
	yield(q)
	return c.Conn.(driver.QueryerContext).QueryContext(ctx, q, args)
}
```

The scheduler picks one of the requests stopped in `yield`, lets it run to its next step, and tries every possible choice. The real handlers and the real SQLite run as they are. In the [post on finding a race with TLA+](/en/posts/2026/12/24/airgap-tla-plus-race/), I rewrote the code as a model and checked the model. A model is good for checking a design, but you still have to check that the code matches it. Here there were few enough steps to check the code directly.

The tricky part was knowing that a request had stopped. A request stopped before a SQL statement reports it. A request waiting for a mutex does not. If the scheduler cannot tell whether a request is still computing or is stuck on a lock, it waits forever. So it reads the state of every goroutine with `runtime.Stack` and looks for those waiting for a `sync.Mutex`. This way I did not have to change a line of product code. Go's [`testing/synctest`](https://pkg.go.dev/testing/synctest) does not fit here, because it does not count a goroutine waiting for a mutex as blocked.

## What counts as a right result

To run every order, the test also has to judge the results by itself. I chose 14 kinds of request. For each one I wrote a short function that says how the request changes the table, and what it answers, when it runs alone.

```go
{"UpdateItem(a, ADD v 1)", "UpdateItem", `{...}`,
	when(always, "", addOne)},
{"PutItem(a, v=5, if a does not exist)", "PutItem", `{...}`,
	when(aAbsent, condFail, putV("5"))},
```

A concurrent run passes if its result equals that of running the same requests one at a time, in some order. The test compares both the final table and the answer each request got. If no order matches, it is a bug, and the order that was run is the way to reproduce it.

This is one of the reports from the code before the fix. I shortened it by removing file names and line numbers.

```text
NEW BREAK
  start: {"a":{"v":"1"}}
  [A] UpdateItem(a, ADD v 1)
  [B] BatchWriteItem(put a v=8)
    1. [A] UpdateItem      SELECT data   handleUpdateItem > GetItem
    2. [B] BatchWriteItem  SELECT data   handleBatchWriteItem > GetItem
    3. [B] BatchWriteItem  INSERT OR     handleBatchWriteItem > PutItem
    4. [A] UpdateItem      INSERT OR     handleUpdateItem > PutItem
  got:     table = {"a":{"v":"2"}}
  allowed: table = {"a":{"v":"8"}}
       or: table = {"a":{"v":"9"}}
```

A read 1, B stored 8, and then A wrote 2, which is 1 plus 1. The write by B is gone. Run one at a time, only 8 or 9 is possible. "I sent 200 at once and got 12" does not tell you where to look. This report names the two functions that overlapped and their order.

## Running all 11,142 orders

From each of three starting states (an empty table, only `a`, and both `a` and `b`), the test combines one, two, or three requests. It also combines a request with itself. These are the results of my run on v1.7.0.

| Concurrent requests | Scenarios | Orders run |
|---:|---:|---:|
| 1 | 42 | 42 |
| 2 | 315 | 639 |
| 3 | 1,680 | 10,461 |
| Total | 2,037 | 11,142 |

It took about 2 minutes on a laptop that was busy with other work. After the fix, a whole request runs inside the lock. So most ways to mix three requests come down to the 6 orders of whole requests. 10,461 divided by 1,680 is 6.2.

### Reducing the orders to run

The number of orders grows fast with the number of steps. Three requests with only four steps each have 34,650. To keep the check within a few minutes, I reduced it in three ways.

1. Merge steps that nobody can see. What a request does between taking SQLite's write lock and committing is invisible to other requests, and no other write can get in. That stretch counts as one step.
2. Do not check a state twice. If the table, the values each request has read, and the order of requests waiting for the lock are all the same, then whatever happens next is the same too.
3. Do not add requests to a combination that already has a bug. If A and B alone produce a bug, skip A, B, and C. This saves time, and every reported bug is the smallest way to reproduce it.

The second one assumes that a request's behavior depends only on what it read. You cannot use it for a handler that depends on the clock or on random numbers.

The code before the fix had 154 broken cases. Now there are 0. The check cannot find a bug that needs four or more requests. Bugs where another request gets in between a read and a write usually show up with two, so I stopped at three.

The same change fixed a bug that has nothing to do with concurrency. An `Update` inside `TransactWriteItems` ignored its `ConditionExpression`. That case is in the list of requests, so a scenario with a single request now catches that kind of bug.

## Checking that the checker finds bugs

When the count is 0, you have to tell "there are no bugs" from "the checker finds nothing". It found 154 in the old code, so I know that it can find bugs. There is also a test in the other direction, which runs every request under a lock held by the test itself. Every problem that needs two or more requests must then disappear. If one does not, the checker is judging wrongly.

Anything the checker cannot handle also counts as a failure. If a handler runs SQL in a new goroutine or uses a prepared statement, the test fails at once, because the checker cannot control the order.

## What this check does not cover

Secondary indexes, streams, sort keys, `Query`, and `Scan` are not included. Nor does it look at a process dying between steps. It compiles only with a build tag and does not run in CI, so you have to run it yourself from the root of the repository.

```sh
CGO_ENABLED=0 go test -tags verify -count=1 -v -run TestVerify ./internal/services/dynamodb
```

## Compared with other methods

Each way to test concurrency is good at finding different bugs.

| Method | Good at finding | Misses |
|---|---|---|
| `go test -race` | Memory shared without a lock | Races in a database or over a network |
| Heavy load | Bugs that appear often, with almost no setup | Rare orders. A pass tells you little |
| Running every order | Every order within the chosen range | Requests outside the range, and crashes |
| Model checking, such as TLA+ | Design errors, including crashes and timeouts | Places where the code differs from the model |

For DevCloud I used two of them. The load test showed that there was a bug. Running every order showed where it was and that it was fixed. If your code has only two or three steps, like the addition above, start with one recursive function that lists the orders.

## Wrapping up

This method is worth using under these conditions.

1. The points where requests affect each other are in one place, such as SQL execution.
2. You can describe the result of each request running alone in a few lines.
3. Each request has only a few steps.

DevCloud's DynamoDB met all three. So for 14 kinds of request, mixed up to three at a time, I ran every possible order and checked that the result was right.

The fix is in [#214](https://github.com/skyoo2003/devcloud/pull/214), and the checker is in [`interleaving_verify_test.go`](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/internal/services/dynamodb/interleaving_verify_test.go).
