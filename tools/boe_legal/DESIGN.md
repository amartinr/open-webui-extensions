# BOE Legal — Design

`tools/boe_legal` is an Open WebUI tool that queries Spanish basic legislation
in force using the consolidated texts published by the Agencia Estatal Boletín
Oficial del Estado (AEBOE).

Companion documents: `README.md` (usage and deployment), `PLAN.md`
(implementation record). Items marked *(planned, iteration 10)* are specified
here but not yet implemented.

## 1. Scope

The tool answers questions about legislation in force by returning the text of
the relevant article with its citation.

Requirements, in priority order:

1. One tool call answers the question (latency, output tokens, round-trips).
2. Only law in force at the time of use is returned.
3. No background processes, threads, timers or files beyond the index; only a
   bounded in-memory LRU cache for on-demand lookups.

Out of scope: historical versions, foral/regional civil law, procedural law
(LEC, LECrim, LOPJ, LJCA, LRJS, mediation, LOTC), Código Penal Militar,
criminal liability of minors, jurisprudence, EU law, legal advice.

## 2. Data source

API: `https://www.boe.es/datosabiertos/api/legislacion-consolidada`. The BOE
open-data programme provides four datasets (consolidated legislation, BOE
summary, BORME summary, auxiliary tables). There is no article-level search
API; the catalog listing accepts a norm-level `query` filter (§2.1).

### 2.1 API behaviour

| Item | Behaviour |
|---|---|
| `Accept` header | Required: missing header, `*/*` and `text/xml` return HTTP 400; `application/xml, */*` is accepted. `application/xml` works on every operation; `application/json` works on the listing, `metadatos`, `metadata-eli`, `analisis` and `texto/indice`, and returns HTTP 400 on `/id/{id}`, `/texto` and `/texto/bloque`. The tool sends `Accept: application/xml`. |
| Catalog listing | `GET /legislacion-consolidada`; accepts `limit` (default 50; `-1` returns at most 10 000 entries, ~13 MB), `offset`, `from`/`to` (`AAAAMMDD`) and `query`. |
| Listing `query` | Percent-encoded JSON `{"query":{"query_string":{"query":"…"}}}` (empty `range`/`sort` return HTTP 400). `query_string` supports `and`/`or`/`not`, quotes and fields `titulo`, `texto`, `identificador`/`id`, `materia@codigo`, `departamento@codigo`, `ambito@codigo`, `rango@codigo`, `fecha_disposicion`, `numero_oficial`, `fecha_publicacion`, `diario_numero`, `vigencia_agotada`, `estatus_derogacion`, `estatus_anulacion`, `estado_consolidacion@codigo`. Unknown fields return HTTP 500; malformed queries return 400. |
| Listing item fields | `identificador`, `titulo`, `fecha_actualizacion`, `vigencia_agotada`, nested `{codigo,texto}` for `ambito`, `departamento`, `rango` and `estado_consolidacion`, `url_eli`, `url_html_consolidada`. `estatus_derogacion` and `estatus_anulacion` are filterable but not returned. |
| Operations | `/legislacion-consolidada`, `/id/{id}`, `/id/{id}/metadatos`, `/id/{id}/metadata-eli`, `/id/{id}/texto`, `/id/{id}/texto/indice`, `/id/{id}/texto/bloque/{bloque}`, `/id/{id}/analisis`. |
| HTTP errors | 400 malformed parameter or unsupported `Accept`, 403 method not allowed, 404 identifier not found, 500 server error (including unknown `query` field). |
| Sizes | CE 214 kB, CC 3.4 MB, CP 3.0 MB (full text); `metadatos` ≈ 1 kB; block ≈ 0.5 kB; `texto/indice` CE 54 kB, CC 631 kB. |
| Blocks | `<bloque id tipo titulo>`; ids follow the article (`preambulo`, `tpreliminar`, `a1`, `art2`, `ci`, `dd`, `df`, `firma`); `tipo` ∈ {`precepto`, `encabezado`, `preambulo`, `nota_inicial`, `firma`}. |
| Versions | Each block carries one `<version fecha_publicacion fecha_vigencia>` per amendment; the current text is the one with the latest `fecha_vigencia`. |
| Derogated articles | Kept in the text with `(Derogado…)` and a `nota_pie`. |
| Consolidation state | `estado_consolidacion`: `0` Sin consolidar, `3` Finalizado, `4` Desactualizado. |
| `texto/indice` | Flat list of `bloque` entries with `id`, `titulo`, `fecha_actualizacion` and `url`; no `tipo` or hierarchy, so it maps articles to block ids but cannot build the hierarchical TOC. |
| In-force flags | `vigencia_agotada`, `estatus_derogacion`, `estatus_anulacion` (`S`/`N`); returned only in `/metadatos`. Listing filters accept all four in-force conditions, but only `vigencia_agotada` and `estado_consolidacion` are returned in the listing payload. |
| Consolidation ≠ in force | A derogated norm can be `estado_consolidacion=3` with `vigencia_agotada=S` (e.g. Ley 30/1992). |
| `fecha_actualizacion` | AEBOE consolidation date per norm; used as the version key. |

