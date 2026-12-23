# Implementation Plan — boe_legal

Branch: `feat/boe_legal_tool`
Status: delivered (v1.7.0). Design: [DESIGN.md](./DESIGN.md). Usage:
[README.md](./README.md).

## 1. Conventions

| Item | Value |
|---|---|
| Commit format | Conventional Commits, scope `boe_legal` |
| Language | English for code, comments, tests and documentation |
| Module | `boe_legal.py` (self-contained; pasted into Open WebUI Tools) |
| Deployment inputs | `build_index.py`, `boe_corpus.json`, `boe_synonyms.json` |
| Versioning | `version:` in the module frontmatter, bumped per iteration |
| Dependencies | stdlib + `httpx`; `pydantic` bundled with Open WebUI |
| Open WebUI contract | Frontmatter docstring; reST `:param name:` one per parameter, single line; `__event_emitter__`/`__user__`/`__id__` not documented |
| Error handling | Plain-text `Error: …` results; no `chat:message:error` events |
| Background work | None (no threads, timers, tasks or schedulers) |
| Disk footprint | `boe_index.db` + `boe_synonyms.json` only |

## 2. Validation per iteration

1. `python3 -m pytest tools/boe_legal/test/ -q` (offline suite).
2. Syntax check: `python3 -c "import ast; ast.parse(open('tools/boe_legal/boe_legal.py').read())"`.
3. Import outside Open WebUI (standalone fallbacks).
4. Update `README.md` when the public surface changes.
5. Commit with scope `boe_legal`.

Live checks are opt-in (`BOE_LIVE=1`, 3 requests maximum).

## 3. Corpus

27 norms defined in `boe_corpus.json` (table in DESIGN §3): CE, LO3/2007, LO1/2004,
L15/2022, LOPDGDD, LO4/2000; CC, LAU, LPH, TRLPI, TRLGDCU; CP; CCom, LSC,
TRLC; LPAC, LRJSP, LCSP, LRBRL, LGT; TRLCI, RCI; ET, LGSS, LPRL, LETA; LSSI.

Excluded: foral law, procedural law, Código Penal Militar, criminal liability
of minors (DESIGN §1).

## 4. Iterations

### Iteration 0 — Documentation and scaffolding (done)

- [x] `DESIGN.md`, `PLAN.md`, `README.md`, `LICENSE`.
- [x] Branch `feat/boe_legal_tool`.

### Iteration 1 — Corpus, BOE client, XML parser, SQLite index (done, v0.1.0)

- [x] Frontmatter, `Tools` with `Valves`, `CORPUS` (moved to
      `boe_corpus.json` in iteration 6).
- [x] BOE client (`Accept: application/xml`, short-lived `AsyncClient`).
- [x] Metadata parser and in-force predicate.
- [x] Streaming block parser: latest version, vacatio legis, derogated
      articles, hierarchy.
- [x] SQLite schema (`norms`, `blocks`, `articles_fts`, `meta`), per-norm
      transactional replace, FTS5 detection and BM25 fallback.

### Iteration 2 — Query surface (done, v0.2.0)

- [x] `boe_search`, `boe_get_article`, `boe_get_toc`, `boe_search_norms`.
- [x] Output format, citations footer, `Size` markers, `max_chars` budget.
- [x] FTS5 and BM25 search; query relaxation (OR, stopwords, coverage).
- [x] Error model (plain-text errors, valid-abbreviation listing).
- [x] Status events behind the admin `verbose` valve.

### Iteration 3 — Lifecycle and memory (done, v0.3.0)

- [x] `boe_refresh_index()` with single-flight; metadata diff; norm removal.
- [x] Storage hygiene (only `boe_index.db` and `boe_synonyms.json`).
- [x] Memory tests: 1000 searches, 20 refresh cycles, 50 instances (GC).
- [x] Live suite (env-gated, 3 requests).

### Iteration 4 — Integration (done, v1.0.0)

- [x] Open WebUI contract tests: `exec()` without `__file__`, `CACHE_DIR`
      resolution, valve schemas, docstring parsing.
- [x] Root `README.md` entry; `ISSUES.md`.

### Iteration 5 — Query recall, token budget and deployment (done)

- [x] Query relaxation expansion: query-side stemmer, `boe_synonyms.json`
      lexicon next to the index, coverage re-ranking.
- [x] Token budget: default `limit=3`, per-article clip at 2000 characters,
      citation footer preserved under trimming.
- [x] `verbose` admin-only; `UserValves` exposes `max_chars` only.
- [x] Deployment model: runtime never builds the database (missing file returns
      a deployment error); `build_index.py` builds it (27 bundled requests);
      `--refresh` for incremental cron updates; local synonym edits preserved.
- [x] DESIGN/README/ISSUES rewritten to match the deployment model.

### Iteration 6 — Corpus as deployment data (done)

- [x] Corpus moved out of the runtime module to `boe_corpus.json`, loaded by
      `build_index.py`; `norms` stores `abbr`/`name`/`title` (schema version 2).
- [x] Runtime resolves norms (`norm`, `norms`, error listings) and refreshes
      from the database; no BOE identifiers remain in `boe_legal.py`.
- [x] Corpus file validation tests (27 unique entries, malformed/duplicate
      rejection).

### Iteration 7 — On-demand fallback for unindexed BOE ids (done, v1.4.0)

- [x] `boe_get_article` and `boe_get_toc` fetch unindexed BOE ids from `/id/{id}`, validate the in-force predicate and parse in memory.
- [x] Bounded per-instance LRU cache (8 entries / 8 MiB estimated) with eviction; oversized entries are not cached; no disk writes.
- [x] `boe_search` still searches the local index only; clear errors for fetch/parse/not-in-force failures.
- [x] Offline fallback tests and documentation updates.

