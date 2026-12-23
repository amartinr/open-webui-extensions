# Issues — `boe_legal`

| # | Severity | Status | Opened |
|---|----------|--------|--------|
| 1 | Low | Open (scope decision) | 2026-12-23 |
| 2 | Low | Open (accepted limitation) | 2026-12-23 |
| 3 | Low | Open (by design) | 2026-12-23 |
| 4 | Low | Open (environment-dependent) | 2026-12-23 |

## 1. No historical versions, foral law or procedural law

Scope is legislation in force for the 27-norm corpus (DESIGN §1, §3).
Historical versions, regional civil law, procedural codes, jurisprudence and EU
law are excluded by decision. Changing the corpus requires editing
`boe_corpus.json` and re-running `build_index.py`. Norms outside the local
index stay consultable on demand by BOE id; resolution by title/name through
the listing API is planned (DESIGN §3.1).

## 2. BOE HTML search engine not used

`buscar/legislacion.php` is HTML without a contract, disallowed by `robots.txt`,
returns norms without per-article snippets, and its filters do not match the
in-force predicate (DESIGN §2.2). Norm discovery is covered by
`boe_search_norms()` and, for unindexed norms, by the open-data listing API,
which accepts a JSON `query` filter with the four in-force conditions
(`vigencia_agotada`, `estatus_derogacion`, `estatus_anulacion`,
`estado_consolidacion@codigo`; DESIGN §2.1, §3.1). The listing returns norms,
not articles, so it is not used as full-text article search.

## 3. Freshness is on demand

The index is updated only by `boe_refresh_index()`, by the optional
`refresh_ttl_hours` valve, or by `build_index.py --refresh`. There is no
background scheduler. Results report the snapshot date (`act. YYYY-MM-DD`).

## 4. Pure-Python BM25 fallback is slower than FTS5

If the instance's SQLite build lacks FTS5, search scans the `precepto` rows in
Python. Results are equivalent; latency is tens of milliseconds instead of
< 1 ms.
