# BOE Legal — Spanish legislation in force

An Open WebUI tool for the model to **look up and search Spanish basic
legislation in force** using the consolidated legislation published by the
Agencia Estatal Boletín Oficial del Estado (AEBOE).

**Status:** 1.0.0 — see [PLAN.md](./PLAN.md) for the delivered iterations and
[DESIGN.md](./DESIGN.md) for the design and the verified BOE API facts.

## What it does

- Returns the **article** that answers the question, not the whole law: the
  model gets the text of the top-k matching articles with their citation.
- **Current law only**: the index is built from norms that are in force and
  consolidated (`vigencia_agotada=N`, no derogation, no annulment,
  `estado_consolidacion=3 Finalizado`). No history, no derogated norms, no
  `as_of`.
- **One call, local answers**: a per-article SQLite index (FTS5 + BM25) answers
  in under a millisecond without touching the network. `queries=[…]` answers
  several legal questions in a single call and deduplicates hits.
- **No background machinery**: no threads, no timers, no downloads left on
  disk, no memory caches. The database is the only file and it self-heals.

## Corpus (25 norms)

| Group | Norms |
|---|---|
| Constitutional / rights | Constitución Española; LO 3/2007 (igualdad); LO 1/2004 (violencia de género); Ley 15/2022 (igualdad de trato); LO 3/2018 (LOPDGDD); LO 4/2000 (extranjería) |
| Civil | Código Civil; Ley 29/1994 (LAU); Ley 49/1960 (LPH); TRLPI; TRLGDCU |
| Criminal | Código Penal |
| Commercial / corporate | Código de Comercio; LSC; TRLC |
| Administrative / tax | LPAC 39/2015; LRJSP 40/2015; LCSP 9/2017; Ley 7/1985 (LRBRL); Ley 58/2003 (LGT) |
| Labour / social security | Estatuto de los Trabajadores; LGSS; Ley 31/1995 (LPRL); Ley 20/2007 (LETA) |
| Digital | Ley 34/2002 (LSSI) |

Out of scope by decision: foral/regional civil law, procedural law (LEC,
LECrim, LOPJ, LJCA, LRJS, mediation), Código Penal Militar, minors' criminal
liability. The exact BOE identifiers are listed in [DESIGN.md](./DESIGN.md) §3.

## Methods

```
search(query=None, queries=None, normas=None, limit=3, max_chars=None)
get_article(norma, articulo, max_chars=None)
get_toc(norma)
search_norms(query)
refresh_index()
```

- `search` — top-k matching articles with their **text**. `normas` narrows
  to abbreviations (`["CC", "CP"]`); `queries` takes a list to answer several
  questions in one call (hits deduplicated). Strict all-terms matching comes
  first and relaxes to an OR over the non-stopword terms only when needed,
  expanded with a light Spanish stemmer and a legal synonym lexicon
  (`alquiler` → `arrendamiento`, …) and re-ranked by concept coverage, so
  natural-language questions do not come back empty. Expansion is internal: it
  never adds output tokens.
- `get_article` — one article by number (`12`) or block id (`a12`).
- `get_toc` — table of contents of a norm (títulos, capítulos, artículos),
  without text.
- `search_norms` — which of the 25 norms deals with a topic (local catalog
  search, no network).
- `refresh_index` — explicit freshness check against the BOE metadata
  (`fecha_actualizacion`); re-indexes only norms that changed and drops any
  that are no longer in force.

### Example result

```
**Código Civil (CC) · Art 231** (TÍTULO IV › CAPÍTULO I) — vigente · act. 2026-09-07
Artículo 231.
...

---
BOE-A-1889-4763 · https://www.boe.es/buscar/act.php?id=BOE-A-1889-4763
```

Token budget: `limit` defaults to 3, each article is clipped at 2 000
characters (with its own `Size: X of Y (truncated)` line) and the whole output
is capped by `max_chars` (8 000 by default; the citations footer is kept when
the body has to be trimmed). No retry hint or cursor is ever added.

## Deployment (required: build the index once)

The tool **never builds the database**: it presumes `boe_index.db` exists and
is consistent (the only runtime check is that the file is there; a missing one
returns `Error: BOE index not found …; build it at deployment time with
build_index.py`). Build it once at deployment time:

```bash
# inside the Open WebUI container (or any host with Python 3 + httpx)
python build_index.py --dest /app/backend/data/cache/tools/<tool_id>
```

`build_index.py` (next to the tool) writes `boe_index.db` and
`boe_synonyms.json` into `--dest` and prints `built 25 norms (25 in force)`.
`<tool_id>` is the folder Open WebUI uses for the tool under
`<DATA_DIR>/cache/tools/` (its `id`, by default `boe_legal`).

