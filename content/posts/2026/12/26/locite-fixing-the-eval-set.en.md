---
title: "RAG Evaluation Sets Have Bugs Too: Why I Stopped Trusting the Number of Answers"
description: "The evaluation of the local RAG app Locite passed wrong answers, counted copied text as improvement, and had questions with two right passages. How I found and fixed each problem, with measurements."
date: 2026-12-26T20:00:00+09:00
tags: [rag, llm, evaluation, locite]
---

I changed one line of a prompt, and the average number of Chinese questions answered rose from 8.8 to 13.4 out of 20. I did not adopt it. Almost all the extra answers were copied straight from a source.

Locite searches the documents on your computer, answers questions with a local model, and cites a source for each sentence. In an [earlier post](/en/posts/2026/12/24/rag-where-answers-get-lost/) I used its evaluation set to find where answers get lost. This post is about fixing the evaluation set itself. The code is from [`a207767`](https://github.com/skyoo2003/locite/tree/a20776771bd8f26b21ba0c352fbeba9754a3cc1c), version 0.1.13.

The tables in this post were measured at different times, with different numbers of questions and different versions of the app. Compare numbers only within a table.

## A test that every answer passes is useless

The first evaluation checked whether an answer cited the expected file. In all four languages, every answer passed. That meant the test was too easy. An answer that cited the wrong clause of the right file passed too.

So for each question I wrote down the **key facts** that the answer must contain, as short strings such as "Prime Minister" or "2007". A script looks for these strings in the answer, and checks that the passage each sentence cites contains the same fact.

These are three of the Korean questions. The facts are the Prime Minister for `k01`, "promoting rights" and "fair use" for `k02`, and the Korea Legal Aid Corporation and mediating disputes for `k04`.

```json
{"id": "k01", "facts": [["국무총리"]]}
{"id": "k02", "facts": [["권익증진"], ["공정한 이용"]]}
{"id": "k04", "facts": [["대한법률구조공단"], ["심의ㆍ조정", "심의·조정", "심의, 조정", "심의 및 조정", "분쟁을 조정"]]}
```

An inner list holds different ways to write one fact, and the outer list holds the facts that must all be there. The first two spellings in `k04` differ only in which middle dot character they use. That is enough to make the strings different, so I list several spellings.

Scoring again by the new standard, 26 answers contained none of their key facts. In 13 sentences, the cited passage did not contain the fact. All of these had passed before.

| | Old standard (cites the expected file) | New standard (key facts in the answer) |
|---|---:|---:|
| English | 18 / 18 | 28 / 36 |
| Korean | 31 / 31 | 37 / 70 |
| Japanese | 17 / 17 | 15 / 37 |
| Chinese | 9 / 9 | 11 / 17 |

The units differ. The left column counts answered questions, and the right column counts the facts those answers should contain. The right column also includes some newly added questions. Even so, the left column is already at full marks, so no improvement could ever raise it.

You have to test the scorer too. I had seen three answers in the past with a real source and wrong content. I rewrote them by hand and gave them to the new scorer, and all three failed.

I did not let another model do the scoring. A local model is hardly more reliable than the model it would score, and calling an external one would break the rule that documents never leave the computer. String comparison does not understand sentences, but it gives the same result every time.

### Unanswerable questions that differ by one term

Questions with no answer are useless too if they are easy. If you ask a set of statutes for a recipe, refusing is easy. So for each language I took 8 questions that have an answer and changed a single term. The documents give the term of copyright, for example, but not the term of a patent. The search returns plenty of similar clauses, and the model receives passages that resemble the question but do not answer it.

Of the 8 questions it should not answer, the app answered 4 in Japanese, 2 in Chinese, and 1 each in Korean and English. By its overall refusal rate, 83 to 99%, the same app had looked fine. Don't use only questions on unrelated topics. Include some that differ by one term.

## One run is one sample

A single run cannot tell the effect of a change from chance. The random numbers a model uses to pick words are set by a seed. With the same seed, the answers are the same. For 22 Japanese questions, every answer matched across two runs. That makes it easy to believe that the results are stable. When I changed only the seed, 16 of the 22 answers changed.

The content of the answers depended on the seed, but the number of questions answered was stable, at 14 or 15. Since then, when I change the prompt or how sources are arranged, I compare the mean and range over several seeds. If one run gains two answers, you cannot tell whether the change or the seed did it.

## Most of the extra answers were copied

The prompt at the start of this post added a note to each source saying "cite facts from this source as [n]". When I read the extra answers one by one, many were copied from a source. So I counted answers in three groups: a list of sources one after another, a sentence copied from a source, and an answer in the model's own words.

| Chinese, mean of 5 seeds | Answered | Own words | Copied | Listed |
|---|---:|---:|---:|---:|
| Existing prompt | 8.8 | 4.6 | 4.2 | 0 |
| With a note on each source | 13.4 | 3.8 | 9.2 | 0.4 |

Copied answers grew by 5.0, more than the total gain of 4.6. Answers in the model's own words went down.

Not every copied answer was wrong. An answer that copies the right clause is useful. But one answer to a question about who is responsible for personal data pasted a clause on the powers of the supervisory authority, and it scored the same 1 point.

It is clearer when you include the questions with no answer. With this prompt, the app also answered more of those: from 1.8 to 2.8 in Chinese, and from 2.6 to 5.2 in Japanese. It had started to answer more often whether or not the documents held the answer.

## One digit in an example raised the number of answers

The prompt uses `[2]` as its example of a citation. Changing `[2]` to `[1]` raised the average number of English answers from 18.3 to 24.0. The likely reason is that the model tends to copy the example, and the best passage is usually number 1. Copying the example is not the whole explanation, though. When I changed the example to `[3]` in Chinese, only 5 of 156 answers cited number 3 first.

Here too, answers in the model's own words fell from 13.3 to 10.7, and copied answers rose from 5.0 to 13.0. The app also began to answer questions with no answer, all of which it had refused before.

I tried it again later, once I had the key facts measure. This time I wrote down the condition for passing before I ran it. In no language could the refusal rate for unanswerable questions fall below the worst seed of the existing prompt. Chinese averaged 77.7 of 90, short of the 79 it needed, and I stopped there. The example is still `[2]`.

The reason was visible in the new answers. Asked for the term of a patent, the app gave the term of copyright. Asked about the penalty in a sales contract, it pasted a clause about employment contracts. Every one of them had a citation.

If I had not written the condition down first, I would easily have let the difference between 77.7 and 79 go.

## Questions with two right passages

The search evaluation contained questions with more than one right passage. Each question had one passage marked as right, and the evaluation checked whether the search found it. Sometimes another passage held the answer too. A search that found that passage was right but was scored as wrong.

While writing 136 new questions, I set these rules.

1. Write each question while looking at the four passages most similar to the right one: the two nearest by vector and the two nearest by keyword.
2. If a neighboring passage contains all the key facts, drop the question. A script checks this.
3. The search ranking is not visible while writing questions. The tool does not accept a question as input.
4. Commit the questions before running the search. Do not edit or remove one because it ranks badly.

When I ran the check in rule 2 on the existing questions, it flagged 50. I left them as they were so that earlier results stay comparable. For those questions, a search scored as wrong may have been right.

There was one more reason to add questions. Japanese and Chinese had 20 scored questions each, so a single question could move the average by 0.05. Most of the changes I was considering had a smaller effect than that. With 60 questions, one question moves it by at most 0.017.

## The score depends on the words in the question

Questions in the language of the statutes scored high, and questions in everyday words scored much lower. Of the new questions that one document can answer, I wrote half in statutory terms and half in everyday words. The table shows the questions that were held out and not used for tuning. nDCG@10 is a score from 0 to 1 for how near the top the right passages are among the first 10 results.

| Without reranking, nDCG@10 | Statutory terms (15) | Everyday words (15) |
|---|---:|---:|
| Japanese | 0.833 | 0.400 |
| Chinese | 1.000 | 0.571 |

If you ask with the words in the document, the search finds almost everything. But nothing guarantees that users know those words. If you average the two kinds, the score reflects the mix more than the quality of the search. So I now read them separately.

If you write questions while looking at a document, it is easy to reuse its words. If the evaluation set you wrote yourself scores unusually well, suspect this first.

## Putting an interval on the difference

The evaluation report now prints a 95% interval with each difference from the previous result. It pairs the scores of each question before and after, and resamples them 4,000 times. If the interval contains 0, I do not call it an improvement. The seed is fixed, so the same input always gives the same interval.

The calculation takes a few lines.

```python
import random

def interval(before, after, rounds=4000, seed=0):
    rng = random.Random(seed)
    diff = [a - b for b, a in zip(before, after)]
    means = sorted(sum(rng.choices(diff, k=len(diff))) / len(diff) for _ in range(rounds))
    return means[int(rounds * 0.025)], means[int(rounds * 0.975)]
```

`before` and `after` must hold the scores of the same questions in the same order. Questions differ a lot in difficulty. If you compare the averages without pairing, that difference hides the effect of the change.

I also used this function to see how the interval depends on the number of questions. I assumed a change that raises the score by 0.5 on 15% of the questions and lowers it by 0.5 on 10%. The mean always rises by 0.025.

| Questions | 95% interval |
|---:|---|
| 20 | -0.075 to +0.125 |
| 60 | -0.033 to +0.092 |
| 200 | -0.010 to +0.060 |

Even with 200, the interval contains 0. An evaluation set of 200 questions cannot confirm an improvement of this size. Before you add questions, decide how large a difference you want to detect. Then use made-up scores to estimate how many questions you need. If you don't have enough, don't look only at the mean. Read the questions that changed, one by one. That is how I found the copied answers.

## Limits

A language model wrote the new questions. A different model checked them by picking the right passage out of five in shuffled order. It got all 136 right, but the two models are from the same family. That shows the questions are clear to such models, not that they are clear to people.

Key facts are compared as strings, so the evaluation misses the same meaning in other words. The script also misses a neighboring passage that gives the answer in different words.

## Wrapping up

If you build your own evaluation set, start with these questions.

1. Does it pass an answer that you made wrong on purpose?
2. When the number of answers went up, did the app also answer more questions that have no answer?
3. How far does one question move the average? Is that less than the effect of the change you are considering?
4. Do passages not marked as right also contain the answer?
5. Did you write down the condition for passing before the run?

The decisions are recorded with their measurements in [ADR-067, 071, 072, 100, and 111](https://github.com/skyoo2003/locite/blob/a20776771bd8f26b21ba0c352fbeba9754a3cc1c/docs/decisions.md).