### Iteration 8 — On-demand search for unindexed BOE ids (done, v1.5.0)

- [x] `boe_search` accepts unindexed BOE ids in `norms` (max 4 per call), fetches them on demand and searches the blocks in memory with the same strict-then-relaxed BM25 rules.
- [x] Shared BM25 ranking between the index fallback and on-demand blocks; searches without unindexed ids in `norms` never fetch.
- [x] Tests for on-demand search, cache reuse across search/article/TOC, mixed indexed + unindexed filters, remote-id cap, error propagation and block/index parity.
- [x] Documentation updates (`DESIGN.md`, `README.md`).

### Iteration 9 — Offset pagination for long results (done, v1.6.0)

- [x] Opt-in `offset` pagination on `boe_search`, `boe_get_article` and `boe_get_toc`: absolute character windows over the content body, `Offset`/`Size`/`EOF` markers and no `Next` cursor (same semantics as `smart_fetch_url`).
- [x] First-page (`offset=0`) cuts report content-based `Size: X of Y (truncated)`, so `X` continues directly as `offset`; headers/citation footer stay outside the offset space and are kept on every page.
- [x] `boe_get_article` now returns the full article text up to `max_chars` (2000-char clip remains search-hit only) and pages it with `offset`.
- [x] Tests for offset normalization, windowing/EOF/rebuild, page composition and method-level pagination (indexed and on demand); documentation updates.

### Iteration 10 — Norm discovery and lightweight remote article reads (done, v1.7.0)

- [x] Resolve unindexed norms by title/name via one listing `query` request with the four-condition in-force predicate (`limit=5`, allowlisted fields) and `/metadatos` validation.
- [x] Add a best-effort remote title fallback to `boe_search_norms` for non-empty queries with no local hits.
- [x] Lightweight `boe_get_article` for unindexed BOE ids: `/metadatos` + `/texto/indice` + `/texto/bloque/{bloque}` with bundle fallback when the article cannot be mapped; hierarchy derived from the index; no full-norm cache write on the light path.
- [x] Offline tests: listing query shape/predicate/allowlist, resolution rules and errors, light path request sequence/fallback/cache; manual live smoke checks of listing resolution and CE/CC light article reads.
- [x] Documentation corrections: `Accept` matrix (`application/xml` vs `application/json` per endpoint), listing `query`/`from`/`to`/`limit=-1` behaviour, four in-force filters including filter-only `estatus_derogacion`/`estatus_anulacion`, and listing field names (`identificador`, `url_html_consolidada`, nested `{codigo,texto}`).

## 5. Out of scope

- Historical versions and `as_of` queries.
- Foral/regional civil law, procedural law, jurisprudence, EU law.
- BOE HTML search engine as a discovery fallback (DESIGN §2.2).
- Full-corpus `texto:` search fallback via the listing API: it returns norms without article text or snippets and would bypass the local per-article index.
- Catalogue crawl or bulk listing (`limit=-1`, `from`/`to` discovery); unindexed norms are consulted only by explicit BOE id or resolved title.
- Cross-norm conflict resolution or legal interpretation.

## 6. TODO — candidate improvements (not scheduled)

Ordered by value/effort. None are required for the current scope.

- [ ] **Cache metadata + flat index for lightweight unindexed articles.**
  Each `boe_get_article` on an unindexed BOE id currently repeats
  `/metadatos` + `/texto/indice` + `/texto/bloque/{bloque}`. In follow-up
  questions about several articles of the same non-indexed norm (e.g. Ley del
  Notariado), the index is downloaded again per article. A bounded cache (or a
  separate small LRU entry holding metadata + index entries, respecting the
  memory policy) would leave only `/texto/bloque/{bloque}` per article.
  Worth it when multi-article follow-ups on unindexed norms are common;
  low-medium effort.
- [ ] **Avoid the duplicate `/metadatos` call on title resolution.**
  Resolving an unindexed title validates the id with `/metadatos`, and the
  lightweight article path then fetches `/metadatos` again. Small benefit
  (~1.3 kB per call) and a simple refactor if the resolution flow is touched.
- [ ] **Enforce the 4-remote-id cap before resolving extra names.**
  `boe_search` with more than 4 unresolved non-BOE-id names currently resolves
  all of them (listing + `/metadatos`) before returning the cap error. Trivial
  fix to stop earlier; low value (error path only).
- [ ] **Add gated live tests (`BOE_LIVE=1`).**
  One listing title resolution and one lightweight block read (CE/CC); two
  extra requests, update DESIGN §9's live-suite request count. Moderate value
  against API format drift; today this is covered by manual smoke checks.
- [ ] **Expand corpus and synonyms (no code).**
  Add phase-2 norms from DESIGN §3 to `boe_corpus.json` and rebuild; extend
  `boe_synonyms.json` as needed. Worth it depending on the topics used.

Evaluated and not worth doing:

- Full-corpus `texto:` search in `boe_search`: returns norms without article
  text or snippets, forces full downloads and breaks local latency (see §5).
- TOC from `/texto/indice`: the index is flat (no `tipo`/hierarchy) and would
  lose the current hierarchical TOC with precepto counts.
- JSON for text/blocks: not supported on `/texto` or `/texto/bloque`, and XML
  with `iterparse` bounds memory better.
- `limit=-1`, catalogue crawl or `from`/`to` refresh discovery: heavy (10 000
  entries / ~13 MB) and worse than the 27 `/metadatos` checks.
- `/analisis` and `/metadata-eli`: out of scope and add requests without
  improving article answers.
