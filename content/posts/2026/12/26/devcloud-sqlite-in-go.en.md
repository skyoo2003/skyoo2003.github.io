---
title: "SQLite Settings You Should Not Leave at Their Defaults in Go"
description: "Reproducing the 'database is locked' errors and slow reads and writes that come from mismatched defaults in database/sql and SQLite, and measuring MaxIdleConns, _txlock, and synchronous one at a time."
date: 2026-12-26T17:00:00+09:00
tags: [go, sqlite, performance, devcloud]
---

DevCloud, a local AWS emulator, keeps its state in SQLite files. I sent it 800 requests to start and stop EC2 instances from 8 threads. 131 of them failed with `database is locked`. I had set `busy_timeout` to wait up to 5 seconds for a lock, but they failed at once, without waiting.

SQLite and Go's `database/sql` each have reasonable defaults. Used together, some of them do not fit. This post covers three settings I changed in DevCloud, and why. The code is from [`7636e29`](https://github.com/skyoo2003/devcloud/tree/7636e297b28b33c8f66a02ce440fb99af438edc5), v1.7.0. The driver is modernc.org/sqlite v1.64.0, which does not need cgo.

## When a transaction fails at once despite `busy_timeout`

A transaction that reads and then writes can fail at once even with `busy_timeout`. This code is an example, with error handling left out.

```go
tx, _ := db.Begin()
tx.QueryRow("SELECT v FROM t WHERE k = 1").Scan(&v)
tx.Exec("UPDATE t SET v = ? WHERE k = 1", v+1)
tx.Commit()
```

