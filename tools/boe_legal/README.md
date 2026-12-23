# BOE Legal — Spanish legislation in force

Open WebUI tool for querying Spanish basic legislation in force from the
consolidated texts published by the Agencia Estatal Boletín Oficial del Estado
(AEBOE).

Version 1.7.0. Design: [DESIGN.md](./DESIGN.md). Implementation record:
[PLAN.md](./PLAN.md).

## Function

- Returns the text of the relevant articles with their citation; never the full
  law.
- Indexes only norms in force and consolidated (`vigencia_agotada=N`,
  `estatus_derogacion=N`, `estatus_anulacion=N`,
  `estado_consolidacion=3 Finalizado`). No historical versions.
- Answers from a local per-article SQLite index (FTS5, BM25 fallback); one call
  resolves one or more queries.
- `boe_search` (when `norms` names it), `boe_get_article` and `boe_get_toc`
  can also fetch an unindexed BOE id on demand from the BOE open-data API,
  validated as consolidated and in force, and cached in memory with LRU
  eviction (no disk writes). An unindexed norm can also be named by title:
  one listing query with the four-condition in-force predicate resolves it to
  a BOE id (confirmed with `/metadatos`) before the on-demand fetch.
- Opt-in `offset` pagination (`Offset`/`Size`/`EOF` markers, no `Next`
  cursor) reads long articles, tables of contents and truncated search
  results in character windows.
- No background activity; two files on disk (`boe_index.db`,
  `boe_synonyms.json`).

## Corpus (27 norms)

| Group | Norms |
|---|---|
| Constitutional / rights | Constitución Española; LO 3/2007; LO 1/2004; Ley 15/2022; LO 3/2018 (LOPDGDD); LO 4/2000 |
| Civil | Código Civil; Ley 29/1994 (LAU); Ley 49/1960 (LPH); TRLPI; TRLGDCU |
| Criminal | Código Penal |
| Commercial / corporate | Código de Comercio; LSC; TRLC |
| Administrative / tax | LPAC 39/2015; LRJSP 40/2015; LCSP 9/2017; Ley 7/1985 (LRBRL); Ley 58/2003 (LGT) |
| Cadastre | TRLCI (RDL 1/2004); RCI (RD 417/2006) |
| Labour / social security | Estatuto de los Trabajadores; LGSS; Ley 31/1995 (LPRL); Ley 20/2007 (LETA) |
| Digital | Ley 34/2002 (LSSI) |

The corpus is defined in `boe_corpus.json` (deployment input for
`build_index.py`: abbreviation, BOE id and short display name per norm); the
index stores it and the runtime tool has no hardcoded list. Excluded: foral
civil law, procedural law (LEC, LECrim, LOPJ, LJCA, LRJS, mediation, LOTC),
Código Penal Militar, criminal liability of minors. Identifiers:
[DESIGN.md](./DESIGN.md) §3.

## Methods

```
boe_search(query=None, queries=None, norms=None, limit=3, max_chars=None, offset=0)
boe_get_article(norm, article, max_chars=None, offset=0)
boe_get_toc(norm, max_chars=None, offset=0)
boe_search_norms(query)
boe_refresh_index()
```

- `boe_search` — up to `limit` articles with their text, from the local index;
  unindexed BOE ids or titles/names in `norms` are resolved and fetched on
  demand (max 4 per call) and searched in memory with the same matching rules. `queries` resolves several
  queries in one call with deduplicated hits. Strict all-terms matching is
  followed by a relaxed OR search (non-stopword terms, Spanish stemmer, synonym
  lexicon, coverage re-ranking) when strict results are insufficient. `offset`
  pages through the rendered result body.
- `boe_get_article` — one article by the identifier shown after `·` in
  `boe_search` (e.g. `460`, `artículo veintidós`), block id (`a12`) or provision
  title. An unindexed BOE id or norm title/name is resolved on demand and read
  from a single block when possible (full bundle fallback). `offset` pages
  through the article text.
- `boe_get_toc` — chapter/title headings with article counts, without text; it
  does not list article titles (use `boe_search` to find an article identifier).
  An unindexed BOE id or norm title/name is resolved and fetched on demand.
  `offset` pages through the headings.
- `boe_search_norms` — local catalogue search (abbreviation, name, title, rango);
  empty query lists all norms. If a non-empty query has no local hits, up to 5
  BOE listing title matches are added, marked as not indexed.
