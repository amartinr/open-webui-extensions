# Smart Fetch URL

An Open WebUI tool for fetching URLs with browser-grade TLS fingerprinting and clean content extraction.

A Python port of [pi-smart-fetch](https://pi.dev/packages/pi-smart-fetch) by [Thinkscape](https://github.com/Thinkscape/agent-smart-fetch), adapted for Open WebUI.

## Features

- **TLS fingerprinting** - impersonates real browsers (Chrome, Firefox, Safari, Edge) via `curl_cffi`
- **Content-type detection** - classifies content as article, feed (RSS/Atom), or listing (forums, link aggregators) and uses the right extractor for each
- **Smart Content-Type routing** - handles binary files, extractable documents (PDF, DOCX), and text/HTML with different code paths
- **Rich metadata** - title, author, site, language, published date
- **Alternate content fallback** - follows `<link rel="alternate">` when extraction yields thin content
- **Single + batch** — one interface: pass a list with one URL or many; batch uses bounded concurrency
- **Multiple output formats** - markdown, html, text, json, raw, skimmd
- **Fetch cache** - repeated fetches of the same URL are served from an ephemeral on-disk cache (see README "Fetch Cache" and CACHE.md)
- **Negative cache + batch dedupe** - failed responses are remembered for a short window and identical URLs in a batch are fetched once, so the agent's retry loop cannot turn into a request storm
- **Truncation marker + hard ceiling** - when the content is cut, the header reports how many characters were delivered and how many there were in total, so the agent knows the response was truncated; no call can return more than 65,535 characters
- **Offset pagination** - an opt-in `offset` continues a truncated text result; the response never carries a `Next` cursor
- **UserValves** - per-user overrides for all config settings (max_chars, timeout, browser, concurrency) from the chat session, plus the `cache_enabled` fetch-cache toggle

## Requirements

Installed automatically by Open WebUI on first load:

- `curl_cffi` - TLS/HTTP2 fingerprinting
- `trafilatura` - content extraction
- `selectolax` - HTML parsing fallback
- `pypdf` - PDF text extraction

## Usage

Import into Open WebUI at **Workspace → Tools → +** and attach to a model.

### `smart_fetch_url`

```
smart_fetch_url(urls, format="skimmd", max_chars=None, include_replies=False, offset=0)
```

- ``urls`` — http(s) URL(s) to fetch. One URL = full pipeline; several =
  concurrent batch.
- ``format`` — ``skimmd`` (default), ``markdown``, ``html``, ``txt``,
  ``json`` or ``raw``.
- ``max_chars`` — per-result output cap; falls back to the ``max_chars``
  valve when omitted. It can lower the hard output ceiling (65,535
  characters) but never raise it. ``0`` (or a negative value) means "do not
  cut": it resolves to the ceiling, so the call returns at most 65,535
  characters — there is no way past that limit, and leaving the argument out
  is what asks for the configured cap.
- ``include_replies`` — include comments/replies when the extractor
  supports them.
- ``offset`` — character offset into the extracted content (default 0).
  Only supported for a single URL and for ``skimmd``, ``markdown``, ``txt``
  and ``json``; ``html`` and ``raw`` reject it because an arbitrary
  character cut can split tags/entities. To continue a truncated result,
  pass the delivered count from ``Size`` as the offset; once the offset is
  non-zero, the result reports ``Offset`` (and ``EOF`` at the end).
- ``__event_emitter__`` / ``__user__`` / ``__id__`` — injected by the
  Open WebUI harness for progress events, per-user valve overrides and the
  tool id (used to resolve the per-tool cache directory).

Transport settings (``browser``, ``timeout_ms``, ``proxy``,
``concurrency``, …) are **not method arguments** — they are configured
through valves. Configuration is resolved with the following precedence:
**method argument > UserValve (chat) > admin Valve > global default**;
settings that have no method argument resolve as
**UserValve > admin Valve > default**.

Pass a single-element list for a single fetch, or multiple URLs for
concurrent batch fetching — batches are truncated at 10 URLs (with a
warning note), fetched with at most ``batch_concurrency`` in flight.

**Duplicate URLs in a batch are fetched once.** Every later occurrence
returns a `Status: Duplicate of [1/N]` stub pointing at the slot that
fetched it (the `[i/N]` labels stay aligned with the input order) and emits
no citation. A cache write is fire-and-forget, so without this a duplicate
would always miss the cache and hit the network.

## Fetch Cache

Repeated fetches of the **same URL within a short window** are served from
an ephemeral on-disk cache instead of hitting the network again — the
agent's immediate retries (another format, a larger ``max_chars``) stop
hammering the upstream site.

- **What is cached:** the fetched text body (`raw_html`), at the raw level —
  every format, metadata and re-truncation are regenerated from it per
  request. Binary responses (PDF/DOCX/images/…) are never cached. Errors
  (non-2xx) are cached **only** as short-lived negative entries (see below).
- **Location:** auto-calculated from Open WebUI's own paths —
  `<DATA_DIR>/cache/tools/<tool_id>/fetch_cache` (nothing hardcoded, no env
  override).
- **Freshness:** cached content is trusted for `cache_freshness_seconds`
  (default 300; `0` or less = disabled) before refetching.
- **Retention:** entries unused for `cache_retention_seconds` (default
  3600) are deleted by a periodic sweep, which also caps the directory at
  `cache_max_entries` (default 100) via LRU.
- **Per-user on/off:** the `cache_enabled` user valve turns the cache off
  for your own requests; the admin `cache_enabled` master switch turns it
  off for everyone.
- **Negative cache (failures):** a `4xx/5xx` response is written as a
  *negative* entry and served from disk for `negative_cache_seconds`
  (default 60 s; `0` disables it). This absorbs the agent's reflex retry —
  "it came back empty/short, ask again" — so a 403/429 challenge is not
  confirmed (and extended) by a burst of retries. The retry gets the same
  status and body as the original response; a later success overwrites the
  entry. Not cached: 3xx, timeouts, and error responses whose body is a
  PDF/DOCX (a hit cannot reproduce the binary parse).
- **Logging:** silent below warning by default; the admin `debug_logging`
  valve logs one line per cache decision (hit / hit-negative /
  stale-refetch / miss / write-skip / write-negative, URL-safe).

Full design and implementation plan: [CACHE.md](./CACHE.md). Known issues:
[ISSUES.md](./ISSUES.md).

## Output Formats

| Format | Description | Use case |
|---|---|---|
| `skimmd` | Skimmed Markdown (default) — whitelist-based HTML-to-MD converter | Feeds, listings, media-rich pages |
| `markdown` | Clean text via trafilatura | Articles, blog posts |
| `html` | Lightly cleaned HTML | When structure matters |
| `txt` | Plain text, no formatting | Minimal token usage |
| `json` | Structured output with metadata (escaping counts toward the 65,535 cap) | Programmatic consumption |
| `raw` | Full unprocessed server response (still bounded by `max_chars`) | Debugging, passthrough |

### Truncation marker (`Size`)

Every text result opens with a metadata block. `Size` is the number of
characters the model actually receives (measured **after** `data:` URIs are
stripped). When `max_chars` cut the content, the total is reported too:

```
> Status: HTTP 200 OK
> URL: https://example.com/article
> Size: 16384 of 212053 (truncated)
```

No marker means nothing was cut: the page really is that short.

The marker is **informational**. It states that the response was truncated and
how much of it there was; it does not suggest a `max_chars` to retry with and
it does not name the ceiling. Which numbers are worth spending is the caller's
decision, and every hint of that kind we shipped turned out to be either an
invitation to flood the context (v0.11.6: `re-call with max_chars=<total>`) or
an impossible retry (v0.11.7: `hard limit 65,535 chars`).

There is an absolute ceiling of **65,535 characters** per result
(`MAX_OUTPUT_CHARS`). The method argument, UserValve and Valve can lower it
but never raise it — this is what stops a huge page (or the model following
the retry hint) from flooding the context window. `raw` obeys the same cap,
so it is unprocessed but not unbounded. Page-derived metadata fields
(title/author/site/…) are clipped to 500 characters; the `URL` keeps its own,
much larger bound (16,384) so presigned links survive intact — a clipped URL
is not shorter, it is *wrong*.
In batch output the marker is per result, and results dropped by
`max_batch_chars` are named in the warning that precedes them.

**The cap is on the returned string, not on the content.** The header and —
for `json` — escaping (`\t` → 2 characters, a control character → 6) grow
the result, so a content-only cut could still return 80 kB (or 390 kB) for a
65,535-character payload. The renderer therefore measures what it produced
and trims the body until the *output* fits:

```
> Size: 62603 of 374986 (truncated)
```

In `json` the delivered content can therefore be smaller than `max_chars`:
escaping is what the context pays for.

### Offset pagination (`offset`)

Pagination is **opt-in**. A normal truncated result does not carry a cursor;
it only reports the counts, as before:

```
> Status: HTTP 200 OK
> URL: https://example.com/article
> Size: 16317 of 212053 (truncated)
```

To continue, pass the delivered count from `Size` (the first number) as
`offset`. Once the offset is non-zero, the result reports `Offset` and, at
the end, `EOF: true` — but deliberately **no `Next`**:

```
> Offset: 16317
> Size: 16317 of 212053 (truncated)
```

To read the following window, add the delivered count to the current offset
(`16317 + 16317 = 32634`) and pass that as `offset`. This keeps every
response from inviting a follow-up call: there is no cursor to click or
follow, only the counts needed to compute one deliberately.

The final window:

```
> Offset: 206600
> Size: 5453 of 212053 (truncated)
> EOF: true
```

The delivered count is measured **after** `_fit`, not from `max_chars`: the
renderer trims the body to pay for the header and (in `json`) escaping, so
using `max_chars` to advance would skip those characters. An offset at
or past the end returns an empty body with `EOF: true`, not an error.
Pagination reuses the raw fetch cache but re-extracts the document on every
page; it is useful for medium pages (roughly 80–250 KB), not for reading a
16 MB page one window at a time. Offsets belong to one extracted document:
changing `format` or `include_replies`, or a cache refresh that changes the
page, starts a new offset space — restart from 0.

In Open WebUI the admin `max_chars` / `max_batch_chars` valves and the user
`max_chars` valve render as plain **text boxes**, not sliders: a range
control with a round `step` cannot land on both the default (16,384) and the
ceiling (65,535), so the browser marked the field invalid and blocked the
valves form. The bounds live in the model (Pydantic `ge`/`le`), a
`mode="before"` validator clamps out-of-range stored/API values to the same
bound (so a pre-existing 1 MB configuration cannot make the tool unloadable),
and the runtime clamp remains as the final safety net. A blank box means
"inherit the admin value" for the user valve. `0` (or negative) is a
separate thing: it means "do not cut" and resolves to the ceiling
(65,535) — the pre-v0.11.7 `0` behaviour, preserved as far as the hard limit
allows. There is no "unlimited" mode.

### `skimmd` — Skimmed Markdown

Preserves **all links, images, and videos** while stripping navigation, scripts,
and structural noise. Ideal for Reddit frontpages, forum threads, search results,
galleries, or any page where trafilatura's article extraction is too aggressive.

- **Zero external dependencies** — uses only stdlib (`html.parser`, `re`, `urllib`)
- **Whitelist-based** — only known-safe tags survive; everything else is stripped
- **`strip_external=True`** — blocks containing only external links are discarded;
  mixed blocks keep internal content and drop external anchor text
- **Inline in `smart_fetch_url.py`** — no separate import needed when pasted into
  Open WebUI

## Citations / Sources

Each fetch emits Open WebUI **citation source events** (the chips below the
reply). They follow the same convention as the core's native `fetch_url` tool
(`get_citation_source_from_tool_result` in the open-webui middleware): the
`document` array holds a snippet of the fetched content (first 500 characters,
`...` suffix when truncated).

- A source is emitted **only when there is readable content to cite** — errors,
  empty extractions, and batch results dropped by the character cap emit no
  source, so citations never appear as "ids without content".
- Single fetches emit one source per visited URL (original, final URL after
  redirects, and any alternate-fallback URLs), sharing the fetched content.
- Batch fetches emit one source per **kept** result, each carrying its own
  content (metadata block stripped).

### UserValves (per-user, configurable from chat)

| Field | Type | Description |
|---|---|---|
| `max_chars` | `int` | Maximum characters to return (hard-capped at 65,535) |
| `timeout_ms` | `int` | Request timeout in milliseconds |
| `default_browser` | `str` | Browser fingerprint profile |
| `batch_concurrency` | `int` | Concurrency for batch fetches |
| `blocked_domains` | `str` | Extra domains to block (added to the admin list) |
| `verbose` | `bool` | Emit detailed status events |
| `cache_enabled` | `bool` | Use the fetch cache for my requests (default `true`; the admin master switch still applies) |

## Resource Lifecycle

How this tool manages its long-lived resources, and what you can rely on
when running it inside Open WebUI.

### One instance per tool content version

The Open WebUI harness caches one module instance per tool in
`request.app.state.TOOLS` and **re-creates it whenever the tool content
changes** (an admin edit). Each superseded instance is dropped from the
cache; see below for how its resources are released.

### Cleanup: `weakref.finalize`, not `atexit`

`Tools()` registers a `weakref.finalize` that shuts down the thread pool
as a last resort. It holds only a weakref to the instance, so instances
are **collectable by GC** (unlike the previous `atexit.register` pinning,
which kept every instantiated `Tools` alive for the process lifetime and
defeated `__del__`). Idle thread-pool workers exit on their own once the
instance is collected — they hold only a weakref to the executor.

### curl sessions: keyed by `(browser, proxy)`, closed explicitly

- `curl_cffi.AsyncSession` has **no destructor** — an open session keeps
  its keep-alive connection pool, cookies and `curl_multi` handle alive
  until `close()` is called explicitly.
- Sessions are cached per `(browser, proxy)` pair
  (`_curl_sessions[f"{browser}::{proxy or 'direct'}"]`), so changing the
  `proxy` valve yields a fresh session with the correct proxy instead of
  silently reusing a stale one.
- The cache is bounded by `MAX_CACHED_SESSIONS = 8` (2 per browser x 4
  browsers) with LRU eviction; evicted sessions are closed so their
  connection pools do not linger.
- `_aclose()` (async) closes every cached session and the thread pool;
  it is idempotent and never raises. The Open WebUI harness has no async
  tool-teardown hook, so call it from your own lifecycle code when you
  manage the instance directly (tests, scripts, previews).

### Zombie threads on timeout (known limitation)

`concurrent.futures` cannot kill a running thread: when an extraction
times out or is cancelled, the worker **continues to completion** and
occupies a pool slot until it finishes. The pool is bounded
(`max(4, CPU_COUNT * 2)` workers) and the per-instance semaphore caps
concurrent extractions at 4, so this is a transient degradation, not a
leak — but on a small server it can cause contention. See the tuning
guidance below.

### Tuning for small (2-vCPU) deployments

At 2 vCPUs the pool has the minimum 4 workers and the GIL serializes
CPU-bound extraction, so timeouts become more likely and abandoned tasks
(zombie threads) pile up on the queue, each retaining its `raw_html`
until it drains. Recommended valve settings:

| Setting | Recommended | Why |
|---|---|---|
| `batch_concurrency` | 2-3 | fewer simultaneous fetches competing for the 4 workers |
| `timeout_ms` | 25000-30000 | counter-intuitive: fewer timeouts => fewer zombies |
| `requests_per_second` | 5 | smooths the input rate |

Raising the internal `THREAD_TIMEOUT_SEC` (default 5) to 10-15 s has the
same effect and is the single most effective knob on that hardware.

## License

MIT - see [LICENSE](./LICENSE).

This project is a derivative of [pi-smart-fetch](https://pi.dev/packages/pi-smart-fetch) by Thinkscape, also MIT licensed.
