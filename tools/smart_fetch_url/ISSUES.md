# Issues — `smart_fetch_url`

Known bugs and open problems, tracked per component (monorepo convention).

| # | Component | Severity | Status | Opened |
|---|-----------|----------|--------|--------|
| 1 | `tools/smart_fetch_url` | Medium | Closed (v0.11.1) | 2026-09-02 |
| 2 | `tools/smart_fetch_url` | Medium | Closed (v0.11.2) | 2026-09-03 |
| 3 | `tools/smart_fetch_url` | Medium | Closed (v0.11.6) | 2026-09-10 |
| 4 | `tools/smart_fetch_url` | High | Closed (v0.11.7) | 2026-12-10 |
| 5 | `tools/smart_fetch_url` | High | Closed (v0.12.1) | 2026-12-12 |
| 6 | `tools/smart_fetch_url` | Medium | Closed (v0.12.2) | 2026-12-12 |

---

## Issue 1 — Short pages come back empty in `markdown` / `html` / `txt` formats

**Component:** `tools/smart_fetch_url` (master `v0.10.0`; also present in
`v0.11.0` on `feat/smart_fetch_url_cache`)
**Severity:** Medium — silent content loss for short pages
**Status:** Closed — fixed in v0.11.1

### Symptom

Fetching a page whose extracted content is short (fewer than
`MIN_EXTRACTED_WORDS_BEFORE_ALTERNATE_FALLBACK = 30` words,
`smart_fetch_url.py:65`) with `format="markdown"` (or `html` / `txt`)
returns **only the metadata header, with no content at all**.

`skimmd`, `raw` and `json` are unaffected (different code paths).

### Root cause

`_execute_fetch` (`smart_fetch_url.py:792`) unconditionally **replaces** the
good extraction with the alternate-fallback result whenever the word count
is below the threshold:

```python
if (
    format != "json"
    and extracted.get("word_count", 0)
    < MIN_EXTRACTED_WORDS_BEFORE_ALTERNATE_FALLBACK
):
    extracted, alternates_used = await self._try_alternate_fallback(...)
```

But `_try_alternate_fallback` (`smart_fetch_url.py:1390`) returns an
**empty** result `{"content": "", "word_count": 0}` when the page has no
`<link rel="alternate">` candidates (or none of them succeeds). The good
extracted content is discarded and nothing replaces it.

### Reproduction

1. Fetch any page that extracts to < 30 words with `format="markdown"`.
2. Output contains the `> Status / > URL` header but no body.

Discovered while testing the on-disk fetch cache
(`feat/smart_fetch_url_cache`) with a synthetic short page — the behaviour
is pre-existing on `master` and unrelated to the cache.

### Resolution (v0.11.1)