- `boe_refresh_index` — metadata check; re-indexes changed norms and drops norms no
  longer in force.

### Unindexed norms

`boe_search` (when `norms` contains the id or name, up to 4 ids per call),
`boe_get_article` and `boe_get_toc` accept a BOE id that is not in the local
index, or a norm title/name that does not resolve locally. For a title/name,
one bounded listing query (`limit=5`, full four-condition in-force predicate)
resolves the BOE id, which is then validated with `/metadatos`; ambiguous or
unknown names return plain `Error: …` text with up to 3 candidates. The
resolved id is verified against the in-force predicate and returned in the
same output format. `boe_search` and `boe_get_toc` request `/id/{id}` (the
full norm), rank/build in memory as needed, and keep fetched norms in a
per-instance in-memory LRU cache (max 8 entries and 8 MiB estimated; entries
over the byte budget are not cached). `boe_get_article` for an unindexed id
uses a lighter path when the full norm is not cached: `/metadatos` (in-force
check), `/texto/indice` (map the article to its block id and derive hierarchy)
and `/texto/bloque/{bloque}` (single block), falling back to `/id/{id}` when
the article cannot be mapped; the light path does not write the full-norm
cache. Nothing is written to `boe_index.db`. Searches whose `norms` filter
resolves locally stay local and never fetch. Fetch, parse, not-in-force and
not-consolidated failures return plain `Error: …` text.

### Output

```
**Código Civil (CC) · Art 231** (TÍTULO IV › CAPÍTULO I) — vigente · act. 2026-09-07
Artículo 231.
...

---
BOE-A-1889-4763 · https://www.boe.es/buscar/act.php?id=BOE-A-1889-4763
```

Budget: `limit` defaults to 3; in `boe_search` each hit is clipped at 2 000
characters with a `Size: X of Y (truncated)` marker; total output is capped by
`max_chars` (8 000 default, 32 768 ceiling). The citation footer is preserved
when the body is trimmed. No retry hints or `Next` cursors.

### Offset pagination

Pagination is opt-in. When a result is cut, pass the delivered count from the
first number of `Size: X of Y (truncated)` as `offset` to read the next window;
`X` counts characters of the content body (article text, TOC headings or
rendered search body), not of the header/markers/footer. With a non-zero
`offset` the output starts with `Offset: N` and `Size: X of Y (truncated)` (or
`Total: Y` when the window is empty), `EOF: true` marks the last window and
there is deliberately no `Next` cursor. An offset at or past the end returns an
empty body with `EOF: true`, not an error. `offset=0` (or an invalid/negative
value) is the normal first page and emits no `Offset`/`EOF` fields. Headers are
repeated on every page and the search citation footer is kept on every page;
the offset space excludes both.

## Deployment

The tool does not create the database. It requires `boe_index.db` in
`<DATA_DIR>/cache/tools/<tool_id>/` (`<tool_id>` defaults to `boe_legal`); if
the file is missing, lookups return
`Error: BOE index not found at <path>; build it at deployment time with build_index.py`.

Build the index once at deployment time:

```bash
# inside the Open WebUI container, or any host with Python 3 and httpx
# (boe_corpus.json must sit next to build_index.py)
python build_index.py --dest /app/backend/data/cache/tools/<tool_id>
```

`build_index.py` reads the norm list from `boe_corpus.json` (next to the
script), writes `boe_index.db`, seeds `boe_synonyms.json` if absent (local
edits are preserved), and prints `built 27 norms (27 in force)`. Build takes
~4 s and performs 27 requests (one per norm). Re-running it rebuilds the
database from scratch; run it again after editing `boe_corpus.json` or to
replace a damaged file. A database built with a different schema version must
also be rebuilt.

`boe_legal.py` is located automatically. Search order: `--module <path>`, the
directory of `build_index.py`, `--dest`, the current directory, and the Open
WebUI tool cache (`<DATA_DIR>/cache/tools/boe_legal/boe_legal.py`, then
`<DATA_DIR>/cache/tools/*/boe_legal.py`; `DATA_DIR` from the environment, from
`open_webui.config` when importable, or `/app/backend/data`). With the standard
deployment layout, `build_index.py` and `boe_corpus.json` may live outside the
cache directory and still find the installed `boe_legal.py`:

```bash
python /opt/boe_legal/build_index.py --dest /app/backend/data/cache/tools/boe_legal
```