### 2.2 HTML search engine (not used)

`https://www.boe.es/buscar/legislacion.php` exists (filters: scope, solo
vigente, solo consolidada, free text, title-only; advanced form with rango,
departamento, materia, dates; 50 results per page, cap 10 000).

It is not used; norm discovery uses the open-data listing endpoint (§2.1)
instead. The HTML page is discarded because:

- Not an API: HTML without contract, opaque `id_busqueda` pagination token;
  `robots.txt` disallows `/buscar/legislacion.php?`.
- Returns norms, not articles, with no per-article snippets.
- Filters do not match the in-force predicate: "solo vigente" checks only
  `vigencia_agotada=N`; "solo consolidada" accepts states 3 and 4 and does not
  exclude derogated norms.
- ~60 kB of HTML per query over the network.

### 2.3 Request policy

- The query path uses the local index. Searches without unindexed BOE ids in
  `norms` (and without an unresolved norm name) never fetch.
- Unindexed norms are resolved by BOE id, or, when the input is not a BOE id
  and does not resolve locally, by title/name via one listing `query` request
  restricted by the four-condition in-force predicate, then validated with
  `/metadatos` (§3.1).
- `boe_search` fetches one `/id/{id}` bundle per unindexed BOE id in `norms`
  (up to 4 ids per call). `boe_get_toc` fetches the same bundle because the
  flat `texto/indice` lacks hierarchy. `boe_get_article` uses the lightweight
  path (`/metadatos` + `/texto/indice` + `/texto/bloque/{bloque}`) and falls
  back to the bundle when the article cannot be mapped *(planned, iteration
  10)*.
- Listing queries are bounded (`limit` ≤ 5), use only allowlisted fields, and
  never crawl the catalogue (`limit=-1`), use `from`/`to` or run full-corpus
  `texto:` searches (the listing returns norms without article snippets).
- On-demand fetches are single-norm, no retries, no disk writes, and cached in
  a bounded per-instance LRU memory cache (full-norm bundles only; the
  lightweight article path does not populate it).