`_execute_fetch` now only replaces `extracted` when the fallback actually
improved on it (`word_count` of the alternate result greater than the
original's). The fallback keeps returning an empty dict for "nothing
better found"; the caller no longer lets that empty dict discard the good
extraction (content and metadata). Behaviour for pages above the threshold,
for `skimmd`/`raw`/documents, and for successful alternates is unchanged.
Regression test: `test/test_cache.py::
test_regression_short_page_markdown_keeps_content`.

### Suggested fix (historical)

Only take the fallback result when it actually improved on the original
extraction — e.g. when the returned `word_count` is greater than the
original (or greater than the threshold). Otherwise keep `extracted`. The
fallback should signal "no better content found" instead of returning an
empty dict that overwrites the original.

---

## Issue 2 — Citation sources carry ids but no content (Open WebUI)

**Component:** `tools/smart_fetch_url` (all versions up to and including
v0.11.1)
**Severity:** Medium — citations rendered as chips/markers with no readable
text; models following the default RAG template ("only cite when the
`<source>` tag includes an id attribute **and readable content**") refuse
to cite or report the context as empty
**Status:** Closed — fixed in v0.11.2

### Symptom

After a fetch, Open WebUI shows citation sources (chips) with an id but no
content. With a model that only cites sources carrying readable content,
the agent reports something like: *"the context contains `<source>` tags
with id, but no readable content inside (they are empty)"* and stops
citing the fetched pages.

### Root cause

`_emit_sources` (`smart_fetch_url.py`) emitted every source event with an
empty document:

```python
"document": [""],
```

while Open WebUI core's native `fetch_url` tool puts the fetched content in
`document` — truncated to 500 characters — via
`get_citation_source_from_tool_result` (`backend/open_webui/utils/
middleware.py`). Sources with empty documents are also emitted for URLs
whose fetch produced nothing (errors, dropped batch results), multiplying
empty chips.

Verified against open-webui `main` (v0.11.3) and the v0.11.1 tag: identical
allow-list handling of tool results and `document: [content[:500] + '...']`
for native `fetch_url`. The pipe in this monorepo (`agent_loop_guard`) does
not generate, strip, or alter citation sources — it forwards tool messages
verbatim — so it was ruled out as a contributor.

### Resolution (v0.11.2)

- `_emit_sources` now receives the fetched content per URL and puts a real
  snippet in `document` (`_source_document`, 500-char truncation mirroring
the core's native `fetch_url`).
- URLs whose content is empty or whitespace (errors, empty extractions,
  batch results dropped by truncation) emit **no** source event — a chip
  without content is the failure mode above.
- Batch fetches emit one citation per *kept* result, carrying that result's
  own content (`_batch_result_content` strips the `> key: value` metadata
  block; JSON results are kept whole).
- Regression tests: `test/test_sources.py`.

### Suggested fix (historical)

Fill `document` with the fetched content (first ~500 chars, `...` suffix)
and skip emitting sources when there is nothing readable to cite.

---

## Issue 3 — Truncation is invisible: `Size` reports the post-`max_chars` length

**Component:** `tools/smart_fetch_url` (all versions up to `v0.11.5`)
**Severity:** Medium — wasted agent turns; the retry loop the fetch cache was
built for is partly self-inflicted
**Status:** Closed — fixed in v0.11.6

### Symptom

The agent fetches a page, sees a small `Size`, and re-requests the same URL
with a larger `max_chars`. Often the second call returns exactly the same
content, because the page was genuinely short (paywall stub, JS-only shell)
and the cap was never the limit. The reverse also happens: a result truncated
at the cap looks identical to a short page, so the agent does not know that
asking for more would help.

### Root cause

`_format_output` computes the header from `content` **after** `_execute_fetch`
truncated it (`Content = extracted["content"][:max_chars]`, then
`fields["Size"] = str(len(content))`). The pre-truncation length is never
carried into the output, and nothing in the metadata block says
"truncated".

### Suggested fix

Report both lengths when they differ, e.g.

```
> Size: 16384 of 212053 (truncated — raise max_chars to see more)
```

Implementation: pass the pre-truncation length through `_format_output`
(a `total_chars: Optional[int] = None` parameter, or a field in the
extraction dict) and add the marker only when `total_chars > len(content)`.
Same treatment for the batch path (`max_batch_chars` drops whole results
today, which the agent also cannot see).

### Resolution (v0.11.6)

- `total_chars` is threaded from the three truncation sites in
  `_execute_fetch` (documents / `skimmd` / text) through the new
  `_prepare_content()` helper into `_format_output(total_chars=...)`.
- `_prepare_content()` **strips `data:` URIs before measuring and before
  cutting**, so the total and the returned length are both measured on text
  the model can actually use — otherwise a page with inline base64 would
  report a "total" the model can never receive.
- `Size` is now always computed after the strip (it previously counted
  base64 bytes on pages with inline images).
- The marker is `Size: <returned> of <total> (truncated — re-call with
  max_chars=<total> for the full text)`; absent when nothing was cut, so
  its absence is a positive signal too.
- Batch: the `max_batch_chars` warning now **names the omitted URLs** instead
  of only counting them, and each kept result carries its own per-result
  marker.
- `raw` is never truncated; no marker there. (Superseded by Issue 4 —
  `raw` now obeys the same hard output cap.)
- Tests: `test/test_truncation.py` (12).

---

## Issue 4 — A large page can flood the model context window

**Component:** `tools/smart_fetch_url` (all versions up to and including
`v0.11.6`)
**Severity:** High — unexpected token usage/cost; can exceed the model's
context limit and make the conversation unusable
**Status:** Closed — fixed in v0.11.7

### Symptom

Occasionally a single fetch returns hundreds of thousands of characters
instead of the expected ~16 KB. This is most visible on the trafilatura
path (`format="markdown"`, `html` or `txt`), which can extract a very large
article/comment tree from a single page, but it is not limited to it.

### Root cause

Three unbounded paths existed around the otherwise correct truncation:

1. **`max_chars` had no upper bound.** It is a method argument, so the
   model can pass any value. It is also present in `UserValves`/`Valves`,
   so a large configured value had the same effect. The extraction was
   truncated to *whatever the caller asked for*, not to a hard ceiling.
2. **The truncation marker recommended the full size.** When the total was
   `212053`, the header said `re-call with max_chars=212053`; an agent
   following that hint pulled the entire page into context on the retry.
3. **`raw` bypassed `max_chars` completely.** It returned the full server
   response with no cap at all — a debug format that was also a direct
   context bomb.

Page-derived metadata (`<title>`, `<meta>`, trafilatura `Document` fields)
was copied verbatim into the header and could be arbitrarily long too.

### Resolution (v0.11.7)

- New hard ceiling `MAX_OUTPUT_CHARS = 65_535`, enforced in
  `_clamp_max_chars()` and again in `_prepare_content()` / `_format_output()`.
  The method argument, UserValve and Valve can **lower** it but never raise
  it. `max_batch_chars` is clamped the same way.
- The admin `max_chars` / `max_batch_chars` valves and the user `max_chars`
  valve are declared with Pydantic `ge`/`le` and exposed as plain text boxes
  in Open WebUI. The first attempt (v0.11.7) used
  `json_schema_extra={"input": {"type": "range", "step": 1024}}`, which made
  the default (16,384) and the ceiling (65,535) off-grid values: the number
  input went `stepMismatch` and the valves form refused to submit, so v0.11.8
  dropped the `input` spec (Valves.svelte then renders its text-box branch).
  A `mode="before"` validator
  clamps stored/API values above the ceiling (keeping a pre-existing 1 MB
  configuration loadable instead of rejecting it) and turns a blank user-valve
  box into `None` ("inherit"); the runtime clamp stays as the final net.
- `raw` now honours the same cap and truncation marker as every other
  format (it remains unprocessed — only its size is bounded).
- The marker never advertises an impossible retry: if the page exceeds the
  hard ceiling it says `hard limit 65,535 chars` (or offers at most
  `max_chars=65535`) instead of `max_chars=<total>`.
- Title/author/site/language/published are clipped to
  `MAX_METADATA_FIELD_CHARS = 500` characters *including* the trailing `…`
  (v0.11.7 emitted 501).
- Tests: `test/test_truncation.py::test_prepare_content_enforces_hard_ceiling`,
  `test_raw_path_is_bounded_by_max_chars`,
  `test_model_cannot_raise_the_hard_output_ceiling`,
  `test_format_output_is_a_final_safety_net`,
  `test_marker_never_recommends_more_than_the_hard_ceiling`,
  `test_metadata_fields_are_bounded`,
  `test_character_valves_render_as_text_boxes`,
  `test_text_box_values_are_coerced` and
  `test_valve_models_clamp_values_above_the_hard_ceiling`.

### Follow-up (v0.11.8)

Shipping v0.11.7 exposed that the range control itself was unusable (see the
valve bullet above) and that the metadata clip overshot by one character;
both are fixed in v0.11.8. The valve is now a text box and
`_clip_metadata()` reserves the ellipsis inside `MAX_METADATA_FIELD_CHARS`.

### Follow-up (v0.11.9 / v0.11.10) — what `0` means

v0.11.7 silently mapped `0` to the field default, so a stored
`UserValves.max_chars = 0` became a concrete 16,384 that could **undercut a
higher admin value**: asking for "no limit" returned less than asking for
nothing. Two rounds settled it:

- v0.11.9 first made `0` mean "not specified" at every layer (argument ->
  next layer, user valve -> `None`/inherit, admin valve -> its default).
- v0.11.10 reverses that half: **`0` and negative mean "do not cut" and
  resolve to the ceiling** (`MAX_OUTPUT_CHARS`), while `None`/blank/junk mean
  "not specified" and fall through to the next layer. That keeps
  `max_chars = 0` meaning what it used to, bounded by the hard limit that did
  not exist back then; a blank box stays "inherit" on the user valve rather
  than becoming the ceiling by omission.

  Note the consequence: `0` on the model argument lifts the cap above the
  configured valve, which is exactly what `max_chars=65535` already did — no
  new reach, just a shorter spelling of it.

The model-facing docstring and the README state both halves of the rule.
Tests: `test_zero_means_the_ceiling`, `test_zero_argument_asks_for_the_ceiling`.

### Follow-up (v0.11.11) — the cap was on the content, not the output

`_format_output()` cut the *content* and then rendered, so the header (+56..71)
and JSON escaping (`\t` -> 2, `"` -> 2, `\x01` -> 6) could push the returned
string well past `MAX_OUTPUT_CHARS`: measured 80,109 characters for a
40,000-character body (which did not even get a marker, `Size: 40000`), 98,410
for newline-heavy text and 393,319 for control characters.

`_fit()` now enforces the ceiling on the **rendered string**: render, and while
it is over, trim the body and render again (proportional cut, then the exact
excess, ≤3 corrections; each pass is ~0,4 ms and works on smaller content, so
it does not raise the memory peak set by the first render). Three costs are
accepted and documented:

- in `json`, the delivered content can be smaller than `max_chars` — escaping
  is what the context actually pays for;
- the marker gained a third wording that named no `max_chars`, because no
  retry could return more (v0.11.12 dropped the wording entirely: see below);
- `URL` is bounded at `MAX_URL_CHARS = 16384` (it was emitted verbatim, so a
  header could reach 70 kB and `_fit` had nothing left to cut — the invariant
  needs a bounded header). The bound only catches garbage: realistic URLs,
  presigned ones included, are emitted intact. A first pass used 2048, which
  would have corrupted signed links — the signature lives in the query
  string, so a clipped URL cannot be re-fetched or cited.

Tests: `test_text_output_never_exceeds_the_cap`,
`test_json_output_never_exceeds_the_cap`,
`test_json_escaping_is_caught_below_the_ceiling`,
`test_raw_output_never_exceeds_the_cap`,
`test_long_url_is_clipped`,
`test_realistic_signed_url_is_not_clipped`,
`test_header_alone_cannot_break_the_ceiling`, `test_fit_is_bounded_and_exact`.

### Follow-up (v0.11.12) — the marker is informational only

Every version of the hint carried an opinion about how much context to spend:
v0.11.6 printed `re-call with max_chars=<total>` (an invitation to pull the
whole page), v0.11.7 clamped it to `hard limit 65,535 chars`, v0.11.11 printed
`a larger max_chars cannot return more`. All three are the tool telling the
agent what it is allowed to ask for, and each was wrong in at least one
direction.

`Size` now reports two facts and nothing else:

    > Size: 16384 of 212053 (truncated)

The counts say the response was cut and how much was there; deciding whether
that is worth another call is the caller's business. Tests:
`test_marker_never_names_a_max_chars_or_the_ceiling`.

Side benefit: the `output_limited` flag threaded through
`_fit(render, body, ...)` is gone, since it existed only to pick a wording.

---

## Issue 5 — Relative links carry the page path inside them

**Component:** `tools/smart_fetch_url` (`skimmd`, all versions ≤ `v0.12.0`)
**Severity:** High — every link, image and media URL in `skimmd` output is
broken on any page that is not served from the site root
**Status:** Closed — fixed in v0.12.1

### Symptom

On `http://redlib.private/r/singularity/hot/`, a link whose source href is
`/r/singularity/u/Mindrust` came back as:

    http://redlib.private/r/singularity/hot/r/singularity/u/Mindrust

A page URL with a query string did worse — the query ended up *inside* the
path, so the result was not a valid URL at all:

    http://redlib.private/r/wallstreetbets/search?q=AI&restrict_sr=on.../r/wallstreetbets/comments/1yedp7e/

### Root cause

`_SkimmdParser._resolve()` concatenated the request URL with the attribute
instead of resolving it:

```python
if self._base_url and url and url.startswith("/"):
    return self._base_url + url
```

`base_url` was the full `final_url` (path and query included), so every
root-relative href re-appended the page path. `img[src]`, `video[src]` and
`video[poster]` took the same path.

### Fix

Resolution now goes through `urljoin(self._base_url, url)` against the page
URL (not `base_url + url`), and `_base_url` keeps its trailing slash so
path-relative hrefs resolve against the page directory like a browser.
Fragments (`#...`) and absolute URLs (`scheme:...`) are left untouched.
The same fix is applied to the standalone `test/skimmd.py` copy.

### Reproduction

`test/test_skimmd_links.py` covers the two reported URLs plus root-relative,
path-relative, protocol-relative, query-only, absolute and fragment hrefs,
`img[src]`, and the `strip_external` interaction (a resolved same-host link
must stay internal).

---

## Issue 6 — HTML entities survive in the body and the header

**Component:** `tools/smart_fetch_url` (`skimmd` body and metadata helpers,
all versions ≤ `v0.12.1`)
**Severity:** Medium — cosmetic, but visible in every result (`&#x2022;`
instead of `•`, `&#39;` instead of `'`, `&amp;` instead of `&`)
**Status:** Closed — fixed in v0.12.2

### Symptom

Redlib output carried raw references in both places:

    Title: It&#39;s &amp; more &#x2022;
    ... Bullet &#x2022; and &#39;quoted&#39; and &amp; ...

### Root cause

Two independent gaps, both in `smart_fetch_url.py`:

- `_SkimmdParser.handle_charref()` did `chr(int(name))`. Numeric hex refs
  arrive as `x2022`, so `int()` raised and the `except` branch re-emitted
  the reference verbatim. Named refs outside the hand-written
  `_SKIMMD_ENTITIES` map (`&copy;`) also fell through unchanged, and there
  was no fallback to the standard table.
- `_extract_title()`, `_extract_meta()`, `_extract_language()` and
  `_strip_html()` returned regex captures without unescaping, so the
  metadata header (and the `txt` fallback body) kept their references even
  when the body parser decoded them.

### Fix

Both entity handlers now call `html.unescape()` on the reconstructed
reference, which covers decimal, hex and the full named table (unknown names
are left as-is, as before). The metadata helpers and `_strip_html()` also
unescape. `_SKIMMD_ENTITIES` / `_HTML_ENTITIES` are deleted — maintaining a
partial table next to the stdlib one is what left `&copy;` behind.

Tests: `test/test_skimmd_entities.py` covers hex, decimal, named, unknown
entities, attribute values, and the title/meta/`_strip_html` helpers.
