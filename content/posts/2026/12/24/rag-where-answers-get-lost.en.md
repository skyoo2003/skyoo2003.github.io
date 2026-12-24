---
title: "Where RAG Answers Get Lost: Every Right Passage, Barely More Answers"
description: "Measuring whether a local RAG app loses facts in the search, to the other passages in the prompt, or in the answer model, by asking the same questions under three conditions."
date: 2026-12-24T11:00:00+09:00
tags: [rag, llm, evaluation, search, locite]
---

When a RAG system gives incomplete answers, the search is the first thing you fix. A model can't answer from a passage it never saw, so that order makes sense. I worked that way on [Locite](https://github.com/skyoo2003/locite) too, and the search rankings kept improving. The number of facts in the answers hardly moved.

So I measured where the answers were being lost. Supplying every passage the search had missed raised the key facts in the answers by only 3 to 8%. Removing the passages that did not hold the answer raised them by 33 to 117%.

## How Locite builds an answer

Locite searches the documents on your Mac and answers questions about them. It builds an answer in four steps:

1. It searches by keyword and by vector, then a reranking model reorders the top candidates.
2. It puts up to 6 of the top passages in the prompt, within 1,500 tokens.
3. A local model, Phi-4-mini, answers and adds a source number to each sentence.
4. The app drops sentences that have no source or that their source does not support, and shows the rest.

Because of step 4, a sentence without support never reaches the screen. A correct sentence may be dropped too.

The evaluation set has English, Korean, Japanese, and Chinese questions about public statutes and agreements. Each question lists the **key facts** its answer should contain, and the evaluation counts how many appear in the answer on screen. For "How many days in advance must notice of dismissal be given?", the key fact is "30 days".

## A deeper search, the same answers

I first tried reranking more candidates. The app reranks the top 5 for an answer. With 30, a right passage that ranked sixth or lower gets a chance to move up.

In Korean that worked as intended. Of 65 expected passages, the number that reached the model rose from 53 to 59. The key facts in the answers went from an average of 39.3 to 38.7 out of 110. Three runs with different seeds ranged from 37 to 42, so that is no change.

Across those runs the deeper rerank gained 25 facts and lost 27. In one question the model copied the right clause but cited nothing, so the sentence was dropped.

I had also tried adding the passages before and after each result. The model answered fewer questions. Out of 20 Japanese questions, the average number answered fell from 14.2 to between 5.2 and 11.6. Replies that said the answer was not found stayed at 0 to 2 of 22. What fell was citations. The share of sentences with a citation dropped from 60% to 41%.

Both experiments tried to improve the passages given to the model, and neither improved the answers. The evaluation could not tell me why.

## Asking the same question three ways

To separate the causes, I added a `--supply` option to the evaluation tool. The prompt, the token limit, and the source checks stay the same. Only the passages change.

| Condition | Passages given to the model | What it shows |
|---|---|---|
| A | The search results as they are | The app today |
| B | Missed passages replace the lowest-ranked ones that don't hold the answer | A perfect search |
| C | Only the passages that hold the answer | No distracting passages |

A large gain from A to B means the search is the bottleneck. A large gain from B to C means the other passages are. If neither is large, it is the answer model.

I set the threshold at 15% before running anything. If the three seeds did not all fall on the same side of it, the result would count as unclear. Fixing it first kept me from picking a convenient one after seeing the numbers.

## Results

I ran all 188 answerable questions on three seeds and added up the key facts on screen.

| Language (key facts) | A | B | C | B/A | C/B |
|---|---:|---:|---:|---:|---:|
| English (288) | 99 | 102 | 136 | 1.03 | 1.33 |
| Korean (357) | 118 | 126 | 190 | 1.07 | 1.51 |
| Japanese (156) | 38 | 41 | 89 | 1.08 | 2.17 |
| Chinese (192) | 42 | 44 | 64 | 1.05 | 1.45 |

All four languages gave the same verdict. A perfect search adds almost nothing, and clearing away the other passages adds a lot. No single seed disagreed.

There was little to gain from the search because it was already doing most of its job. In A, 170 of the 215 expected passages reached the model. B changed the passages in only 40 of the 188 questions.

## Why C should not be taken at face value

The table seems to say "send fewer passages". But many of the answers gained in C were pasted from a source.

If I leave those answers out, only Japanese still gains clearly from B to C.

| Language | B, without pasted answers | C, without pasted answers |
|---|---:|---:|
| English | 53 | 55 |
| Korean | 66 | 67 |
| Japanese | 26 | 53 |
| Chinese | 25 | 21 |

In the other languages, a model that sees only the right clause pastes that clause. The answer is not wrong, but it does not show that the model read or summarized any better.

C is also a condition you cannot build. No search removes every passage that lacks the answer. A single passage tells the model which one is right and leaves no wrong one to cite. Read C as an upper bound.

## So, fewer passages?

What you can do in practice is lower the limits. Around the same time I tested two settings: 900 tokens instead of 1,500, and 3 passages instead of 6. I adopted neither.

At 900 tokens, the key facts rose in all four languages. In English, though, the share of sentences whose source holds the stated fact fell from 67.0% to 62.7%. The floor I had set in advance was 65.6%. The extra facts in English and Korean were again pasted text.

With 3 passages, questions that need several documents lost their second one. Key facts on those questions, over all four languages, fell from 26 to 22.

Passages without the answer get in the way, but you don't know which ones those are before answering. Cutting the count also cuts passages you need.

## Facts that are written, then dropped

The last step of building an answer loses facts too. I compared the model's raw reply, before the source checks, with the answer on screen.

| Condition | Key facts in the raw reply | Key facts on screen |
|---|---:|---:|
| A | 585 | 297 |
| B | 646 | 313 |
| C | 789 | 479 |

In B, more than half of the facts the model wrote never reached the screen. Even in C, almost 40% were dropped. For the Japanese question about dismissal notice, one seed of B stated the right fact and failed the checks, while the answer in C passed.

Some sentences should be dropped. A sentence can state a correct fact and cite the wrong passage, and dropping that one is right. I have not traced which check drops what.

## How far these results go

- There is one answer model, Phi-4-mini. A larger model may be less distracted by other passages.
- The questions are mostly about statutes and agreements, with a few dozen per language.
- I did not measure the effect of position. In B, a supplied passage goes at the end of the list. [Research](https://aclanthology.org/2024.tacl-1.9/) has found that models use information in the middle of a long input less well, so position may be mixed into these results.
- Questions with no answer in the documents are not included. With fewer passages, the model might answer more of the questions it should refuse.

None of this means that search doesn't matter in RAG. For this app and this evaluation set, the search was already doing most of what it could. In a system whose search often misses the right passage, B would show a large gain.

## Wrapping up

The measurement did not change how the app behaves. It made search tuning a lower priority and gave me a reason to study the sentences that the source checks drop.

If you are building a RAG system, you can run the same experiment with a few dozen questions whose right passages are marked. Compare the search results as they are, the results with the missing passages filled in, and the right passages alone. It is worth doing before you push your search metrics further. Use the same prompt and post-processing for all three, and write down your threshold before the first run.

The full measurements are in [ADR-110, ADR-109, ADR-097, and ADR-060](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/docs/decisions.md), and the evaluation tool is [`eval.rs`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/examples/eval.rs).

[The next post](/en/posts/2026/12/24/coreml-cache-ocr-results/) tracks down why the same build gave different OCR results from run to run.
