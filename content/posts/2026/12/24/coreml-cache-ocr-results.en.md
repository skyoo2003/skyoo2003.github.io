---
title: "Same Build, Different OCR Results: Tracking Down a Vanishing Core ML Cache"
description: "Indexing the same files with the same build gave over 1,000 fewer chunks on some runs. The first explanation, machine load, was wrong. The cause was a Core ML cache deleted mid-run."
date: 2026-12-24T12:00:00+09:00
tags: [macos, ocr, core-ml, debugging, rust, locite]
---

While measuring indexing speed in [Locite](https://github.com/skyoo2003/locite), I got different results from run to run. Indexing the same 2,000 files with the same build did not always give the same number of chunks.

| Run | Chunks |
|---|---:|
| Build before a change, first run | 12,472 |
| Build before the change, second run | 11,336 |
| Build after the change | 11,750 |

A chunk is a piece of a document, cut to a size that search can use. With 1,136 chunks missing, that much text cannot be found. Yet every document was marked as indexed, and the benchmark showed no error.

This post is about finding the cause. The first explanation I wrote down was wrong.

## Moving parsers out of the app

I noticed the problem while moving PDF and image handling into separate processes. Until then, PDFium, which reads PDFs, and Apple Vision, which recognizes text, ran inside the app. When a broken PDF crashed PDFium, the app went down with it. Rust also has no way to force a stuck thread to stop.

The app now starts its own binary as a helper process and sends it file contents through a pipe. A helper cannot use the network or write files, with one exception:

```text
~/Library/Caches/<app>/com.apple.e5rt.e5bundlecache
```

Vision compiles its model on first use and keeps it in this folder. In my tests, when the cache was empty and the helper could not write there, Vision read no text at all. So this one folder is writable.

Loading PDFium and Vision takes time, so a helper that finishes its work stays alive and takes the next file.

## The wrong guess

I already knew about the varying chunk counts then. They also appeared in the build before the change, so the helpers were not to blame. Many of those runs had shared the machine with other jobs. I wrote in the decision record that OCR yields less text when the machine is loaded, and moved on.

It sounded plausible, and I had never tested it. Later I reopened the question as an issue and separated the conditions. I ran 200 scanned PDFs, 300 pages in all, through the real indexing queue and helpers, three times for each combination.

| Cache | Load | Chunks (3 runs) |
|---|---|---:|
| Empty | None | 1,034 |
| Empty | 10 busy processes | 1,034 |
| Filled | None | 1,034 |
| Filled | 10 busy processes | 1,034 |

All twelve runs gave 1,034 chunks, with the same count for every document. Load was not the cause.

## What if the cache disappears mid-run?

The lead came from the cache folders left by the December benchmark runs. The folders were there, but the files inside were gone, and many had been emptied in the same second. `~/Library/Caches` is a place the system may clear.

I had already shown that starting with an empty cache is harmless. What remained was a cache emptied **during** a run. So I started indexing and deleted the cache files 20 seconds in.

| Condition | Runs | Chunks | Documents without text |
|---|---:|---:|---:|
| Deleted before the run | 1 | 1,034 | 0 |
| Deleted 20 s into the run | 1 | 195 | 145 |
| Deleted 20 s into the run, OCR inside the app process | 1 | 87 | 175 |

145 of 200 documents lost their text. The third row is the old design without helpers. It fails the same way, which fits the missing chunks in the build before the change.

The failure happens like this:

1. The cache files disappear while a helper has the Vision model open.
2. From then on, every Vision request in that process fails. It does not rebuild the cache.
3. The indexing queue removes a page from its list after one failed OCR.
4. Failing is much faster than succeeding. The broken helper keeps taking pages from the queue and fails them all within seconds.

Reusing helpers is reasonable, and so is a queue that tries each page once. Together, they let one broken process keep taking the remaining pages and failing them.

There were errors, too. The app logged a warning for every page. The benchmark did not print the log, so the loss only looked silent.

## Throwing away the broken process

A new process rebuilds the cache and works normally, so the fix is short. [`HelperPool::call`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/ingest/isolate.rs#L201) tries a failed OCR page once more in a new process.

```rust
let resp = self.run(helper, req)?;
if ocr_failed(&resp) {
    return self.run(self.spawn()?, req);
}
Ok(resp)
```

`run` no longer keeps a helper whose OCR failed.

```rust
// Core ML's cache can be emptied while Vision has the model open. Vision then
// fails every page until its process ends (ADR-106).
if killed.is_none() && !ocr_failed(&resp) {
    lock(&self.idle).push(helper);
}
```

I decided against putting the failed page back in the queue, because the same broken helper could take it and fail again. The retry has to run **in a new process** to succeed.

I repeated the test five times, deleting the cache 20 seconds into each run. Every run gave 1,034 chunks, with equal counts for every document. The cache files were back afterward.

## The sandbox exception had the wrong path

Looking at the same cache turned up another bug. The writable path had to begin with `/Users/<name>/Library/Caches`. With a home folder anywhere else, such as on an external disk, the rule did not match, and all OCR failed while the cache was empty. The rule was also broad enough to let a helper write into the model caches of other apps.

The helper now looks up the real home folder and [builds a rule](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/ingest/isolate/sys.rs#L113) for only the two names this app can have. If it finds no home folder, it exits instead of running without a sandbox.

The function used here, `sandbox_init`, is marked as deprecated in the macOS manual. I'm describing what Locite does, not recommending it for a new project.

## What running it on Linux showed

Locite has no Linux build yet, but the helper code was written with Linux in mind. Compiling it and running its tests exposed two problems that I had missed by reading.

First, `PR_SET_PDEATHSIG`, which signals a process when its parent dies, reacts to the end of [the thread that created it](https://man7.org/linux/man-pages/man2/PR_SET_PDEATHSIG.2const.html), not of the app. When the thread that started a helper ended, the helper died, even while reading a file for another thread. It now watches a pidfd that refers to the app process.

Second, a crashing helper left a core dump that held the document in plaintext. Encrypting the index does little good if files like that are left behind. On systems that pipe core dumps to a program, [`RLIMIT_CORE` is ignored](https://man7.org/linux/man-pages/man5/core.5.html), so the helper sets `PR_SET_DUMPABLE` to 0.

## What I still don't know

- I never found out what emptied the cache during the December runs. I deleted it by hand to reproduce the problem. A macOS cleanup is my guess, and I have not confirmed it.
- That Vision keeps failing after the cache disappears is something I observed. I have no Apple documentation to back it up.
- I tested the fix on the 200 scanned documents, but have not rerun the full set of 2,000 files.
- Pages that lost their text in earlier versions do not recover on their own, because the database never recorded which ones they were.

## Wrapping up

The clue had been there from the start. I knew OCR failed without this cache, and I had made a sandbox exception for that reason. I had only thought about a cache that was missing at the start, not one that vanished halfway.

Writing down a guess without testing it was also a mistake. [ADR-106](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/docs/decisions.md) now corrects that part of ADR-084. When I write down a guess, I should label it as one and note how to test it.

[The next post](/en/posts/2026/12/24/airgap-tla-plus-race/) covers a race condition I found while checking the app's network switch with TLA+.
