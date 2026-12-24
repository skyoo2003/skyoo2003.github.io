---
title: "Why Vector Search Was 10x Slower in Encrypted SQLite: SQLCipher and the Page Cache"
description: "Profiling a 180 ms search over 100,000 vectors in a SQLCipher database, cutting it to 17 ms with cache_size, and what that meant for reader connections and quantization."
date: 2026-12-24T10:00:00+09:00
tags: [sqlite, sqlcipher, vector-search, performance, locite]
---

[The previous post](/en/posts/2026/12/24/korean-full-text-search-sqlite-fts5/) covered keyword search in Locite. This one covers vector search. Locite keeps document text, vectors, and the keyword index in one database file encrypted with SQLCipher. In that setup, searching 100,000 vectors took 180 ms. The same data in an unencrypted database took 30 ms.

Changing one setting, `cache_size`, brought the search down to 17 ms with encryption still on. This post explains the cause and the design choices that followed.

## Test conditions

Vector search uses [sqlite-vec](https://github.com/asg017/sqlite-vec) 0.1.9, a SQLite extension. The `vec0` table in this version has no approximate nearest neighbor (ANN) index, so each query computes the distance to every vector. The time grows in proportion to the number of vectors.

- The machine is an Apple M4 with 10 cores and 16 GB of memory.
- The data is random 384-dimension vectors of length 1, and each query asks for the top 10.
- Each run creates a database, opens a new connection, sends 3 warm-up queries, and times 100.
- The build used rusqlite 0.43.0, which bundles SQLCipher 4.20.0.

The code is still available in [`spikes/sqlcipher_vec`](https://github.com/skyoo2003/locite/tree/56a02815092142740babb03d024a50094fc5395b/spikes/sqlcipher_vec). Locite now uses rusqlite 0.44.0, and I have not repeated the measurements on it.

## Distances took only 8% of the time

I collected stacks for 12 seconds with the macOS `sample` tool during the 100,000-vector search. These functions had the most samples:

| Function | Share | What it does |
|---|---:|---|
| `sha512_block_armv8` | 56% | Verifies page integrity |
| `pread` | 12% | Reads the file |
| `vec0Filter_knn_chunks_iter` | 8% | Computes vector distances |
| `aes_v8_cbc_encrypt` | 7% | AES work |

More than half of the samples, 56%, were in SHA-512.

According to its [design documentation](https://www.zetetic.net/sqlcipher/design/), SQLCipher encrypts the database page by page and stores an HMAC with each page. It recomputes that value whenever it reads a page from disk, to check that nothing changed. A decrypted page stays in SQLite's page cache, and it is not verified again while it is there.

The problem was the size of that cache. SQLite's [default `cache_size`](https://www.sqlite.org/pragma.html) is about 2 MB, and the database with 100,000 vectors is 160 MB. In a full scan, the first pages are evicted long before the scan ends, so the next query starts over. Having the file in the operating system's disk cache does not help, because the pages there are still encrypted. **Every query was reading, verifying, and decrypting 160 MB.**

## Making the cache larger than the database

I set the cache to 1 GiB when opening a connection. SQLite reads a negative value as KiB instead of a number of pages.

```sql
PRAGMA cache_size = -1048576;
```

The table shows the p50 of two runs.

| Vectors | Database | Encrypted, default cache | Encrypted, 1 GiB cache | Plaintext, default cache |
|---:|---:|---:|---:|---:|
| 100,000 | 160 MB | 183.1 / 179.9 ms | 16.9 / 16.7 ms | 30.3 / 29.6 ms |
| 300,000 | 478 MB | 545.3 / 541.5 ms | 50.7 / 50.6 ms | 90.5 / 89.9 ms |

At 100,000 vectors the search became 10.7 times faster. The table does not show that an encrypted database beats a plaintext one. Plaintext ran only with the default cache, where it still copies every page with `pread` on each query. I did not compare the two with a large cache on both sides.

At 1,000 vectors, all three setups stayed under 0.3 ms. The problem does not appear while the database fits in the cache, so a test with little data will miss it.

The 1 GiB is a ceiling and is not reserved up front. SQLite allocates memory as it reads pages, so a small database uses little. The tradeoff is that decrypted content stays in process memory for longer. Locite never writes that content to a file, and it relies on macOS, which encrypts swap by default, if memory is swapped out.

## More connections mean more caches

Each connection has its own page cache. Locite keeps four reader connections open, and at first it assigned requests to them in turn. That way, all four decrypt and hold the same pages, and it takes four searches before every cache is warm.

I changed [`Db::read`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/storage/db.rs) to pick the free connection with the lowest number.

```rust
// Lowest free reader first, so a lone caller keeps hitting reader 0 and its warm page cache.
let free = self.readers.iter().find_map(|m| match m.try_lock() {
    Ok(g) => Some(g),
    Err(TryLockError::Poisoned(e)) => Some(e.into_inner()),
    Err(TryLockError::WouldBlock) => None,
});
```

A desktop app has one user, so most queries go to connection 0 and one cache stays warm. Requests wait on connections in turn only when all four are busy.

`PRAGMA soft_heap_limit` keeps the four connections from growing to 1 GiB each. It applies to the whole process. When SQLite's heap gets close to the limit, it reuses cached pages instead of adding more.

## How much does quantization help?

Smaller vectors mean fewer bytes to read. I stored the same 300,000 vectors in three formats. Recall@10 is the share of the exact top 10 that the search found.

| Format | Vector size | Default cache | 1 GiB cache | Recall@10 |
|---|---:|---:|---:|---:|
| float | 461 MB | 541.8 ms | 53.8 ms | 1.000 |
| int8, `'unit'` | 115 MB | 168.6 ms | 44.7 ms | 0.825 |
| int8, rescaled | 115 MB | 168.9 ms | 44.8 ms | 0.970 |
| bit | 14.4 MB | 20.7 ms | 2.6 ms | 0.101 |

With the default cache, int8 is 3.2 times faster than float. Page verification is the limit there, so cutting the bytes to a quarter pays off almost in full. With a large cache the gain shrinks to 13% at 100,000 vectors and 17% at 300,000. A profile of int8 in that setup put 90% of samples in the distance computation, with no HMAC or `pread`. The bottleneck had changed from page verification to distance computation.

The range of values matters for int8 too. The `'unit'` mode in sqlite-vec maps -1 to 1 onto int8. The components of a 384-dimension unit vector sit near ±0.05, so most of the int8 range goes unused. Mapping -0.25 to 0.25 onto the full range raised recall from 0.83 to 0.97 at the same speed.

Locite still stores floats. The time saved with a warm cache is small, and I measured recall only on random vectors, not real embeddings. The main benefit of int8 is memory. It becomes worth another look when there are enough vectors for the cache to be a burden.

## In the real app

I chose 100,000 vectors to find the limits. A test library of 2,000 files produced 12,135 chunks, and search p95 there, keywords included, was 20 ms or less. Scaling the measurements in proportion, a 100 ms budget covers about 55,000 vectors with the default cache and about 590,000 with the large one. Those two figures are estimates.

## Wrapping up

If you run full scans on SQLCipher, check these three things:

1. Is the database, or the table you scan, larger than `cache_size`? If so, every query verifies and decrypts all of it again.
2. Does your connection pool spread requests over several connections? Then you pay to warm the cache once per connection.
3. Is there a limit on the memory of all connections together? `cache_size` applies to each connection, and `soft_heap_limit` applies to the process.

The largest cost here was verifying the same pages again on every query. Switching the vectors to int8 with the default cache gives 56 ms at 100,000 vectors, with lower recall. Keeping floats and enlarging the cache gives 17 ms.

The full measurements are in [ADR-001 and ADR-004](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/docs/decisions.md).

[The next post](/en/posts/2026/12/24/rag-where-answers-get-lost/) looks at where facts get lost when search results become an answer.
