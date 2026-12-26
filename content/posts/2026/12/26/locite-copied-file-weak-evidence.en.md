---
title: "I Copied the Files and the Confident Answers Disappeared: Judging Evidence by Score Gaps"
description: "Copying every file once cut the questions with strong evidence in the local RAG app Locite from 158 to 6. Why it happened, and how removing copies before reranking fixed it."
date: 2026-12-26T19:00:00+09:00
tags: [rag, search, evaluation, rust, locite]
---

Locite is a RAG app that answers questions with evidence from the documents on your computer. I copied its whole evaluation folder, so that every document existed twice, and asked the same questions. No information had changed. But the questions judged to have strong evidence fell from 158 of 212 to 6.

Real document folders are full of files like "Contract copy" and "Report (1)". The user just has the same document twice, and the app suddenly says that the evidence is weak. The code is from [`a207767`](https://github.com/skyoo2003/locite/tree/a20776771bd8f26b21ba0c352fbeba9754a3cc1c), version 0.1.13.

## How the app judged evidence

Before it writes an answer, Locite decides whether the search results are good enough as evidence. This keeps it from making up something plausible when the answer is not in the documents.

One signal is how far the top passage is ahead of the second. A reranking model scores how well each passage from the search matches the question, and the passages are put in a new order. If one passage answers the question exactly, only that passage scores high. If the scores are all close together, there is probably no exact match.

These are the rules for the default reranker, mMARCO MiniLM. The scores are the raw output of the model (logits), not converted to a range of 0 to 1, so they can be negative.

```text
top score < -4.5                            → no evidence
top score ≥ 0    and gap to second ≥ 0.5    → strong
top score ≥ -2   and gap to second ≥ 0.5
                 and the question's words
                 appear close together      → strong
otherwise                                   → weak
```

One question made me look at the gap as well as the score. The evaluation set has a Japanese question about how long a patent lasts. The documents contain no patent law, so the app should not answer. But a copyright clause uses similar words, and it scored 1.12. The app gave the copyright term as the patent term, with a citation. The gap to the second passage was 0.32. Once the gap was part of the rule, the verdict became weak.

So the gap detects a case where many passages cover a similar topic and none is an exact match. Copies break this signal.

When you copy a file, a passage identical to the top one, letter for letter, comes second. Its score is the same. The gap becomes 0, and the app decides that there is no exact match. This happens even to questions where the top passage was far ahead, the ones with a clear answer.

| | First | Second | Gap | Verdict |
|---|---:|---:|---:|---|
| Without copies | 6.1 | 2.4 | 3.7 | strong |
| With copies | 6.1 | 6.1 (same text) | **0** | weak |

I made up these numbers as an illustration. However high the top score is, the result is the same.

Copies did other damage too. The number of candidates to rerank and the number of passages given to the model are both fixed, so each copy pushed out another passage.

## Removing duplicates on the results screen is too late

Copies have to be removed before the scores are compared. If you think of duplicates as a display problem, you merge identical items in the last step. But the evidence has already been judged by then, and the gap was already 0.

So the app takes copies out [right after the first ranking](https://github.com/skyoo2003/locite/blob/a20776771bd8f26b21ba0c352fbeba9754a3cc1c/src-tauri/src/rag/hybrid.rs#L555-L565). A short function sets aside every candidate whose text has already appeared.

```rust
fn take_copies(candidates: &mut Vec<Candidate>) -> Vec<Candidate> {
    let mut seen = HashSet::new();
    let (own, copies) = std::mem::take(candidates)
        .into_iter()
        .partition(|c| seen.insert(c.detail.text.clone()));
    *candidates = own;
    copies
}
```

The reranker and the evidence check see each text only once. An answer also cites the same text only once.

The app does not hide the copies. Users sometimes need to know which folder a file is in. The search results show copies right after the original, and count them separately so that they take no other result's place.

The number of copies needed a limit too. If there are ten copies and no other passage, there is no second passage to compare with, and weak evidence may look strong.

### Where to remove duplicates

There are several places to do it, and each has a drawback.

| Place | Problem |
|---|---|
| Store only one when indexing | Deleting the original can remove its copies from the search too. You also lose which folders they are in |
| **Right after the first ranking** | Copies still take up places among the first candidates |
| After reranking | The reranker reads the copies, which wastes places and time |
| When showing results | The verdict is already made |

It has to be before the scores are compared, but not so early that you lose information the user wants to see. Right after the first ranking meets both. I come back to the problem it leaves in the results below.

## When comparing documents, show the copies

The feature that compares documents side by side is an exception. If two contracts contain the same clause, that is evidence that both documents have it, so both must be shown.

## Results

After the fix, the verdicts with copies are almost the same as without them. The table shows how many questions were judged to have strong evidence. "With copies" means that every file was copied once. The number in parentheses is all the questions that have an answer.

| Evaluation set | Without copies | With copies, before | With copies, after |
|---|---:|---:|---:|
| English (41) | 33 | 1 | 33 |
| Korean (51) | 38 | 1 | 38 |
| Korean office documents (60) | 42 | 1 | 42 |
| Japanese (30) | 23 | 2 | 24 |
| Chinese (30) | 22 | 1 | 22 |
| Total (212) | 158 | 6 | 159 |

Without copies, the ranking, scores, and verdict of every question are exactly as before. With copies, nDCG@10 rose by 0.005. The 95% interval is -0.010 to +0.022, so I cannot say that there is a difference. nDCG@10 is a score from 0 to 1 for how near the top the right passages are among the first 10 results.

I did not find out why Japanese gained one. Before reranking, the keyword search and the vector search fetch 50 passages each. Copies take up places among them, which may have changed the first ranking a little.

Among questions with no answer, the number wrongly judged strong went from 6 to 7 in Korean and did not change elsewhere. Before the fix, almost every question came out weak when there were copies, so the app seemed good at rejecting questions with no answer. In fact, it was rejecting almost everything.

## A test you can run without knowing the answers

Even if you don't know the right answers, you can find bugs like this by changing the documents and comparing the results. The evaluation set did not show this bug, because its documents had no duplicates. Writing more questions would not have found it either. I found it by keeping the questions and changing the documents.

If you know how the result should change when the input changes, you can test without a right answer. This is called metamorphic testing. RAG has several such rules.

| What you change | What you expect |
|---|---|
| Copy every document once | The same verdicts and answers |
| Change the order of indexing | The same ranking |
| Add many unrelated documents | Questions that had an answer still get one |
| Remove the document with the answer | No answer |

I measured only the first row for this post. If your project cannot afford to build an evaluation set, you can start with twenty questions you ask often and this table. If you do only one, I recommend the last. If the app still answers confidently with the source removed, it is not answering from the documents.

## What is still unsolved

Only passages with identical text count as copies. A slightly edited version is a different text, and grouping versions is handled separately. I did not measure this with other rerankers.

Copies under a different name change the results a little. Locite embeds the file name with the text, so the vector for `Contract (1)` is slightly different from the one for `Contract`. When I measured with renamed copies, English had 32 instead of 33.

The threshold for the gap has to be set again for each model. For the Qwen3 reranker, which Locite also supports, a gap of 0.5 did not help. It pushed 16 questions with an answer down to weak and rejected none of the questions without one. So for that model the app ignores the gap and only raises the score threshold to 5.0. If you change the reranker and keep the old thresholds, you get wrong verdicts and no error.

## Wrapping up

The gap between first and second place is useful for judging evidence, but it assumes that the candidates have different content. Two identical passages break that assumption. If your RAG system decides whether to answer from a score gap or from the distribution of the top results, I recommend one test. Copy all your evaluation documents once and run it again. If the results change, you are removing duplicates too late.

The decision and measurements are in [ADR-113](https://github.com/skyoo2003/locite/blob/a20776771bd8f26b21ba0c352fbeba9754a3cc1c/docs/decisions.md#L5168), and the change is in [#316](https://github.com/skyoo2003/locite/pull/316).
