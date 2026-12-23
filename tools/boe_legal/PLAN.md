# Implementation Plan — boe_legal

Turns [DESIGN.md](./DESIGN.md) into a working Open WebUI tool, one iteration at
a time. Guiding rule: **every iteration ends with a working, testable,
committable product** — never a half-wired feature.

**Branch:** `feat/boe_legal_tool`
**Status:** All iterations (0–4) **done** — v1.0.0.

---

## 1. Conventions

| Rule | Value |
|---|---|
| Commit format | Conventional Commits with the tool directory as scope: `type(boe_legal): subject` |
| Language | Code, comments, tests and documentation in **English** |
| One commit per iteration | Docs and tests ride along with the feature |
| Module file | `boe_legal.py` (same naming rule as `owui_meta.py`) |
| Versioning | `version:` field in the module header, bumped every iteration (`0.1.0` → `1.0.0`) |
| Dependencies | stdlib + `httpx` only (bundled with Open WebUI). `sqlite3` is stdlib. No new pip requirements |
| Open WebUI contract | Top-level frontmatter docstring (`title`, `id`, `author`, `description`, `required_open_webui_version`, `requirements`, `version`, `licence`); reST `:param name:` directives, one per parameter, each description on a single line; `__request__`/`__user__`/`__id__` never documented |
| Never emit `chat:message:error` | Errors are returned as plain text in the tool result (lesson from `owui_meta` v0.25.0) |
| No background work | No threads, timers, `create_task`, daemons, or schedulers (DESIGN §5, §7) |
| No files left behind | Downloads stay in memory; `boe_index.db` is the only artifact (DESIGN §7) |

---

## 2. Validation loop (each iteration)

1. `python3 -m pytest tools/boe_legal/test/ -q` — the offline suite must pass.
2. `python3 -c "import ast,sys; ast.parse(open('tools/boe_legal/boe_legal.py').read())"` — syntax check.
3. Import check outside Open WebUI (standalone fallbacks work).
4. Update `README.md` method docs if the public surface changed.
5. Commit with the scope `boe_legal`.

Live checks are opt-in (`BOE_LIVE=1`) and capped at 3 requests; they are never
part of the default run.

---

## 3. Corpus (constant `CORPUS`, IDs verified live)

25 norms, grouped (full table with IDs in DESIGN §3): CE, LO3/2007, LO1/2004,
L15/2022, LOPDGDD, LO4/2000; CC, LAU, LPH, TRLPI, TRLGDCU; CP; CCom, LSC, TRLC;
LPAC, LRJSP, LCSP, LRBRL, LGT; ET, LGSS, LPRL, LETA; LSSI.

Excluded by decision: foral law, all procedural law (LEC, LECrim, LOPJ, LJCA,
LRJS, mediation, LOTC), CP Militar, menores. Phase-2 candidates listed in
DESIGN §3.

---

## 4. Iterations

### Iteration 0 — Docs + scaffolding ✅ DONE

- [x] `DESIGN.md` with the validated source facts, corpus, index schema,
      freshness model, memory rules, error model and testing strategy.
- [x] `PLAN.md` (this file).
- [x] `README.md`.
- [x] `LICENSE` (MIT).
- [x] Branch `feat/boe_legal_tool` created from `master`.

*Commit:* `docs(boe_legal): add design, plan and README for the BOE legal tool`

---

### Iteration 1 — Corpus, BOE client, XML parser, SQLite index

Goal: build and refresh the index from the API, with no queries exposed yet. ✅ DONE (v0.1.0)

- [x] Module header: frontmatter (`title: BOE Legal`, `id: boe_legal`,
      `version: 0.1.0`, `requirements: httpx`), `Tools` class with `Valves`.
- [x] `CORPUS` constant: `(abbr, boe_id)` for the 25 norms.
- [x] BOE client (async, `httpx`):
  - `Accept: application/xml` (only accepted mime type);
  - `fetch_metadatos(id)`, `fetch_texto(id)`, `fetch_bloque(id, block_id)`;
  - `async with httpx.AsyncClient(...)` per operation, closed on exit;
  - timeout from valve, identifying `User-Agent`, no retries.
- [x] Metadata parser: `estado_consolidacion` code, `vigencia_agotada`,
      `estatus_derogacion`, `estatus_anulacion`, `fecha_actualizacion`,
      `url_eli`, `url_html`, rango, title → in-force predicate (DESIGN §4.4).
- [x] Text parser (`ET.iterparse` over `io.BytesIO(raw)`, `elem.clear()`):
  - all `<bloque>` in order → `(block_id, tipo, title, text, hierarchy)`;
  - only the latest `<version>` by `fecha_vigencia`; vacatio legis edge;
  - `(Derogad…)` detection → `derogado=1`;
  - `encabezado` blocks update hierarchy, `precepto` inherits it;
  - no historical versions, no `nota_pie` (keep the on-vigencia note only).
