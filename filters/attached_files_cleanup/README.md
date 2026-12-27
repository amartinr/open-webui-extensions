# Attached Files Cleanup Filter

Open WebUI **request filter** (`id: attached_files_cleanup`) that collapses and
deduplicates `<attached_files>` blocks **within each user message** (one
message = one turn), keeping historical messages byte-stable for prefix
caching.

Extracted from the `agent_loop_guard` pipe (v3.0.0); the pipe no longer
contains the cleanup implementation.

## How it runs

- **Hook**: `request` — runs on every provider call (initial request and every
  tool-call continuation), before `normalize_messages_for_model()` and before
  the pipe.
- **Global always-on**: no `toggle` / user chip. Install as a global active
  filter (`is_global = true`, `is_active = true`).
- **Gate**: requires `__model__["pipe"]` (true for direct sub-pipe selections
  and Workspace wrappers) and resolves the effective model id as
  `__model__["info"]["base_model_id"] or body["model"]`. `model_pattern`
  (default `agent_loop_guard`) is a secondary case-insensitive substring match
  against that resolved id. `body["model"]` alone is never used for the gate
  (at the request hook it can still be the Workspace UUID).
- **Default priority**: `10` (runs first: cleanup → reasoning replay → tool
  guard).
- **Fail-open**: any error is logged (rate-limited warning) and the body is
  returned unchanged. A raising request filter would otherwise fail the whole
  request.

## Valves (admin)

| Valve | Default | Description |
|---|---|---|
| `priority` | `10` | Request-hook execution order (lower runs first). |
| `model_pattern` | `agent_loop_guard` | Secondary case-insensitive substring matched against the resolved model id. Empty matches every pipe model. |
| `ATTACHED_FILES_CLEANUP` | `True` | Enable/disable the cleanup. `False` forwards payloads unchanged. |

## Semantics

- Dedup scope is **per user message** (per turn), never across messages: a
  file deliberately re-uploaded later keeps its own block.
- Dedup keys, in order: image file **UUID**, then **content hash**
  (`meta["file_hash"]` via `Files.get_file_by_id`, best-effort). Non-image
  tags (PDFs, documents) are never deduplicated or rewritten.
- Image tags are normalized to `type="image"`, `id="{uuid}"` and an absolute
  `/api/v1/files/{uuid}/content` URL (`Config.get("webui.url")`, falling back
  to `__request__.base_url`).
- Multiple blocks in one message collapse into one; historical blocks stay
  byte-stable between turns (deterministic, idempotent, cache-safe).

## Installation / migration

1. Install the filter as a global active filter (`is_global = true`,
   `is_active = true`).
2. Copy the old pipe valve `ATTACHED_FILES_CLEANUP` (and the intended
   `priority`/`model_pattern`) to the filter's admin valves.
3. The pipe no longer performs cleanup, so there is no double-run.

## Tests

```bash
OWUI_BACKEND=/work/open-webui/backend python3 -m pytest \
  filters/attached_files_cleanup/tests/ -q
```

Covers parsing, dedup keys, normalization, content-hash backstop, cache
byte-stability, request-hook gating (direct submodel + Workspace wrapper),
valve disable, and fail-open behavior.