Transactions in SQLite are `DEFERRED` by default. They take no lock at the start. A read sees a snapshot from that moment, and the first write tries to get the write lock. WAL is a mode that writes changes to a separate log file first. Suppose that, in WAL mode, another connection commits after your read and before your write. Your transaction would then write on top of an old snapshot. Allowing that would overwrite the other commit, so SQLite refuses with [`SQLITE_BUSY_SNAPSHOT`](https://www.sqlite.org/isolation.html).

| Step | Connection A | Connection B |
|---:|---|---|
| 1 | `BEGIN` (no lock) | |
| 2 | `SELECT v` → 5 | |
| 3 | | `UPDATE v = 6`, commit |
| 4 | `UPDATE v = 6` → **refused** | |

If step 4 were allowed, the value after two increments would be 6. Without the refusal, you would have a wrong value and no error.

Waiting does not clear this error, because the snapshot you have already read never gets newer. The same goes for when the other connection is still writing. Transactions that have started reading could deadlock if they waited for each other. So SQLite returns `SQLITE_BUSY` [without waiting](https://www.sqlite.org/c3ref/busy_handler.html). In both cases `busy_timeout` does not help.

The solution is to take the write lock at the start. In SQL that is `BEGIN IMMEDIATE`. With modernc.org/sqlite, put `_txlock=immediate` in the connection string. The wait moves to the start of the transaction, where `busy_timeout` does apply.

I checked this with a small program that runs the transaction above 100 times in each of 8 goroutines.

| Setting | Failures (of 800, three runs) | Final value |
|---|---:|---:|
| Default (`DEFERRED`) | 692, 693, 625 | 108, 107, 175 |
| `_txlock=immediate` | 0, 0, 0 | 800, 800, 800 |

The failure rate is high because this is an extreme case, with every transaction competing for one row. The first error in each run had the code `5` or `517`. Those are `SQLITE_BUSY` and `SQLITE_BUSY_SNAPSHOT`. Both messages start with `database is locked`.

Before you change the setting, check whether you need a transaction at all. A single statement, `UPDATE t SET v = v + 1 WHERE k = 1`, does the work of the one above. With the read and the write in one statement, no other commit can get in between. You need `IMMEDIATE` only when the calculation has to happen in Go.

With `_txlock=immediate`, a transaction that only reads takes the write lock too. Open read transactions with `sql.TxOptions{ReadOnly: true}`, and the driver starts them as `DEFERRED`.

## Only two idle connections are kept by default

`database/sql` returns used connections to a pool, but it keeps [only two by default](https://pkg.go.dev/database/sql#DB.SetMaxIdleConns) and closes the rest. For a database across a network, it can be right to keep fewer unused connections. In SQLite, each connection has its own open file and its own page cache. With three or more goroutines reading at once, you keep closing and opening connections, and you throw the cache away each time.

I ran 16 goroutines, each reading one row by primary key, for 2 seconds at a time. I alternated between the two settings, four runs each.

| `MaxIdleConns` | Reads per second |
|---:|---:|
| 2 (default) | 159,459–195,125 |
| 16 | 251,616–265,679 |

By median, the difference is about 1.4 times. I measured on an Apple M4 that was busy with other work, so look only at the ratio. In DevCloud, DynamoDB `GetItem` went from 22,196 to 55,602 a second. The same change also stopped copying the response body, so that gain is not from `MaxIdleConns` alone.

DevCloud uses 16 for each database. It does not limit the number of open connections, so requests beyond 16 are served without waiting.

## Should every commit wait for the disk?

If your service can lose its last few commits, it does not have to wait for the disk on every commit. The default for `synchronous` in SQLite is `FULL`, which syncs to disk on every commit in WAL mode. With `NORMAL`, it syncs only at a checkpoint, when the contents of the WAL move to the database file. The [SQLite documentation](https://www.sqlite.org/pragma.html#pragma_synchronous) describes the difference.

- You lose nothing when the process dies.
- When the power goes out or the operating system crashes, recent commits may be rolled back. The file is not corrupted.

I measured `PutItem` with 16 clients on `ubuntu-latest` in GitHub Actions. The handler time without HTTP fell from 301µs to 135µs per write. On an Arm runner it fell from 239µs to 77µs.

This setting gives up some durability for speed. DevCloud is an emulator for local development. If a power failure loses the last few writes, you can make them again. For a service that keeps user data, the conclusion would not be the same. So I made this change in a PR of its own and described it in the configuration documentation.

## Settings apply to each connection

`busy_timeout` and `synchronous` belong to a connection, not to the database.

```go
db.Exec("PRAGMA busy_timeout = 5000") // applies to one connection in the pool
```

`db.Exec` picks one connection from the pool and runs there. The other connections, and any opened later, keep the defaults. It works while you test alone and fails once requests overlap. Put the settings in the connection string and they apply to every connection. This is [DevCloud's connection string](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/internal/storage/sqlite/store.go#L126-L144).

```go
return dbPath + "?_pragma=busy_timeout(5000)&_pragma=synchronous(NORMAL)&_txlock=immediate"
```

To check that a setting applies to every connection, open two at the same time.

```go
db.Exec("PRAGMA busy_timeout = 5000")
r1, _ := db.Query("PRAGMA busy_timeout") // not closed, so it holds its connection
r2, _ := db.Query("PRAGMA busy_timeout") // so this one opens a new connection
```

The first returns `5000` and the second returns `0`. After you move the settings to the connection string, keep a test like this one. If you switch drivers and lose a setting, it shows right away.

`journal_mode=WAL`, on the other hand, is recorded in the database file, so you need to run it only once. Parameter names differ between drivers. mattn/go-sqlite3 uses names such as `_busy_timeout`, and it applies 5 seconds even if you do not set it. modernc.org/sqlite does not wait unless you set it. When you change drivers, check the connection string too.

## Separate pools for reads and writes

When `_txlock=immediate` is not enough, a common setup is to open two `*sql.DB`s and use one only for reads and one only for writes.

```go
write, _ := sql.Open("sqlite", path+"?_txlock=immediate&_pragma=busy_timeout(5000)")
write.SetMaxOpenConns(1)

read, _ := sql.Open("sqlite", path+"?_pragma=query_only(1)&_pragma=busy_timeout(5000)")
read.SetMaxIdleConns(16)
```

SQLite allows only one writer at a time anyway. The difference is where the others wait. With several connections, each one sleeps for a moment and tries again. Nothing guarantees that the first to arrive is the first served, and an unlucky one goes over 5 seconds and fails. With one connection, writes wait in order in the queue of `database/sql`. If the `context` is cancelled while waiting, the caller leaves at once. With `query_only` on the read pool, code that writes there by mistake gets an error immediately.

The cost is that your code has to say whether it reads or writes. If you hold a write transaction and run another query on the same pool, it waits for the only connection and blocks itself forever. DevCloud uses `_txlock`, which did not require splitting the existing code. For a new project with many writes, consider separate pools from the start.

Either way, keep transactions short. If you send an HTTP request inside a write transaction, every write stops until it returns. A read that stays open is a problem too. A checkpoint cannot move past a point that someone is still reading, so [the WAL file can keep growing](https://www.sqlite.org/wal.html). A missing `rows.Close()` is a common cause.

## No setting makes two servers on one database safe

When I started two DevCloud servers on the same data directory, updates disappeared. Of 600 increments that were answered as successful, only 282 remained. SQLite's locks protect each write. They do not protect a server's whole read, calculate, and write sequence from another process. Now the server takes a lock file in the data directory when it starts, and refuses to start if someone else holds it.

That lock uses SQLite too. It opens an exclusive transaction on a small database file and never closes it. However the process dies, the operating system releases the lock. I did not have to call a different lock API for each operating system. I have not tested it on Windows yet.

## Wrapping up

| Question | Symptom | Setting |
|---|---|---|
| Do you have transactions that read and then write? | `database is locked` at once, despite `busy_timeout` | `_txlock=immediate` |
| Do three or more goroutines read at once? | Concurrent reads are slower than expected | `SetMaxIdleConns` |
| Can you lose recent commits in a power failure? | Writes wait for the disk | `synchronous=NORMAL` |
| Do you set PRAGMAs with `db.Exec`? | Fails only sometimes | Move them to the connection string |

The changes are in [#231](https://github.com/skyoo2003/devcloud/pull/231), [#223](https://github.com/skyoo2003/devcloud/pull/223), [#228](https://github.com/skyoo2003/devcloud/pull/228), and [#232](https://github.com/skyoo2003/devcloud/pull/232).
