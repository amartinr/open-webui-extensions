# BOE Legal — Design

Design document for `tools/boe_legal`, an Open WebUI tool that answers questions
about **Spanish basic legislation in force** from the consolidated legislation
published by the Agencia Estatal Boletín Oficial del Estado (AEBOE).

Companion to `README.md` (usage) and `PLAN.md` (implementation roadmap).

---

## 1. Purpose and scope

A single tool for the model to **look up and search current Spanish law** in the
BOE's consolidated corpus and get the text of the relevant **article**, not the
whole law.

Priorities, in this order:

1. **Agent efficiency** — one tool call should answer the question: response
   time, token count and the number of round-trips all matter.
2. **Current law only** — the tool answers about the law **in force at the
   moment of use**. It is not a legal-history tool.
3. **No hidden machinery** — no background processes/threads/timers, no files
   left behind, no memory leaks, no request storms against boe.es.

### Non-goals

- Historical versions ("what did the law say in 2020?").
- Foral/regional civil law (*derechos forales*).
- Procedural law (LEC, LECrim, LOPJ, LJCA, LRJS, mediation, constitutional
  procedure).
- Jurisprudence (TC, TS, TJUE), EU law (EUR-Lex), doctrine.
- Legal advice: the tool returns the **text** of the norms with their citation;
  interpretation belongs to the model/user.

---

## 2. Data source: BOE open-data API

Official API: `https://www.boe.es/datosabiertos/api/legislacion-consolidada`.
The open-data programme offers only four datasets — consolidated legislation,
BOE summary, BORME summary and auxiliary tables. There is **no search API**.

### 2.1 Verified facts (probed against the live API)

| Fact | Evidence |
|---|---|
| Only `Accept: application/xml` works | `application/json` and even `application/xml, */*` return HTTP 400 `No soportado ningún mime type de la cabecera Accept.` |
| Catalog is paginated, no filters | Only `limit` and `offset` are accepted (`?limit=1000` OK). `?q=`, `?titulo=`, `?page=` → HTTP 400 `Parámetros no soportados`. |
| Operations | `/id/{id}`, `/id/{id}/metadatos`, `/id/{id}/texto`, `/id/{id}/texto/indice`, `/id/{id}/texto/bloque/{bloque}`, `/id/{id}/analisis` |
| Payload sizes | CE 214 kB, CC 3.4 MB, CP 3.0 MB (full). `metadatos` ≈ 1 kB. A single block ≈ 0.5 kB. `texto/indice`: CE 54 kB, CC 631 kB. |
| Blocks | `<bloque id="a12" tipo="precepto" titulo="Artículo 12">`, block ids follow the article (`preambulo`, `tpreliminar`, `a1`, `art2`, `ci`, `dd`, `df`, `firma`…). `tipo` values seen: `precepto`, `encabezado`, `preambulo`, `nota_inicial`, `firma` (plus stray `Cabecera`/`Encabezado`). |
| Version history inside a block | A `<bloque>` carries **several `<version id_norma fecha_publicacion fecha_vigencia>`** (original + every amendment). The current text is the one with the latest `fecha_vigencia`. |
| Derogated articles stay in the text | Verified on CP arts. 617–622: `<p class="articulo">Artículos 617 a 622.</p> <p class="parrafo"><strong>(Derogados)</strong></p>` plus a `nota_pie`. |
| Consolidation state | `estado_consolidacion` codes from the official XSD (`tipos.xsd`): `0` Sin consolidar, `3` Finalizado, `4` Desactualizado. |
| In-force flags (in `metadatos`) | `vigencia_agotada` (`S`/`N`), `estatus_derogacion` (`S`/`N`), `estatus_anulacion` (`S`/`N`). |
| On the catalog page | `estado_consolidacion` and `vigencia_agotada` only; `estatus_derogacion`/`estatus_anulacion` require `/metadatos`. |
| A derogated law is still "consolidated" | Ley 30/1992: `estado_consolidacion=3` **and** `vigencia_agotada=S`, `estatus_derogacion=S`. Consolidation ≠ in force. |
| `fecha_actualizacion` | Per norm (metadatos) and per block (index): when AEBOE last consolidated the text. Used as the cache version. |

