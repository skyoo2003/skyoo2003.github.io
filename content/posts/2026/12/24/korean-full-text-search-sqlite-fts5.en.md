---
title: "Korean Full-Text Search in SQLite FTS5: Why 계약서 Doesn't Match 계약서를"
description: "How morpheme indexing, title weights, NFC normalization, and character bigrams each fixed a different Korean search failure in SQLite FTS5, with measurements for each step."
date: 2026-12-24T09:00:00+09:00
tags: [sqlite, search, korean, rust, locite]
---

Put the sentence "계약서를 해지한다" ("terminate the contract") into FTS5, SQLite's full-text search extension, and search for "계약서" ("contract"). You get nothing. Korean attaches particles to nouns, and the default tokenizer stores "계약서를" as one word. This post covers four search failures of this kind and how I fixed each one.

The project behind it is [Locite](https://github.com/skyoo2003/locite), an open-source desktop app that indexes the documents on your Mac, searches them, and answers questions with a source on every sentence. Indexing, search, and answers all use local models, so document text never goes over the network. The app is built with Tauri, and the index lives in one encrypted SQLite file.

Locite searches in two ways. Vector search uses an embedding model to find passages with a similar meaning, and keyword search uses FTS5 to find words. This post is about keyword search.

The numbers come from Locite's [decision records](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/docs/decisions.md), and source links point to [`ad45ac6`](https://github.com/skyoo2003/locite/tree/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5).

## How the default tokenizer cuts Korean

FTS5's default tokenizer, `unicode61`, splits text at spaces and punctuation. You can see the result in the SQLite shell.

```sql
CREATE VIRTUAL TABLE plain USING fts5(body);
INSERT INTO plain VALUES ('계약서를 해지한다'), ('계약해지통보서를 보낸다');

SELECT count(*) FROM plain WHERE plain MATCH '계약서';   -- 0
SELECT count(*) FROM plain WHERE plain MATCH '계약서*';  -- 1
SELECT count(*) FROM plain WHERE plain MATCH '통보서';   -- 0
```

A prefix search with `*` finds "계약서를", the noun with its particle. It does not find "통보서" ("notice") inside "계약해지통보서" ("contract termination notice"), because the match is not at the start of the word.

Locite first used `unicode61` as it was. On an evaluation set of Korean statutes with 51 answerable questions, keyword search scored an nDCG@10 of 0.238. nDCG@10 rates from 0 to 1 how close to the top the right results are among the first 10. Vector search alone scored 0.495, and adding keyword search lowered it to 0.450.

## Indexing morphemes

The first fix was morphological analysis. [Lindera](https://github.com/lindera/lindera), a morphological analyzer for Rust, reads the text with the mecab-ko-dic dictionary. The index keeps only the parts that carry meaning, such as nouns, numerals, and verb stems. "계약서를 해지하고" ("terminating the contract, and") becomes this:

```text
계약서를 해지하고  →  계약서  계약  서  해지
```

A compound that the dictionary knows is indexed whole and in parts. Queries drop the parts. Otherwise a search for "계약서" would match every text that contains "서".

There are two ways to connect an analyzer to FTS5. You can register it as an FTS5 tokenizer, or you can analyze the text first and store the terms, joined by spaces, in a separate table. Locite does the second. A custom tokenizer needs `unsafe` calls into the C interface and must be registered on every connection. A connection without it cannot read the table at all. The separate table is an ordinary FTS5 table.

```sql
CREATE VIRTUAL TABLE chunks_terms USING fts5(
    title,
    terms,
    content='',
    contentless_delete=1,
    tokenize='unicode61 remove_diacritics 2'
);
```

`content=''` tells FTS5 not to store the original text, which another table already holds. `contentless_delete=1` lets you remove rows from such a table with `DELETE`.

Queries needed one more step. A query is short, so the analyzer has little context. Analyzed as a whole, "계약서를 해지" splits "해지" ("termination") into "하" and "지". So [`query_terms`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/storage/analyzer.rs) analyzes the whole query, then each word alone, and joins all the terms with OR.

## Giving the title more weight

Morphemes alone took keyword search from 0.238 to 0.562. Putting the file name and section path in a `title` column and weighting it with `bm25(chunks_terms, 5.0, 1.0)` raised it further.

| Title weight | Keyword search | Combined with vectors |
|---|---:|---:|
| Before (`unicode61`) | 0.238 | 0.450 |
| 0 (morphemes only) | 0.562 | 0.589 |
| 2 | 0.699 | 0.646 |
| 5 | 0.728 | 0.669 |
| 10 | 0.721 | 0.662 |

An article of a statute often does not say which act it belongs to. To find an article that begins with "The Minister" by the name of its act, the search needs the title. This evaluation set favors that fix, though. Its file names are the names of the statutes, and many questions repeat them. I would guess the gain is smaller in a folder full of names like `scan_0012.pdf`.

## Text that only looks the same

In the third failure, the search returned nothing at all. Tools on macOS sometimes store Hangul as separate letters, "ㄱ" and "ㅖ" instead of "계". Unicode calls the separated form NFD and the composed form NFC. They look identical on screen, but "계약서" is 3 characters in NFC and 7 in NFD.

```python
import unicodedata
len("계약서")                                 # 3
len(unicodedata.normalize("NFD", "계약서"))   # 7
```

Given NFD text, the analyzer saw only unknown words and produced no terms. A user could type exactly the word on the screen and find nothing. Quoted phrases and folder name filters had the same problem.

Normalizing inside the analyzer would have left separated letters in phrase search, the embeddings, and the answer model's input. Instead, text becomes NFC at the one place that every parser's output passes through. File names and queries are normalized where they are compared. Stored file paths keep their original spelling, because the file has to open under it.

Changing the number of characters also moves the positions used to highlight a PDF. [`compose`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/ingest/parser.rs#L135) therefore joins the letters and records where each old position went.

After the fix, converting the whole Korean corpus to NFD gave the same score on every question as NFC. In the running app, a quoted phrase in an NFD document went from no match to a match.

## Words inside words the dictionary doesn't know

Morphological analysis works well for words in the dictionary. A compound that is not in it gets cut in odd places that depend on its neighbors.

| Text | Meaning | Terms from the analyzer |
|---|---|---|
| 계약해지통보서 | contract termination notice | 계약, 지통, 보 |
| 저장소 | repository | 장소 |
| 임베딩 | embedding | 임, 베, 딩 |
| 재계약 | contract renewal | 계약 |

Search still works when the document and the query are cut the same way. It fails when you search for part of a longer word. A user dictionary could help, but someone has to maintain it, and it never contains the user's own names.

FTS5 also has a `trigram` tokenizer, which indexes three characters at a time. As the [SQLite documentation](https://www.sqlite.org/fts5.html) says, a full-text query shorter than three characters matches nothing. Many Korean words, such as "해지", have two.

So I added a second table of overlapping character pairs. The search term is split the same way and quoted as a phrase, which finds those pairs in a row anywhere inside a longer word.

```sql
CREATE VIRTUAL TABLE grams USING fts5(body);
INSERT INTO grams VALUES
  ('계약 약서 서를 해지 지한 한다'),
  ('계약 약해 해지 지통 통보 보서 서를 보낸 낸다');

SELECT rowid FROM grams WHERE grams MATCH '"통보 보서"';  -- 2
SELECT rowid FROM grams WHERE grams MATCH '"해지"';       -- 1, 2
```

The bm25 scores of the two tables are added with equal weight. Searching every word as bigrams was a mistake, though. A word that is already a term counts twice, so the other words of the query count for less. That version lowered the statute score after reranking from 0.843 to 0.823. Bigrams are now used **only for words that the dictionary splits**.

I measured the effect on a separate set of 60 questions about office documents, full of compounds, new words, and prefixes.

| Set | Without bigrams | With bigrams | Questions that got worse |
|---|---:|---:|---:|
| Office documents (60) | 0.957 | 0.994 | 0 |
| Statutes (51) | 0.728 | 0.752 | 0 |

Only 3 of the 60 office questions changed. The app's final order, after a model reranks the top 30, stayed the same on both sets. Bigrams help the first results you see before that rerank finishes, and Macs with no reranker installed.

## Added size and time

The fixes made both the app and the database bigger.

- **Dictionaries.** Embedding the Korean dictionary grew the release binary from 36.3 MB to 122.9 MB. With the Japanese and Chinese dictionaries it is 222.7 MB, or 59.8 MB compressed with gzip.
- **Bigrams.** On 50,000 synthetic Korean chunks of about 400 characters, the database grew by 24%, from 200 MB to 247 MB. Keyword search p95 went from 47 ms to 61 ms, measured while another process used the GPU.
- **Reindexing.** The morpheme index required reading every file again. Bigrams come from text already in the database, so a background thread fills them in 64 chunks at a time and resumes where it stopped if you quit the app.

Japanese and Chinese have no spaces, so they started out worse. On sets of 20 answerable questions each, keyword search scored 0.000. The IPADIC and Jieba dictionaries raised that to 0.713 and 0.897. The questions were written while reading the source texts, so real queries may score lower.

## Wrapping up

Each of the four fixes addresses a different failure.

| Failure | Example | Fix |
|---|---|---|
| Particles and endings attached to a word | 계약서 / 계약서를 | Morpheme index |
| A passage that never names its document | Finding an article by the name of its act | Title column with a weight |
| Hangul stored as separate letters | A file saved in NFD | Convert to NFC after parsing |
| Part of a compound the dictionary lacks | 통보서 / 계약해지통보서 | Bigrams for split words only |

Don't chain these numbers into "0.238 to 0.994". The 0.994 belongs to a different set, and other changes landed in between. The current keyword baseline on the statute set is 0.749. These sets hold a few dozen questions each, so a small difference comes down to a handful of them.

If you need Korean search in SQLite, I recommend starting with the morpheme index and NFC. Bigrams changed few questions for what they cost. You can add them once you see real searches fail on parts of compounds.

[The next post](/en/posts/2026/12/24/sqlcipher-vector-search-page-cache/) looks at why vector search in the same database was 10 times slower with encryption.

The full source is at [github.com/skyoo2003/locite](https://github.com/skyoo2003/locite).