- Metadata checks use bounded concurrency (4).
- Refresh is single-flight per process; no automatic retries; no custom
  `User-Agent` (httpx's default Python/httpx user agent is sent).
- Tests do not use the network except an env-gated live suite (3 requests).

## 3. Corpus

The corpus is deployment input: `boe_corpus.json` next to `build_index.py`
(`{"version": 1, "norms": [{"abbr": "CE", "id": "BOE-A-1978-31229", "name":
"Constitución Española"}, …]}`). The builder downloads each entry and stores
`abbr`, `name` and the BOE `title` in the `norms` table; the runtime module has
no corpus list and resolves norms from the database. All 27 entries verified as
`estado_consolidacion=3` with `vigencia_agotada=N`, `estatus_derogacion=N`,
`estatus_anulacion=N`.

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
| `TRLCI` | RDL 1/2004, texto refundido de la Ley del Catastro Inmobiliario | `BOE-A-2004-4163` |
| `RCI` | RD 417/2006, Reglamento del Catastro Inmobiliario | `BOE-A-2006-7264` |
| `ET` | RDL 2/2015, Estatuto de los Trabajadores | `BOE-A-2015-11430` |
| `LGSS` | RDL 8/2015, Ley General de la Seguridad Social | `BOE-A-2015-11724` |
| `LPRL` | Ley 31/1995, Prevención de Riesgos Laborales | `BOE-A-1995-24292` |
| `LETA` | Ley 20/2007, Estatuto del trabajo autónomo | `BOE-A-2007-13409` |
| `LSSI` | Ley 34/2002, Servicios de la Sociedad de la Información y Comercio Electrónico | `BOE-A-2002-13758` |

Changing the corpus means editing `boe_corpus.json` and re-running
`build_index.py`; no runtime code change is required.

Phase-2 candidates: Ley 12/2023 derecho a la vivienda, LO 8/2021 apoyo a
personas con discapacidad, Ley 60/2003 arbitraje, Ley 3/1991 competencia
desleal, Ley 15/2007 defensa de la competencia, Ley 17/2001 marcas, Ley
24/2015 patentes.

### 3.1 On-demand norm resolution

The local index still covers the 27-norm corpus; discovery does not crawl the
catalogue. When `boe_search` (`norms`), `boe_get_article` or `boe_get_toc`
receives a norm identifier that does not resolve in the local database and is
not a BOE id, the tool issues one listing query:

```
{"query":{"query_string":{"query":"titulo:\"<input>\" and vigencia_agotada:N and estatus_derogacion:N and estatus_anulacion:N and estado_consolidacion@codigo:3"}}}
```

- `limit=5`; no `from`/`to`, no pagination, no `limit=-1`.
- Only allowlisted fields are sent; `texto:` is not used for discovery
  (listing hits are norms without article text or snippets).
- A result is accepted when it is the only result or when one result's
  normalized `titulo` matches the normalized input exactly; ambiguous matches
  return an error listing up to 3 candidate ids and titles.
- The resolved `identificador` is validated with `/metadatos` against the full
  four-condition predicate before any text is returned. The listing filter is
  only a pre-filter because `estatus_derogacion`/`estatus_anulacion` are not
  returned in the listing payload.
- The resolved norm is then served on demand like an unindexed BOE id (no
  database write).
- `boe_search_norms` keeps searching the local catalogue; when a non-empty
  query has no local hits it adds up to 5 remote title matches marked as not
  indexed (best effort: a listing failure is logged and degrades to the local
  no-match message).

## 4. Index

### 4.1 Location

```
<DATA_DIR>/cache/tools/<tool_id>/boe_index.db
<DATA_DIR>/cache/tools/<tool_id>/boe_synonyms.json
```

`<tool_id>` is the tool id in Open WebUI (`boe_legal`). The path is derived
from `open_webui.config.CACHE_DIR`; outside Open WebUI a `TMPDIR` fallback is
used. The tool reads the database; it never creates it. `build_index.py`
builds it at deployment time.

### 4.2 Schema

```sql
CREATE TABLE norms (
    id                   TEXT PRIMARY KEY,   -- BOE-A-…
    abbr                 TEXT NOT NULL,
    name                 TEXT NOT NULL,      -- short display name (corpus)
    title                TEXT NOT NULL,
    rango                TEXT,
    fecha_actualizacion  TEXT NOT NULL,      -- YYYYMMDDThhmmssZ
    url_eli              TEXT,
    url_html             TEXT,
    vigente              INTEGER NOT NULL
);

CREATE TABLE blocks (
    rid            INTEGER PRIMARY KEY,
    norm_id        TEXT NOT NULL,
    ord            INTEGER NOT NULL,
    block_id       TEXT NOT NULL,
    tipo           TEXT,
    title          TEXT,
    hierarchy      TEXT,
    text           TEXT,
    derogado       INTEGER NOT NULL DEFAULT 0,
    fecha_vigencia TEXT,
    upcoming       TEXT,
    UNIQUE (norm_id, block_id)
);

CREATE VIRTUAL TABLE articles_fts USING fts5(
    text, title,
    norm_id UNINDEXED, block_id UNINDEXED,
    content='blocks', content_rowid='rid',
    tokenize="unicode61 remove_diacritics 1"
);

CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
-- schema_version, fts5, last_metadata_check_at
```

`SCHEMA_VERSION = "2"` (adds `name`). A database built with a different schema
version must be rebuilt with `build_index.py`.

Design points:

- Only `tipo='precepto'` rows are indexed in `articles_fts`; indexing headings
  makes them outrank articles in BM25 results.
- Tokenizer: `unicode61 remove_diacritics 1`; queries add prefix wildcards
  (4+ characters). There is no Spanish stemmer in FTS5; query-side stemming is
  described in §6.
- `hierarchy` is built while walking blocks in order: `encabezado` blocks set
  the running context (título, capítulo, sección); subsequent `precepto` blocks
  inherit it.
- If FTS5 is unavailable, search falls back to a pure-Python BM25 over the
  `precepto` rows of `blocks`.

### 4.3 Indexed content

- Latest `<version>` by `fecha_vigencia` per block; historical versions and
  `nota_pie` notes are dropped.
- If the latest version's `fecha_vigencia` is in the future, the previous
  version is kept and the block records `upcoming` (rendered as
  `nueva versión desde <date>`).
- Articles whose text contains `(Derogad…)` are stored with `derogado=1`,
  excluded from `boe_search`, and returned by `boe_get_article` marked `[derogado]`.
- Preamble, headings and signature blocks are stored without text.

### 4.4 In-force filter

A norm is indexed only when all four conditions hold:

```
vigencia_agotada     == "N"
estatus_derogacion   == "N"
estatus_anulacion    == "N"
estado_consolidacion == "3"   # Finalizado
```

The filter is applied at index time. There is no `as_of`, `incluir_derogadas`
or version parameter. State 4 (Desactualizado) is excluded. When a refresh
finds a norm that no longer satisfies the predicate, its blocks are removed and
lookups return `Error: <norm> is no longer in force`. Every hit carries
`act. <fecha_actualizacion>`.

The same four conditions are available as listing `query` filters
(`vigencia_agotada:N`, `estatus_derogacion:N`, `estatus_anulacion:N`,
`estado_consolidacion@codigo:3`); `estado_consolidacion=3` alone lets a norm
with `vigencia_agotada=S` through. Listing filters are a pre-filter only: a
norm resolved through the listing is still validated with `/metadatos`.

## 5. Lifecycle and freshness

| Event | Behaviour | Cost |
|---|---|---|
| Paginated lookup (`offset > 0`) | Same lookup/search as offset 0, then a character window of the content body; headers and citations footer are repeated; markers report `Offset`/`Size`/`EOF` | Same local/remote cost as the call (no extra requests) |
| Deployment build (`build_index.py`) | Rebuilds the database from scratch from `boe_corpus.json`: one `/id/{id}` request per norm (metadatos + texto), in-memory parse, index; seeds `boe_synonyms.json` if absent. Locates `boe_legal.py` via `--module`, script directory, `--dest`, cwd, or `<DATA_DIR>/cache/tools/*/boe_legal.py` | 27 requests, ~4 s |
| Index file missing | Lookup fails with `Error: BOE index not found at <path>; build it at deployment time with build_index.py`; no request, no file created | 0 |
| Lookup (`boe_search`, `boe_get_article`, `boe_get_toc`, `boe_search_norms`) | Read-only SQLite query; the only index check is that the file exists | < 1 ms local query |
| Unindexed norm name/title lookup | One listing `query` request with the four-condition predicate (`limit=5`), resolve a unique or exact title match, then fetch and validate the norm; no DB write | 1 listing request + 1 `/metadatos` + the subsequent on-demand fetch; errors as plain `Error: …` |
| Unindexed BOE id in `boe_search` norms filter and `boe_get_toc` | Fetch `/id/{id}` from the BOE API, check the in-force predicate, parse in memory, serve from the bounded per-instance LRU cache (max 8 entries / 8 MiB estimated); no DB write. `boe_search` ranks the fetched blocks in memory with the same strict-then-relaxed matching rules | 1 request per norm on cache miss, 0 on hit; errors are returned as plain `Error: …` |
| Unindexed BOE id in `boe_get_article` *(planned, iteration 10)* | If the full norm is cached, serve from it; otherwise `/metadatos` + `/texto/indice` + `/texto/bloque/{bloque}` (latest version), validate in force; fall back to the `/id/{id}` bundle when the article cannot be mapped from the index; the light path does not write the full-norm LRU cache | 3 requests on cache miss (CE ~55 kB, CC ~632 kB) vs 1 request (CC 3.4 MB); fallback bundle as above |
| `boe_search` without unindexed BOE ids in `norms` (and without unresolved norm names) | Searches the local index only; never fetches | 0 |
| `boe_refresh_index()` | 27 `/metadatos` requests; re-indexes norms whose `fecha_actualizacion` or in-force state changed; drops norms no longer in force | ~2 s sequential, ~0.6 s at concurrency 4; +0.5 s per changed norm |
| `refresh_ttl_hours` (default `0`) | If > 0, the first lookup after the TTL runs the `boe_refresh_index()` check inline | as above, once per TTL |
| `build_index.py --refresh` | Same incremental check from the CLI; keeps the database in place | ~2 s |
| BOE unreachable during refresh | Existing database keeps serving; failures are reported in the refresh summary | 0 |

- The database is presumed present and consistent. Schema and corpus are not
  re-validated on the query path; SQLite errors on a damaged file are returned
  as plain `Error: …` text and resolved by re-running `build_index.py`.
- Refresh is single-flight per process (`asyncio.Lock`).
- Writes are per-norm transactions (`DELETE` + `INSERT`); `journal_mode=DELETE`.
- `boe_refresh_index()` returns `Checked 27 norms, N updated, M dropped, K unchanged.`

## 6. Tool API

All methods are async. Docstrings follow the Open WebUI contract: reST
`:param name:` directives, one per parameter, single-line descriptions.

### `boe_search(query=None, queries=None, norms=None, limit=3, max_chars=None, offset=0)`

- Returns up to `limit` articles with their text.
- `queries`: list of queries resolved in one call; hits deduplicated.
- `norms`: abbreviations (or BOE ids or display names) restricting the search.
  Unindexed BOE ids (up to 4 per call) are fetched on demand, checked as in
  force, and searched in memory with the same matching rules; mixing indexed
  and unindexed ids in one filter is allowed. A display name or title not in
  the local database is resolved via the listing query (§3.1), still subject
  to the 4-id remote cap.
- Matching: strict all-terms match first. If fewer than `limit` results are
  found, the query is relaxed to an OR over its non-stopword terms, expanded
  with a query-side Spanish stemmer (`consumirlas` → `consum`) and the synonym
  lexicon, then re-ranked by the number of query concepts covered. Strict hits
  come first. Expansion is internal and does not change output size.
- `boe_synonyms.json`: `{"version": 1, "synonyms": {"alquiler":
  ["arrendamiento", "arrendar"], …}}`. Read from the database directory; if it
  is absent there but present next to `boe_legal.py`, it is copied next to the
  database so it can be edited there; if absent everywhere the lexicon is
  empty (stemming and OR relaxation still apply). Malformed files are ignored
  with a log warning. Changes apply on the next search.
- Output: one header line per hit, article text, and one source line per norm.

```
**Código Civil (CC) · Art 231** (TÍTULO IV › CAPÍTULO I) — vigente · act. 2026-09-07
<article text>

---
BOE-A-1889-4763 · https://www.boe.es/buscar/act.php?id=BOE-A-1889-4763
```

- Output budget: `limit` default 3; each article clipped to
  `ARTICLE_MAX_CHARS = 2000` with its own `Size: X of Y (truncated)` marker;
  total output capped by `max_chars` (default 8000, ceiling
  `MAX_OUTPUT_CHARS = 32768`; `0` or negative means the ceiling). When the
  total cap trims the body, the citation footer is preserved. No retry hints or
  `Next` cursors are emitted; pagination is opt-in via `offset` (see below).

### Offset pagination (`offset`)

`boe_search`, `boe_get_article` and `boe_get_toc` accept an opt-in `offset`
(default 0): an absolute character index into the **content body** — the full
article text, the TOC headings text, or the rendered search body — not into
the rendered result. The header (citation/TOC line) is repeated on every page
and the search citations footer is kept on every page; neither belongs to the
offset space. `max_chars` bounds the whole rendered result.

- `offset == 0` (or a missing/blank/non-numeric/negative/`bool` value, which
  normalizes to 0) is the normal first page and emits no `Offset`/`EOF`
  fields. When its body is cut, the leading `Size: X of Y (truncated)` marker
  counts **content** characters, so `X` is directly the next `offset`.
- With `offset > 0` the output starts with `Offset: N` and
  `Size: X of Y (truncated)` (or `Total: Y` when the window is empty), plus
  `EOF: true` on the window that reaches the end, and `EOF: false` when a
  tiny budget leaves no room for content. There is deliberately no `Next`
  cursor: the caller continues by adding the delivered `X` to the current
  offset. An offset at or past the end returns an empty body with `EOF: true`,
  not an error.
- `boe_get_article` returns the full article text up to `max_chars` (no 2000
  character clip; that clip applies to search hits only) and pages it with
  `offset`. `boe_get_toc` pages the headings body. `boe_search` pages the
  rendered multi-hit body; per-hit article text is still clipped to 2000
  characters, and `boe_get_article` reads the full text of one hit.

### `boe_get_article(norm, article, max_chars=None, offset=0)`

Article identifier as shown after `·` in `boe_search` results (e.g. `460`,
`artículo veintidós`), block id (`a12`) or provision title. Derogated articles
are returned marked `[derogado]`. An unindexed BOE id (or a title/name
resolved via the listing query, §3.1) is checked as in force on demand. For an
unindexed id, the lightweight path (`/metadatos` + `/texto/indice` +
`/texto/bloque/{bloque}`, falling back to `/id/{id}`) avoids downloading the
full norm *(planned, iteration 10)*; cached full norms are reused.

### `boe_get_toc(norm, max_chars=None, offset=0)`

Table of contents: headings with their precepto counts, no article text and no
individual article titles. An unindexed BOE id is fetched on demand from
`/id/{id}`, checked as in force, and cached in memory. The flat `texto/indice`
is not enough to rebuild the hierarchy, so the full bundle is still used; a
title/name can be resolved via the listing query (§3.1).

### `boe_search_norms(query)`

Local search over the 27-norm catalogue (abbreviation, name, title, rango).
Empty query lists all norms. When a non-empty query has no local hits, up to 5
remote title matches are added under the header `Norms matching '<query>'
(BOE listing, not indexed):`; a listing failure is logged and degrades to
the local no-match message.

### `boe_refresh_index()`

Metadata check described in §5. Returns a one-line summary. Returns a
deployment error if the database is missing.

### Valves

| Valve | Level | Default | Precedence |
|---|---|---|---|
| `max_chars` | admin + user | `8000` / user `None` (inherit) | method argument > user > admin > default |
| `refresh_ttl_hours` | admin | `0` | admin |
| `verbose` | admin | `true` | admin |
| `timeout_ms` | admin | `15000` | admin |

`verbose` gates the status events (`status` type) emitted during `boe_search`,
`boe_get_article` and `boe_refresh_index`. Events are UI-only.

## 7. Memory and resource rules

| Rule | Rationale |
|---|---|
| Downloads are parsed in memory with `ET.iterparse(io.BytesIO(raw))` and `elem.clear()` per block | Peak memory of a few MB per norm |
| Per-instance LRU cache only for full norms fetched on demand (shared by `boe_search`, `boe_get_article`, `boe_get_toc`): `OrderedDict`, max `REMOTE_CACHE_MAX_ENTRIES = 8` and `REMOTE_CACHE_MAX_BYTES = 8 MiB` estimated; entries over budget are not stored and evicted entries are removed | Bounded memory; no module-level cache; instances remain collectable |
| Lightweight article path parses `/metadatos`, the flat `/texto/indice` and one block; it does not populate the full-norm cache. Listing discovery responses are bounded (`limit` ≤ 5) and parsed in memory *(planned, iteration 10)* | Keeps discovery and single-article reads small; full-norm cache stays bounded |
| `LIMIT k` on FTS queries; output capped by `max_chars` | Bounded per-call allocations |
| `httpx.AsyncClient` created per operation with `async with` | No pooled sessions retained |
| SQLite connection opened per operation; `cache_size=-8000`, `temp_store=MEMORY`, `mmap_size=0` | No retained connections or mmap |
| No threads, executors, timers or `atexit` handlers | Nothing outlives the call or pins the instance |
| Updates in one transaction; no temporary files | Two files on disk: `boe_index.db`, `boe_synonyms.json` |

Reference values: CC parse 0.05 s, index build 17 ms, FTS query < 1 ms;
index size ≈ 1.7 MB per norm, ≈ 18 MB for the 27-norm database; remote cache
budget ≤ 8 MiB per tool instance.

## 8. Error model

- All failures are returned as plain-text `Error: …` results. No
  `chat:message:error` events.
- Unknown norm: no-match error
  `Error: no norm in force matches '<input>'. Use boe_search_norms to find
  indexed norms, or pass a BOE id (BOE-A-YYYY-NNNNN).` and ambiguous error
  `Error: ambiguous norm '<input>'; candidates: <up to 3 id — title>`.
  Accepted forms: abbreviations, display names/titles and BOE ids (unindexed
  BOE ids are fetched on demand by `boe_search`, `boe_get_article` and
  `boe_get_toc`; titles/names are resolved via the listing query, §3.1;
  `boe_search_norms` lists the indexed ones).
- Listing query failure or unexpected HTTP status:
  `Error: could not resolve norm '<input>': <cause>` including the status;
  resolved id failures reuse `Error: could not fetch BOE id '…': <cause>` and
  the not-in-force message. Unknown `query` fields are prevented by building
  only allowlisted fields (the API returns HTTP 500 for them).
- More than 4 unindexed BOE ids in one `boe_search` filter:
  `Error: boe_search can fetch at most 4 unindexed BOE ids per call; narrow the norms filter.`
- On-demand fetch failure: `Error: could not fetch BOE id '…': <cause>`.
- On-demand BOE id not consolidated or not in force:
  `Error: BOE id '…' is not consolidated and in force (<flags>).`
- Unknown article: message naming the norm and the article, with sample
  identifiers from that norm and a pointer to `boe_search`.
- Norm removed from the index (no longer in force): `Error: <norm> is no longer
  in force`.
- Missing index file: `Error: BOE index not found at <path>; build it at
  deployment time with build_index.py` (no network request).
- Damaged index file: SQLite error as plain text; fixed by re-running
  `build_index.py`.
- Refresh failures do not remove data; they are counted in the summary.
- A `boe_search_norms` listing fallback failure is logged and degrades to
  `No norms matched that topic.`
- Missing FTS5: transparent BM25 fallback.

## 9. Testing

Offline suite (`pytest tools/boe_legal/test/`), HTTP via `httpx.MockTransport`.

- Parsing: metadata, in-force predicate, latest version, vacatio legis,
  derogated articles, hierarchy, headings excluded from FTS.
- Search: FTS5 and BM25 fallback, ranking, accents/prefixes, relaxation,
  stemming, synonym lexicon, `norms` filter, multi-query dedupe, token budget,
  `Size` markers, citation footer preservation.
- Storage: schema, idempotent replace, FTS integrity, FTS5 fallback, no files
  beyond `boe_index.db` and `boe_synonyms.json`.
- Lifecycle: 1000 warm searches and 20 refresh cycles with stable memory
  (`tracemalloc`), 50 `Tools` instances collected (subprocess), single-flight
  refresh, corrupt index handling, missing index errors without network.
- On-demand fallback: unindexed BOE id lookup in `boe_search`, `boe_get_article`
  and `boe_get_toc`, single `/id/{id}` request per norm (cached across calls),
  no DB mutation, `boe_search` without unindexed ids never fetches, in-memory
  block search parity with the indexed BM25 path, cap of 4 remote ids per
  search, LRU/entry/byte eviction, clear fetch and not-in-force errors,
  `httpx.MockTransport` only.
- Norm discovery: percent-encoded listing query shape, allowlisted
  fields, `limit=5`, four-condition in-force predicate, unique/exact/ambiguous/
  no-match resolution, `/metadatos` revalidation, listing 400/404/500 errors,
  no fetch when the local index resolves the norm, `boe_search_norms` remote
  title fallback.
- Lightweight remote article (planned): `/metadatos` + `/texto/indice` +
  `/texto/bloque/{bloque}` request sequence, article mapping via index ids or
  titles, latest version parsing, bundle fallback when unmappable, no cache
  write on the light path, cache reuse when the full norm is cached.
- Pagination: offset normalization, absolute windows, `Offset`/`Size`/`EOF`
  markers without `Next`, offset past end, no-progress `EOF: false`, pages
  reconstructing the full content, content-based first-page `Size` marker,
  header/footer preserved on every page, and offsets through
  `boe_search`/`boe_get_article`/`boe_get_toc` (indexed and on demand).
- Corpus file: 27 unique entries, required fields, duplicates and malformed
  entries rejected; the runtime module contains no BOE identifiers or corpus
  constant.
- Deployment: `build_index.py` builds 27 norms from 27 requests, skips norms
  not in force, removes the file on failure, preserves local synonym edits, and
  `--refresh` updates only changed norms.
- Open WebUI contract: source `exec()` without `__file__`, `CACHE_DIR`
  resolution, valve schemas, async methods with injected parameters, declared
  third-party imports only (`httpx`, bundled `pydantic`, guarded `open_webui`).
- Docstrings: every public method documents exactly its non-injected
  parameters on single lines.

Live suite (skipped unless `BOE_LIVE=1`): 3 requests total (CE metadatos, CE
block `a12`, CE full text), no loops or retries. The listing query and the
CE block request of the lightweight article path may be added when that path
is implemented.

## 10. References

- `README.md` — usage, deployment, freshness, configuration.
- `PLAN.md` — implementation record and conventions.
- AEBOE API for consolidated legislation:
  `https://www.boe.es/datosabiertos/documentos/APIconsolidada.pdf`.
- `tools/smart_fetch_url/DESIGN.md` — cache directory and truncation marker
  conventions.
- `tools/owui_meta/PLAN.md` — Open WebUI tool conventions (frontmatter, reST
  docstrings, error handling).