- [x] SQLite storage layer: schema from DESIGN §4.2, `schema_version`,
      `journal_mode=DELETE`, per-operation `closing(connection)` with the
      documented PRAGMAs, in-place `DELETE`+`INSERT` per norm in one
      transaction, `articles_fts` over `precepto` rows only, FTS5 detection and
      pure-Python BM25 fallback scaffold.
- [x] Corpus reconciliation on open (add/remove norms vs `CORPUS`) and cold
      start inline build; `refresh_index()` with single-flight and
      `refresh_ttl_hours` valve (default `0`).
- [x] Offline tests with XML fixtures + `httpx.MockTransport`: in-force
      predicate, latest-version/vacatio, derogado, hierarchy, heading exclusion,
      reconciliation, no files left behind, FTS5-fallback path.

*Commit:* `feat(boe_legal): build the per-article SQLite index from the BOE API (v0.1.0)`

---

### Iteration 2 — Query surface (the agent's four methods)

Goal: answer questions in one call from the local index. ✅ DONE (v0.2.0)

- [x] `search(query=None, queries=None, normas=None, limit=5, max_chars=None)`:
      FTS5 BM25 (weights over text/title), `derogado=0` by default, `normas`
      filter, multi-query dedupe, top-k **full article text** in the response,
      one shared citation line per norm (BOE id + consolidated HTML URL),
      header `**<Norm> · art. N** — vigente · act. YYYY-MM-DD`.
- [x] `get_article(norma, articulo, max_chars=None)`: number or block id,
      `[derogado]` marking, `en vigor desde` when applicable.
- [x] `get_toc(norma)`: structure without text.
- [x] `search_norms(query)`: local catalog search by title/abbreviation/rango.
- [x] Output budget: `max_chars` default 8000, hard ceiling
      `MAX_OUTPUT_CHARS = 32768` (argument/valve can only lower it),
      `Size: X of Y (truncated)` marker, no retry hints, no cursor fields.
- [x] Error model (DESIGN §8): plain-text `Error: …` results, valid-abbrev
      listing, unknown article, norm no longer in force.
- [x] Progress events behind the `verbose` valve; never `chat:message:error`.
- [x] Tests: ranking, accents/prefixes, filters, dedupe, truncation, error
      paths, determinism, output compactness.

*Commit:* `feat(boe_legal): add search, get_article, get_toc and search_norms (v0.2.0)`

---

### Iteration 3 — Freshness, lifecycle and memory hardening

Goal: prove the no-background / no-leak / no-garbage contract. ✅ DONE (v0.3.0)

- [x] `refresh_index()` end-to-end: metadata diff → per-norm re-index,
      dropped norms removed, one-line summary; failure of BOE keeps serving.
- [x] Cold-start failure rollback (no partial DB, no stray files).
- [x] Memory/lifecycle tests (DESIGN §9): 1 000 local `search()`, 20 mocked
      refresh cycles (changed norm, new derogation, timeout, corrupt XML),
      50 `Tools` instances in a subprocess — `tracemalloc`/GC assertions.
- [x] Storage hygiene test: directory contains only `boe_index.db` after all
      operations (no `-wal`, `-shm`, `.tmp`, journals).
- [x] Concurrency test: single-flight refresh (two concurrent calls → one
      metadata pass).
- [x] Live suite (skipped by default, `BOE_LIVE=1`) capped at 3 requests.

*Commit:* `test(boe_legal): cover refresh, storage hygiene and memory lifecycle (v0.3.0)`

---

### Iteration 4 — Integration and 1.0.0 ✅ DONE (v1.0.0)

- [x] Final Open WebUI docstrings (`:param`, single-line descriptions) and
      `UserValves` (`max_chars`, `verbose`).
- [x] `README.md` final pass: methods, corpus, output example, valves,
      data-source/attribution note.
- [x] Root `README.md`: add the row to the Tools table with `1.0.0`.
- [x] Version `1.0.0`; full offline suite green; manual smoke check in an
      Open WebUI instance if available.
- [x] `ISSUES.md` (monorepo convention) with any known limitation, e.g. the
      HTML search engine is not used, historical versions are out of scope.

*Commit:* `chore(boe_legal): integrate the tool into the repo docs (v1.0.0)`

---

## 5. Out of scope (deferred)

- Historical versions / `as_of` queries.
- Foral/regional civil law; procedural law; jurisprudence; EU law (EUR-Lex).
- BOE HTML search engine as a discovery fallback (rejected: not an API,
  disallowed by `robots.txt`, returns norms without snippets; DESIGN §2.2).
- Cross-norm conflict resolution or legal interpretation.
- Multi-language output (norms are Spanish; output stays Spanish-source).