### 2.2 Rejected alternative: the HTML search engine

`https://www.boe.es/buscar/legislacion.php` does work (fields: `dato[0]`
scope all/estatal/autonómica/europea, `dato[1]=N` solo vigente, `dato[3]=(3 or 4)`
solo consolidada, `dato[2]` free text, `checkbox_solo_tit=S`, plus an advanced
form with rango/departamento/materia/fechas). Results are parseable
`<li class="resultado-busqueda">` items, 50 per page, capped at 10 000.

It is **not used** because:

- It is not an API: HTML without a contract, opaque `id_busqueda` pagination
  token, and `robots.txt` explicitly disallows `/buscar/legislacion.php?`.
- It returns **norms, not articles**, with no per-article snippet → the model
  would need follow-up calls, breaking priority #1.
- Its filters are insufficient for "in force now": "solo vigente" only checks
  `vigencia_agotada=N`, "solo consolidada" accepts codes 3 **and 4** and does
  not exclude derogated laws.
- Latency and token cost: ~60 kB of HTML per query over the network.

### 2.3 Rate etiquette

- Never on the query hot path: the index answers locally (see §5).
- Bounded concurrency (4–5) when checking metadata.
- Single-flight refresh; no automatic retries; identifying `User-Agent`.
- Tests never hit the network except an env-gated live suite capped at 3
  requests (§9).

---

## 3. Corpus

25 norms, all verified live as `estado_consolidacion=3 (Finalizado)` and
`vigencia_agotada=N`, `estatus_derogacion=N`, `estatus_anulacion=N`.
The list is a constant in the module (`CORPUS`); changing it is a code change
and is reconciled automatically against the database on open (§5).

| Abbrev | Norm | BOE ID |
|---|---|---|
| `CE` | Constitución Española 1978 | `BOE-A-1978-31229` |
| `LO3/2007` | LO 3/2007, igualdad efectiva de mujeres y hombres | `BOE-A-2007-6115` |
| `LO1/2004` | LO 1/2004, violencia de género | `BOE-A-2004-21760` |
| `L15/2022` | Ley 15/2022, igualdad de trato y no discriminación | `BOE-A-2022-11589` |
| `LOPDGDD` | LO 3/2018, Protección de Datos Personales y garantía de derechos digitales | `BOE-A-2018-16673` |
| `LO4/2000` | LO 4/2000, extranjería e integración social | `BOE-A-2000-544` |
| `CC` | Código Civil | `BOE-A-1889-4763` |
| `LAU` | Ley 29/1994, Arrendamientos Urbanos | `BOE-A-1994-26003` |
| `LPH` | Ley 49/1960, Propiedad Horizontal | `BOE-A-1960-10906` |
| `TRLPI` | RDL 1/1996, Ley de Propiedad Intelectual | `BOE-A-1996-8930` |
| `TRLGDCU` | RDL 1/2007, Defensa de los Consumidores y Usuarios | `BOE-A-2007-20555` |
| `CP` | LO 10/1995, Código Penal | `BOE-A-1995-25444` |
| `CCom` | Código de Comercio | `BOE-A-1885-6627` |
| `LSC` | RDL 1/2010, Ley de Sociedades de Capital | `BOE-A-2010-10544` |
| `TRLC` | RDL 1/2020, Ley Concursal | `BOE-A-2020-4859` |
| `LPAC` | Ley 39/2015, Procedimiento Administrativo Común | `BOE-A-2015-10565` |
| `LRJSP` | Ley 40/2015, Régimen Jurídico del Sector Público | `BOE-A-2015-10566` |
| `LCSP` | Ley 9/2017, Contratos del Sector Público | `BOE-A-2017-12902` |
| `LRBRL` | Ley 7/1985, Bases del Régimen Local | `BOE-A-1985-5392` |
| `LGT` | Ley 58/2003, General Tributaria | `BOE-A-2003-23186` |
| `ET` | RDL 2/2015, Estatuto de los Trabajadores | `BOE-A-2015-11430` |
| `LGSS` | RDL 8/2015, Ley General de la Seguridad Social | `BOE-A-2015-11724` |
| `LPRL` | Ley 31/1995, Prevención de Riesgos Laborales | `BOE-A-1995-24292` |
| `LETA` | Ley 20/2007, Estatuto del trabajo autónomo | `BOE-A-2007-13409` |
| `LSSI` | Ley 34/2002, Servicios de la Sociedad de la Información y Comercio Electrónico | `BOE-A-2002-13758` |