If the build host has no access to the BOE, build elsewhere and copy
`boe_index.db` and `boe_synonyms.json` into
`<DATA_DIR>/cache/tools/<tool_id>/`.

## Index freshness

The index is a snapshot of AEBOE consolidated texts; updates are on demand.
Each hit header shows the snapshot date (`vigente · act. YYYY-MM-DD`).

- `boe_refresh_index()` — 27 `/metadatos` requests (~21 kB, ~2 s); re-indexes norms
  whose `fecha_actualizacion` or in-force state changed and drops norms no
  longer in force. Returns `Checked 27 norms, N updated, M dropped, K unchanged.`
- `refresh_ttl_hours` valve (admin, default `0` = off) — when enabled, the first
  lookup after the TTL runs the same check inline.
- CLI, cron-friendly (database stays in place, ~2 s):
  ```bash
  python build_index.py --dest /app/backend/data/cache/tools/<tool_id> --refresh
  ```

## Install in Open WebUI

1. Workspace → Tools → +, paste `boe_legal.py`, save. Open WebUI reads the
   frontmatter (`title`, `id`, `description`, `version`, `requirements`) and
   installs `httpx`.
2. Build the index with the deployment step above.
3. Enable the tool in Workspace → Models → Edit → Tools, or per chat.
4. Optional: edit `boe_synonyms.json` next to the database to extend the
   synonym lexicon (`alquiler` → `arrendamiento`, `sueldo` → `salario`, …).
   Without the file, stemming and OR relaxation still apply.

Verification query with the tool enabled:

> "¿Qué dice el Código Civil sobre el usufructo de bienes fungibles?"

Expected: one `boe_search` call returning arts. 337, 1545 and 482 CC with citation
`BOE-A-1889-4763`.

## Configuration

| Valve | Level | Default | Description |
|---|---|---|---|
| `max_chars` | admin + user | `8000` / `None` | Output cap (ceiling 32 768; `0` via argument = ceiling) |
| `refresh_ttl_hours` | admin | `0` | `0` = refresh only on `boe_refresh_index()` / `build_index.py --refresh`; > 0 = inline check after TTL |
| `verbose` | admin | `true` | Status events in the UI (not visible to the model) |
| `timeout_ms` | admin | `15000` | HTTP timeout for BOE requests |

Precedence: method argument > user valve > admin valve > default.
`UserValves` exposes only `max_chars`.

## Requirements

`httpx` (installed by Open WebUI from the tool frontmatter). `sqlite3`,
`xml.etree` and `json` are standard library. Without FTS5 in the instance's
SQLite, search uses a pure-Python BM25 fallback.

## Data source

- AEBOE open data, consolidated legislation API:
  `https://www.boe.es/datosabiertos/api/legislacion-consolidada`; requests use
  `Accept: application/xml` (XML is mandatory for full text and blocks; the
  listing and some metadata endpoints also accept JSON), subject to the AEBOE
  reuse conditions.
- The catalog listing `/legislacion-consolidada` accepts a norm-level JSON
  `query` filter with the four in-force conditions (used to resolve unindexed
  titles/names, DESIGN §3.1); it returns norms, not articles or snippets.
- Corpus: `boe_corpus.json` next to `build_index.py` (build-time input; the
  runtime tool reads norms from the database).
- Index: `<DATA_DIR>/cache/tools/<tool_id>/boe_index.db`.
- Synonym lexicon: `<DATA_DIR>/cache/tools/<tool_id>/boe_synonyms.json`
  (`{"version": 1, "synonyms": {"alquiler": ["arrendamiento"]}}`), read on
  each relaxed search; changes apply without reindexing.
- The BOE HTML search page is not used: not an API, disallowed by `robots.txt`,
  and returns norms without per-article snippets; norm discovery relies on the
  open-data listing API instead (DESIGN §2.1, §3.1).

## Limitations

- Requires a pre-built index; a missing file returns a deployment error without
  network access.
- Returns norm text only; no jurisprudence, EU law or interpretation.
- Fixed corpus of 27 norms from `boe_corpus.json` for `boe_search`; no
  catalogue crawl.
- Unindexed norms can be consulted by BOE id or by exact/unique title/name
  (resolved through the BOE listing query), and only via the `norms` filter of
  `boe_search` or via `boe_get_article`/`boe_get_toc`; they require access to
  the BOE API at lookup time.

## License

MIT — see [LICENSE](./LICENSE).