Alternative if the build host has no access to the BOE: build anywhere with the
script and copy the two files (`boe_index.db`, `boe_synonyms.json`) into
`<DATA_DIR>/cache/tools/<tool_id>/`. Running the script again rebuilds the
index from scratch (a locally edited `boe_synonyms.json` is never overwritten).

## Keeping the index fresh

The index is a snapshot of the AEBOE consolidated texts. Freshness is **on
demand** (the tool never runs background processes):

- **Every result carries its snapshot date**: each hit's header ends with
  `vigente · act. YYYY-MM-DD` (`fecha_actualizacion` of that norm).
- **`refresh_index()`** (agent-callable): 25 `/metadatos` requests (~21 kB, ~2 s),
  compares `fecha_actualizacion`; re-indexes only the norms that changed (one
  `/texto` fetch each) and drops any norm that is no longer in force. Returns
  `Checked 25 norms, N updated, M dropped, K unchanged.`
- **`refresh_ttl_hours` valve** (admin, default `0` = off): when enabled, the
  first lookup after the TTL runs that same check inline.
- **Cron-friendly incremental check** (keeps the database in place, ~2 s):
  ```bash
  python build_index.py --dest /app/backend/data/cache/tools/<tool_id> --refresh
  ```
  A full `build_index.py --dest …` (4 s) rebuilds from scratch — use it after
  editing the corpus in the code or to reset a damaged file.

## Install in Open WebUI

1. **Workspace → Tools → +** and paste `boe_legal.py` (the module is
   self-contained; Open WebUI parses its frontmatter for name/id/description
   and installs `httpx` automatically from `requirements`).
2. Save. Open WebUI creates `<DATA_DIR>/cache/tools/<tool_id>/` on first use.
3. Enable the tool for the model (**Workspace → Models → Edit → Tools**) or
   toggle it in the chat's tool selector.
4. Build the index with the deployment step above before using the tool from
   an agent. Keep `boe_synonyms.json` next to the database for synonym
   expansion (`alquiler → arrendamiento`, `sueldo → salario`, …); without it
   the stemmer and OR relaxation still work.

Quick agent check after wiring it up — ask:

> *"¿Qué dice el Código Civil sobre el usufructo de bienes fungibles?"*

The model should call `search` once and answer with `art. 482 CC` (plus the
related arts. 337 and 1545) citing `BOE-A-1889-4763`; the tool result carries
the text and the citation URL.

## Requirements

Installed automatically by Open WebUI on first load:

- `httpx` — async HTTP client for the BOE open-data API

Everything else (`sqlite3`, FTS5, `xml.etree`) is Python's standard library. If
the instance's SQLite lacks FTS5, a pure-Python BM25 fallback is used.

## Configuration

| Valve | Default | Purpose |
|---|---|---|
| `max_chars` | 8000 | Default output cap (hard ceiling 32768; `0` means the ceiling) |
| `refresh_ttl_hours` | 0 | `0` = check BOE metadata only on `refresh_index()`; >0 = inline check after the TTL |
| `verbose` | true | Progress status events (admin only) |
| `timeout_ms` | 15000 | HTTP timeout for BOE requests |

Per-user valves (chat session): `max_chars` only. Precedence:
method argument > user valve > admin valve > default.

## Data source

- AEBOE open data: consolidated legislation API
  (`https://www.boe.es/datosabiertos/api/legislacion-consolidada`), XML only
  (`Accept: application/xml`), with the AEBOE's reuse conditions.
- The per-article index lives in
  `<DATA_DIR>/cache/tools/<tool_id>/boe_index.db`; it is rebuilt automatically
  if missing.
- Next to it lives **`boe_synonyms.json`**, the editable synonym lexicon used
  by query relaxation (`{"version": 1, "synonyms": {"alquiler":
  ["arrendamiento"]}}`). It is seeded on first build and can be edited in
  place: changes apply on the next search, no reindex needed.
- The BOE's HTML search page is **not** used (not an API, disallowed by
  `robots.txt`, returns whole norms without snippets).

## Limitations

- **Requires the pre-built index** (`build_index.py`); if the file is missing,
  lookups return a deployment error without touching the network.
- The tool returns the **text** of the norms; it does not replace legal advice
  or case-law research (jurisprudence and EU law are out of scope).
- Only the 25 norms above are indexed; the corpus is a code constant, not a
  catalogue crawl.

## License

MIT — see [LICENSE](./LICENSE).