Explicitly out (decision 2026-12): foral civil law, all procedural law
(LEC, LECrim, LOPJ, LJCA, LRJS, mediation, LOTC), Código Penal Militar,
responsabilidad penal de menores.

Phase-2 candidates (substantive, not procedural, IDs to be verified when added):
Ley 12/2023 derecho a la vivienda, LO 8/2021 apoyo a personas con
discapacidad, Ley 60/2003 arbitraje, Ley 3/1991 competencia desleal, Ley 15/2007
defensa de la competencia, Ley 17/2001 marcas, Ley 24/2015 patentes.

---

## 4. Index architecture

The tool never dumps a whole law into the model context (CC = 3.4 MB of XML).
It keeps a **local, per-article index** in SQLite and answers from it.

### 4.1 Where the database lives

```
<DATA_DIR>/cache/tools/<tool_id>/boe_index.db       # the per-article index
<DATA_DIR>/cache/tools/<tool_id>/boe_synonyms.json  # editable synonym lexicon
```

Resolved exactly like `smart_fetch_url`'s cache: `from open_webui.config import
CACHE_DIR` (which Open WebUI computes as `DATA_DIR / 'cache'`), plus
`tools/<tool_id>/`, plus our own filename. No hardcoded paths, no env override.
Outside Open WebUI (tests/scripts) a fallback under `TMPDIR` is used, and the
path-based primitives let tests inject their own directory.

### 4.2 Schema

```sql
CREATE TABLE norms (
    id                   TEXT PRIMARY KEY,   -- BOE-A-…
    abbr                 TEXT NOT NULL,      -- CE, CC, CP, …
    title                TEXT NOT NULL,
    rango                TEXT,
    fecha_actualizacion  TEXT NOT NULL,      -- YYYYMMDDThhmmssZ
    url_eli              TEXT,
    url_html             TEXT,
    vigente              INTEGER NOT NULL    -- 1 if in force (see §4.4)
);

-- All blocks of the norm in document order (structure + text).
CREATE TABLE blocks (
    rowid_               INTEGER PRIMARY KEY,
    norm_id              TEXT NOT NULL,
    ord                  INTEGER NOT NULL,   -- position in the index
    block_id             TEXT NOT NULL,      -- a12, tpreliminar, ci, dd…
    tipo                 TEXT,               -- precepto | encabezado | preambulo | …
    title                TEXT,               -- "Artículo 12", "TÍTULO PRELIMINAR"
    hierarchy            TEXT,               -- "Título I › Capítulo II"
    text                 TEXT,               -- empty for headings
    derogado             INTEGER NOT NULL DEFAULT 0,
    fecha_vigencia       TEXT,               -- of the kept <version>
    UNIQUE (norm_id, block_id)
);

-- FTS5 over precepto blocks only (headings would pollute BM25 results).
CREATE VIRTUAL TABLE articles_fts USING fts5(
    text, title,
    norm_id UNINDEXED, block_id UNINDEXED,
    content='blocks', content_rowid='rowid',
    tokenize="unicode61 remove_diacritics 1"
);

CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
-- schema_version, index_built_at, last_metadata_check_at
```

- **Headings are stored but not FTS-indexed.** Verified: indexing every block
  makes "arrendamiento" rank `TÍTULO VI`/`CAPÍTULO III` above the actual
  articles. Only `tipo="precepto"` rows go into `articles_fts`.
- **Spanish without a stemmer**: FTS5 has no Spanish stemmer (only `porter` for
  English). `unicode61 remove_diacritics 1` handles accents (`proteccion` →
  `protección`) and prefix queries handle inflection well enough for legal
  lookup. Verified locally on SQLite 3.46.
- **`hierarchy`** is derived while walking the blocks in order: `encabezado`
  blocks update the running context (`TÍTULO …`, `CAPÍTULO …`, `SECCIÓN …`),
  the next `precepto` inherits it.
- **Fallback**: if FTS5 is not compiled into the instance's SQLite
  (`PRAGMA compile_options` / `CREATE VIRTUAL TABLE` fails on open), a pure
  Python BM25 over the `precepto` rows of `blocks` is used instead (same
  ranking shape, slower — a few ms). Detected at open time, never crashes.

### 4.3 What is indexed

- Only the **latest `<version>` by `fecha_vigencia`** of each block. Older
  versions and the `<nota_pie>` amendment notes are discarded (no historical
  feature; they only cost tokens).
- **Vacatio legis edge**: if the latest version's `fecha_vigencia` is in the
  future (a published reform not yet in force), the previous version is the one
  in force and is the one kept; the block carries
  `en vigor desde <fecha>` so the model can mention the upcoming change in the
  same line.
- **Derogated articles inside a vigente norm** (`(Derogad…` in the text) are
  stored with `derogado=1` and excluded from `search` results by default;
  `get_article` returns them marked `[derogado]`.
- Only `CORPUS` norms. No catalog-wide crawling.

### 4.4 In-force filter, applied at index time

A norm is indexed (and kept) only when all four hold:

```
vigencia_agotada     == "N"
estatus_derogacion   == "N"
estatus_anulacion    == "N"
estado_consolidacion == "3"   # Finalizado
```

- This is the **only** vigencia filtering in the tool. There is no `as_of`, no
  `incluir_derogadas`, no version parameter: everything the index returns is in
  force by construction, and the agent has no filter to choose.
- `estado_consolidacion=4 (Desactualizado)` is excluded: the consolidated text
  may lag behind the last amendment.
- When a norm stops satisfying the predicate on a refresh, its blocks are
  removed from the index. `get_article`/`search` by that norm return
  `Error: <norm> is no longer in force` instead of stale text.
- Every hit carries `act. <fecha_actualizacion>` so the response states the
  snapshot it is based on.

---

## 5. Freshness: no background anything

The database is a **self-managing cache**; the BOE API is always the source of
truth. Nothing runs in the background: no threads, no timers, no
`asyncio.create_task`, no scheduler.

| Trigger | What happens | Cost |
|---|---|---|
| Deployment (`build_index.py`, once) | (Re)builds the database: **one bundled request per norm** (`/id/{id}` carries metadatos + texto), in-memory parse, index; copies `boe_synonyms.json` next to it | 25 requests, ~4-5 s for the whole corpus (measured: CC download 0.44 s, parse 0.05 s, index 17 ms) |
| DB missing | **Nothing is built at runtime**: the lookup fails with `Error: BOE index not found at <path>; build it at deployment time with build_index.py` | 0 requests |
| Normal `search` / `get_article` / `get_toc` / `search_norms` | Read-only SQLite query | < 1 ms |
| `refresh_index()` (explicit call) | 25 `/metadatos` (~21 kB total), compare `fecha_actualizacion`; re-index only the norms that changed; drop norms no longer in force | ~2 s sequential / ~0.6 s at concurrency 5; +0.5 s per changed norm |
| `refresh_ttl_hours` valve (default `0` = off) | On the first call after the TTL, the same check runs inline on that call | same as above, once per TTL |
| `build_index.py --refresh` (cron/deploy) | Same incremental check from the command line; keeps the database in place (no rebuild, no downtime window) | ~2 s once per run |
| BOE unreachable during refresh | Serve the existing DB; record the failure; retry only when asked again | 0 |

- **Single-flight**: concurrent refresh requests in one process collapse into
  one check (an `asyncio.Lock`), so two calls cannot double the 25 requests.
- **The index is a deployment artifact**: the tool presumes `boe_index.db`
  exists and is consistent; it never creates it and does not re-verify the
  schema or the corpus on the hot path (the only check is that the file
  exists). `build_index.py` (see README, "Deployment") builds it once at
  deployment time, so the agent never pays the ~5 s download and the runtime
  stays simple: no cold start, no backoff, no partial states, no cross-process
  locking. A corrupt database simply surfaces SQLite's error as the plain
  `Error: …` result; the fix is re-running the builder.
- `refresh_index()` (and the opt-in TTL) still updates the existing index from
  BOE metadata; that is maintenance of an existing database, not creation.
- Writes are tiny (`DELETE` + `INSERT` per norm inside one transaction); the
  database is in default `journal_mode=DELETE` (no lingering `-wal`/`-shm`).
- The response header reports `act. <fecha_actualizacion>` per norm; the tool
  docstring tells the model to call `refresh_index()` only when the question
  demands strict currency ("¿está en vigor hoy…?").

---

## 6. Agent-facing API

Four read methods plus one maintenance method. All docstrings follow the
Open WebUI contract: reST `:param name:` directives, one per parameter, each
description on a single line.

### `search(query=None, queries=None, normas=None, limit=3, max_chars=None)`

- Returns the **top-k matching articles with their text** (default 3; an
  article longer than `ARTICLE_MAX_CHARS = 2000` is clipped with a per-article
  `Size: X of Y (truncated)` marker) — so the follow-up `get_article` call is
  unnecessary.
- `queries` accepts a list to answer several legal questions in **one** call;
  hits are deduplicated across queries (the same article returned once, with
  the queries that matched it).
- `normas` restricts to a subset by abbreviation (`["CC", "CP"]`).
- **Query relaxation and expansion**: strict all-terms matching first; if that
  does not fill `limit`, the query is relaxed to an OR over its non-stopword
  terms, expanded with a light Spanish stemmer (`consumirlas` → `consum`) and
  the synonym lexicon (`boe_synonyms.json`, e.g. `alquiler` → `arrendamiento`,
  `sueldo` → `salario`, `coche` → `vehículo`), and candidates are re-ranked by
  how many query concepts they cover (strict hits first). Expansion is
  **internal**: it changes which articles are retrieved, never the number of
  output tokens. It keeps natural-language questions (e.g. "usufructo sobre
  bienes fungibles") from coming back empty or buried when the norm words the
  concept differently.

  The lexicon is a structured JSON file (`{"version": 1, "synonyms":
  {"alquiler": ["arrendamiento", "arrendar"], …}}`) that lives **next to the
  database** and is copied there by `build_index.py`; editing it takes effect
  on the next search (no reindex, no restart). If the file is missing
  the stemmer and OR relaxation still apply; if it is malformed it is ignored
  with a log warning.
- Each hit:

```
**Código Civil (CC) · art. 231** — vigente · act. 2026-09-07
<text of the article>
```

- A shared citation block per norm at the end carries the BOE id and the
  consolidated HTML URL (never repeated per hit).
- Token budget: default `limit = 3`; every article is clipped to 2 000
  characters; the whole output is capped at `max_chars` (default 8 000, hard
  ceiling `MAX_OUTPUT_CHARS = 32768`; the argument/valve can lower it, never
  raise it). When a cut happens the `Size: X of Y (truncated)` marker is
  emitted (same convention as `smart_fetch_url`); no "retry with max_chars=…"
  hint is ever included. If the global cap trims the body, the citations
  footer is preserved (the trim happens in the body).

### `get_article(norma, articulo, max_chars=None)`

- Exact lookup by norm abbreviation and article number (`12`, `"12"`) or block
  id (`a12`); returns the article text plus hierarchy, state and date.
- Derogated articles are returned marked `[derogado]`.

### `get_toc(norma)`

- The stored structure (títulos, capítulos, secciones, artículos, disposiciones)
  without text, so the model can navigate without loading the law.

### `search_norms(query)`

- Local search over the 25-norm catalog (title, abbreviation, rango) to decide
  which law applies — no network, no article text.

### `refresh_index()`

- Explicit freshness check (§5). Returns a one-line summary
  (`checked 25 norms, updated 1, dropped 0`); never raises.

### Output rules (token minimisation)

- One compact header line per hit, then the text. No decorative markdown, no
  per-hit URLs, no repeated boilerplate.
- No cursor/next-call hints: every response is self-contained.
- Deduplicate hits; deterministic ordering (BM25 rank, ties by norm/order).
- Errors are plain text (`Error: …`) returned as the tool result — never a
  `chat:message:error` event (lesson from `owui_meta` v0.25.0: that event marks
  the message as failed and breaks the next send in Open WebUI 0.10.2).

### Valves

| Valve | Default | Purpose |
|---|---|---|
| `max_chars` | 8000 | Default per-result output cap (hard ceiling 32768) |
| `refresh_ttl_hours` | 0 | 0 = refresh only when explicitly asked; >0 = inline check after TTL |
| `verbose` | true | Progress/status events (admin only; users cannot change it) |
| `timeout_ms` | 15000 | HTTP timeout for BOE requests |

`UserValves`: `max_chars` only (admin-only settings: `verbose`, `refresh_ttl_hours`, `timeout_ms`).

---

## 7. Memory and lifecycle

Hard rules; the tool must stay flat in memory across thousands of calls.

| Rule | Why |
|---|---|
| Download → bytes in memory; parse with `ET.iterparse(io.BytesIO(raw))`, `elem.clear()` per block; `del raw` | Peak memory of a few MB regardless of law size (CC's 3 MB XML full tree ≈ 20–30 MB of Python objects) |
| **No RAM caches**: the DB is the only cache; no dict of results/articles, no `functools.lru_cache` on methods (it would pin `self` forever) | No unbounded growth; no instance leak |
| `LIMIT k` in every FTS query; only k rows materialised; output capped by `max_chars` | A single call cannot build a huge string |
| HTTP client created per refresh with `async with httpx.AsyncClient(...)` and closed on exit (also on error/cancel) | No pooled sessions kept alive (unlike `curl_cffi` in `smart_fetch_url`, which needs explicit `_aclose()`) |
| SQLite connection opened per operation inside `contextlib.closing`; `PRAGMA cache_size=-8000`, `temp_store=MEMORY`, `mmap_size=0` | No connections retained in `self`, no thread-affinity issues, no mmap holding |
| Bounded concurrency for metadata checks (`asyncio.Semaphore(4)` / 25 small tasks) | Bounded tasks, polite to BOE |
| No `atexit.register` (it pinned instances in `smart_fetch_url`); if a persistent resource ever appears, `weakref.finalize(self, ..., weakref.ref(self))` | Instances stay collectable by GC |
| No threads, no executors, no background tasks | Nothing outlives the call |
| Rebuild/update in-place in one transaction; journal mode `DELETE`; no temp files or `.tmp` renames. One process reads `boe_synonyms.json` per relaxed search (no RAM cache) | Two artifacts only: `boe_index.db` and the seeded `boe_synonyms.json`. A hot journal after a crash is recovered and removed automatically by SQLite on next open |
| Nothing downloaded is ever written to disk | Downloads are indexed straight from memory; deleting the DB is the only file operation, and it self-heals |

Measured budget (local run, 2026-12): CC parse 0.05 s, index 17 ms, DB 1.7 MB,
FTS query 0.0–0.7 ms; 25-norm DB ≈ 10–12 MB.

---

## 8. Error model

- **Never raise** to the model: every failure becomes a plain-text
  `Error: …` result.
- Unknown norm abbreviation → error listing the valid abbreviations.
- `get_article` with an article that does not exist → error naming the law and
  the article; article derogated → returned marked `[derogado]`; norm no longer
  in force → `Error: <norm> is no longer in force`.
- BOE unreachable / HTTP non-200 / malformed XML during refresh → the existing
  DB keeps serving; refresh reports the failure in its summary line.
- Index file missing → `Error: BOE index not found at <path>; build it at
  deployment time with build_index.py` (no network). Same message from
  `refresh_index()`. Anything else about the database (corrupt file, missing
  table, stale corpus) is presumed not to happen and surfaces as the plain
  SQLite `Error: …` text; the deployment build (`build_index.py`) removes the
  half-built file if it fails, so no partial database is left behind.
- Offsets/format validation is not applicable here: there are no offsets and
  only one output format.
- Missing FTS5 → transparent fallback to pure-Python BM25 (tested).

---

## 9. Testing

All tests are offline by default; the network is only used by an env-gated live
suite.

**Offline (default suite, `pytest tools/boe_legal/test/`):**

- Fixtures: small XML samples (blocks with several `<version>`, a derogated
  article, headings, `metadatos` with each state) committed under `test/fixtures/`;
  HTTP mocked with `httpx.MockTransport`.
- Parsing: latest-version selection, vacatio legis edge, derogado detection,
  hierarchy derivation, heading blocks excluded from FTS.
- Vigencia filter: norms failing any of the four conditions are dropped;
  `estado_consolidacion=4` excluded; a norm that becomes derogated on refresh
  disappears from results.
- Search: BM25 ranking, accents/prefixes, `normas` filter, multi-query dedupe,
  `Size` marker, `max_chars` cap and hard ceiling.
- Storage: in-place update does not duplicate rows; no `-wal`/`-shm`/`.tmp`/
  journal files left in the directory after operations; DB is the only file.
- FTS5 fallback path (forced off) returns the same hits.
- Memory/lifecycle: 1 000 local `search()` against a fixture DB, 20 mocked
  `refresh_index()` cycles (changed norm, new derogation, timeout, corrupt XML),
  50 `Tools` instances created/discarded in a subprocess — `tracemalloc`/GC
  assertions that nothing grows and instances are collected. No network.
- Deployment build (`build_index.py`): 25 bundled requests (one per norm);
  rewrites the database from scratch; a failure removes the file. The tool
  returns the deployment error (zero network) when the index file is missing,
  surfaces SQLite errors on a corrupt file, and does not re-check the corpus
  on the hot path.
- Error paths: unknown abbreviation, missing article, missing index →
  deployment error (no network), corrupt index → SQLite error as plain text,
  refresh failures keep serving.

**Open WebUI integration contract (`test_openwebui_compat.py`, offline):**
the module source is `exec()`ed into a fresh module without `__file__` (how
Open WebUI loads tools from the DB), `_cache_root()` resolves through
`open_webui.config.CACHE_DIR`, valve schemas/defaults match, public methods are
async and accept `__event_emitter__`/`__user__`/`__id__`, and the only
third-party imports are the declared `httpx` (plus bundled `pydantic` and the
guarded `open_webui`).

**Live suite (skipped unless `BOE_LIVE=1`):**

- At most **3 requests** per run (e.g. `metadatos` of CE, `/texto` of CE,
  `/texto/bloque/a12`), no loops, no retries, identifying `User-Agent`.
  Asserts the response shapes the parser depends on.

---

## 10. Related documents

- `README.md` — user-facing description, corpus table, methods, output example.
- `PLAN.md` — iterative implementation plan and delivery conventions.
- `tools/smart_fetch_url/DESIGN.md` — conventions reused here: cache directory
  resolution, `Size` truncation marker, lifecycle/leak lessons.
- `tools/owui_meta/DESIGN.md` / `PLAN.md` — Open WebUI tool conventions:
  frontmatter, reST docstrings, never emitting `chat:message:error`.
