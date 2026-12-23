# Issues — `boe_legal`

Known limitations and open problems, tracked per component (monorepo
convention).

| # | Component | Severity | Status | Opened |
|---|-----------|----------|--------|--------|
| 1 | `tools/boe_legal` | Low | Open — by design | 2026-12-23 |
| 2 | `tools/boe_legal` | Low | Open — by design | 2026-12-23 |
| 3 | `tools/boe_legal` | Low | Open — by design | 2026-12-23 |
| 4 | `tools/boe_legal` | Low | Open | 2026-12-23 |

---

## Issue 1 — No historical versions, no foral law, no procedural law

**Status:** closed by design decision (DESIGN §1, §3).

The tool answers about **law in force at the moment of use** and only for the
25-norm corpus. Queries about past versions, regional civil law, procedural
codes, jurisprudence or EU law are out of scope by decision; the corpus is a
code constant (`CORPUS`) and adding a norm means editing the module (the index
reconciles itself on the next run).

## Issue 2 — The BOE HTML search engine is not used

**Status:** open — accepted limitation (DESIGN §2.2).

`buscar/legislacion.php` works but is not an API (HTML, opaque pagination
token, disallowed by `robots.txt`), returns whole norms without per-article
snippets, and its filters do not match the in-force predicate. Using it would
cost extra calls and network time per query. Discovery is covered locally by
`search_norms()` over the 25-norm catalogue.

## Issue 3 — Freshness depends on `refresh_index()` (TTL default 0)

**Status:** open — by design (DESIGN §5).

The index is built from AEBOE consolidated texts and only checks for updates
when `refresh_index()` is called (or after `refresh_ttl_hours`, default 0 =
off). Every result carries `act. <fecha_actualizacion>` so the snapshot is
visible; there is no background process by design.

## Issue 4 — Pure-Python BM25 fallback is slower than FTS5

**Status:** open (environment-dependent).

If the instance's SQLite build lacks FTS5, search falls back to a pure-Python
BM25 scan over the `precepto` rows (~15-20k rows). Results are equivalent, but
latency is tens of milliseconds instead of < 1 ms.
