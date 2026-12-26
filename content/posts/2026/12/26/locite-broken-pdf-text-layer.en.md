---
title: "The PDF Looks Fine but Search Can't Find It: Setting a Threshold for Broken Text Layers"
description: "Some PDF pages look normal but extract as control characters. How I looked at 2,170 public PDF pages and chose 20% unreadable characters as the point at which a page goes to OCR."
date: 2026-12-26T21:00:00+09:00
tags: [pdf, ocr, search, rust, locite]
---

You open a PDF and the text looks fine. Then you copy a sentence, paste it, and get boxes and garbled symbols. The characters that can be extracted from a PDF are called its text layer, and in files like this one the text layer is broken. You can index the file, but search will not find it. The garbled characters go into the index without an error, so users don't know why a document they have does not come up.

I added a feature to Locite, a local document search app, that finds such pages and sends them to OCR. The implementation is a few lines. Most of the work was choosing the threshold. The code is from [`a207767`](https://github.com/skyoo2003/locite/tree/a20776771bd8f26b21ba0c352fbeba9754a3cc1c), version 0.1.13.

## Why such PDFs exist

In a PDF, the information for drawing a glyph is separate from the information about which character it is. To draw the page, the number of a shape in the font is enough. To get text, you need a table that maps those numbers to Unicode, and in some files the table is missing or wrong. The page then looks normal, and only the extracted text is broken.

PDF calls this table `ToUnicode`. A normal file contains something like this.

```text
2 beginbfchar
<0003> <AC00>    % shape 3 is '가'
<0004> <B098>    % shape 4 is '나'
endbfchar
```

The page content holds only shape numbers, as in `<00030004>`. If there is no table, the library guesses from the font name or the encoding. If the right side of the table is wrong, the library trusts the wrong value. Drawing the page does not use this table, so whoever made the file is unlikely to notice.

Locite used to send only scanned pages to OCR. It treated a page as a scan if it had fewer than 30 characters, or if the characters covered less than 0.1% of the page. A broken page has enough characters and enough area, so it passes this check.

## PDFium's flag was no use

The error flag that PDFium provides could not pick out the broken pages. PDFium is a library that reads PDFs. Its `has_unicode_map_error` flag says, for each character, whether there was a problem mapping it to Unicode.

In real documents, the flag was also set on pages that were fine. On one English page that reads without a problem, it was set for 99.6% of the characters. On one Japanese page it was set for all of them. The flag tells you only that PDFium had to guess. It does not tell you whether the guess was wrong.

I also considered private use characters and ruled them out. Symbol fonts use that range, so they made up as much as 30% of the characters on good pages with a lot of math.

So I decided to look at the extracted text itself. Among the characters that are not spaces, the app counts the share that are control characters or U+FFFD (�). These hardly ever appear in normal text.

## Choosing the threshold from documents

I decided to send a page to OCR when 20% or more of its characters are unreadable. If the threshold is too low, readable pages go to OCR, and exact text is replaced by less exact results. If it is too high, broken pages are missed.

I read 3,938 pages of public PDFs and looked at the 2,170 that had 30 or more characters. They came from the PDFs that ship with macOS and from the test files of pdf.js. Many of the pdf.js files come from bug reports, so they are a good place to find odd PDFs.

I set one rule before looking. **If a readable page crosses the threshold, raise the threshold.** The rule puts avoiding needless OCR on good pages ahead of catching every broken one.

| Pages | Share of unreadable characters |
|---|---:|
| macOS PDFs, all 1,153 pages with text | 0% |
| pdf.js, mostly readable with some broken parts | up to 16% |
| pdf.js, 4 broken pages under the threshold | 10–18% |
| pdf.js, 26 pages over the threshold | 22–89% |

I first tried 10%, and a page at 16% that was still readable crossed it. Following the rule, I raised the threshold to 20%. None of the 26 pages over it was readable.

A counting script produced this table, and it counts slightly differently from the app. The script treated the control characters U+001C to U+001F as spaces and skipped them, while the app counts them as characters. Counted by the app's rule, 27 pages are over the threshold and 6 broken pages are under it. The highest share on a readable page is still 16%, so the threshold does not change.

The share alone does not find every broken page. The app still misses the broken pages under the threshold. Also keep in mind that 21 of the 26 pages over it came from a single document. Only 5 pages came from others, so this is hardly a result confirmed across many documents.

### Write down the damage of each mistake before you pick a number

If you look only at accuracy when you choose a threshold, you count two kinds of mistake as equal. Here they do different damage.

| Mistake | Result | Can you undo it? |
|---|---|---|
| Missing a broken page | Search cannot find it, as before | Yes. Change the threshold and read it again |
| Sending a readable page to OCR | Exact text becomes less exact, and OCR takes time | Users are unlikely to notice |

The second mistake does damage that was not there before. That is where the rule about raising the threshold came from. I set it before I saw any numbers. When one readable page crossed 10%, I might have said "one page is fine" if I had not had the rule.

The value 20% itself means little. The highest share under the threshold is a broken page at 18%, and the lowest over it is 22%. For this data, any value in between gives the same result. Lowering it to 17% would also catch the broken page at 18%, but that is almost touching the highest readable page, at 16%. If you work with other documents, don't take the 20. Build this table again from your own.

## A hyphen at the end of a line is a control character

The [check](https://github.com/skyoo2003/locite/blob/a20776771bd8f26b21ba0c352fbeba9754a3cc1c/src-tauri/src/ingest/pdf.rs#L179-L189) has one exception.

```rust
// U+0002 is PDFium's hyphen at the end of a line.
let unreadable = |c: &char| {
    (c.is_control() && !c.is_whitespace() && *c != '\u{2}') || *c == char::REPLACEMENT_CHARACTER
};
```

When a word is split at the end of a line, PDFium returns the hyphen as the control character U+0002. In documents that often split words this way, as English ones do, it appears many times even on normal pages. So the app does not count it.

## The rule for accepting OCR results had to change too

Sending broken pages to OCR was not enough. The app used to replace the original text only when the OCR result was longer. That is right for scanned pages. If the original text is little more than a page number, the OCR result is longer.

A broken text layer holds about as many garbled characters as there are visible ones, so the lengths are close. If OCR reads the page correctly but comes out slightly shorter, the result is thrown away. So for a broken layer, the app now uses the OCR result whatever its length.

Files that are already indexed have to be read again. Reading all of them again would repeat the OCR of scanned documents too. So at the next indexing, the app reads again only those PDFs whose stored text contains at least one such character.

One SQL statement that searches the stored text expresses this condition. It clears the hash of the matching documents, and the next indexing takes them for changed files and reads them again. Whenever you improve extraction, you also have to decide what to do with the results you have already stored. If the stored data alone tells you which results are wrong, there is much less to read again.

## Checking your own PDFs

If you are building RAG or document search, you can check right away whether your index has pages like these. Install the library with `pip install pypdfium2` and pass the script the paths of your PDFs.

```python
import sys
import unicodedata

import pypdfium2 as pdfium
import pypdfium2.raw as raw

SPACES = set(" \t\n\r\f\v\u00a0\u3000")

def unreadable_share(textpage):
    codes = (raw.FPDFText_GetUnicode(textpage, i) for i in range(raw.FPDFText_CountChars(textpage)))
    chars = [c for c in map(chr, codes) if c not in SPACES]
    bad = sum((unicodedata.category(c) == "Cc" and c != "\x02") or c == "\ufffd" for c in chars)
    return len(chars), bad / len(chars) if chars else 0.0

for path in sys.argv[1:]:
    pdf = pdfium.PdfDocument(path)
    for number, page in enumerate(pdf, 1):
        count, share = unreadable_share(page.get_textpage())
        if count < 30:
            print(f"{path} page {number}: {count} characters, may be a scan")
        elif share > 0:
            print(f"{path} page {number}: {share:.0%} unreadable")
```

I did not use `get_text_range()` from pypdfium2, because it drops some control characters. Counted that way, one broken page from pdf.js comes out at 6% instead of 22%. So the script reads the characters one at a time.

I made a PDF with 40 characters and put deliberate errors in its `ToUnicode` table only. The page looks the same, and the script reports 70%. For the same PDF with no table at all, it prints nothing. Other libraries may drop broken characters or show them differently. Check with the same extractor that you use for indexing.

If the script prints any pages, open the PDF and read them yourself. Write down where the shares of readable and broken pages separate. That is how I made the table above.

## What it cannot find

It cannot find a PDF whose characters map to the wrong but valid ones. If "가" is extracted as "나", there is not a single control character. To find such pages you have to judge whether the text makes sense, which is a different problem from the share of characters.

Nor do I know how many such PDFs users have in their folders. The files I tested include a collection of deliberately odd ones, so they say nothing about how common the problem is.

## Wrapping up

Three things helped in choosing the threshold. I checked what the library's flag means on real documents. I decided which mistake to avoid before I saw any numbers. I recorded what lies just below and just above the threshold. If a document turns up that calls for a different threshold, I can start again from that table.

The decision and measurements are in [ADR-114](https://github.com/skyoo2003/locite/blob/a20776771bd8f26b21ba0c352fbeba9754a3cc1c/docs/decisions.md#L5207), and the change is in [#318](https://github.com/skyoo2003/locite/pull/318).
