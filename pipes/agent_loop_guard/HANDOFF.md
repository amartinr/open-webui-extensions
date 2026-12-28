# Handoff: agent_loop_guard refactoring (branch `refactor/agent_loop_guard`)

**Repo**: `/work` (`amartinr/open-webui-extensions`)
**Branch**: `refactor/agent_loop_guard` (pushed to origin)
**Plan (source of truth)**: [`PLAN.md`](./PLAN.md) — read it in full before touching code.
**Baseline**: Open WebUI **0.13.5** (cloned at `/work/open-webui`, git-ignored), pipe **v2.17.10**.

## Current state

- `master` is untouched at `1dc1a1e` (local; check ahead/behind before any master work).
- `refactor/agent_loop_guard` = `master` merged in (`5fc8ed2`) + plan commits:
  - `186cb7d` align plan with v2.17.10 / OWUI 0.13.5
  - `1a7fb43` responsibility extraction map
  - `58b0aff` force-terminate must be admin-only / default off
  - `eabfd65` default filter priorities 10/20/30
  - `c2d9a7e` hook lifecycle, filter contract, cut-over checklist, out-of-scope
  - (this handoff commit)
- No production code has been extracted yet; only documentation/plan changes exist.
- Baseline tests: `OWUI_BACKEND=/work/open-webui/backend /work/.venv/bin/python -m pytest pipes/agent_loop_guard/tests/ -q` → **109 passed**. Without `OWUI_BACKEND`, `test_reasoning_replay_ab.py` fails collection.

## Goal / agreed architecture

Reduce the pipe to **Manifold + Transport** by extracting the other responsibilities into self-contained `request` filters:

| Priority | Filter id | Destination | Owns | `model_pattern` (secondary) |
|---:|---|---|---|---|
| 10 | `attached_files_cleanup` | `filters/attached_files_cleanup/attached_files_cleanup.py` | `<attached_files>` dedup/normalize (UUID + content hash), base URL, `Files` DB | `agent_loop_guard` |
| 20 | `deepseek_reasoning_replay` | `filters/deepseek_reasoning/deepseek_reasoning_replay.py` | `reasoning_content` forcing, replay monkey-patch, evidence-based watchdog, reasoning diagnostics | `deepseek` |
| 30 | `tool_call_guard` | `filters/tool_call_guard/tool_call_guard.py` | loop/runaway analysis, last tool-result replacement, notifications/status, `TOOL_BLOCKLIST`, `UserValves`/effective limits, constraint watchdog, system-prompt budget tokens | `agent_loop_guard` |

The pipe keeps model discovery (`pipes()`), gateway headers/auth, `httpx` pool, `_stream()` SSE filtering, `_call()` and errors/outbound `DEBUG_LOG`. No `stream`/`outlet` transformations are planned; RAG filters are out of scope.

**Priority order adjudication**: `cleanup (10) → reasoning replay (20) → tool guard (30)`. Transformations are functionally independent; priorities are for determinism and mirror the pipe's late-stage order.

## Mandatory constraints (from PLAN.md)

- **Single-file Open WebUI functions**: each function is stored as one `content` string and executed with `exec(content, ...)` (`open-webui/backend/open_webui/utils/plugin.py:259-303`). Sibling `.py` imports do not work; every filter must be self-contained and helpers duplicated locally.
- **Hook `request`**: runs on every provider call (initial, approval/resume, every tool continuation), always before the pipe. It sees the body **before** `normalize_messages_for_model()` (empty-block strip + system-message merge). Signals: `__request__`, `__user__` (with the filter's own `UserValves`), `__event_emitter__`, `__metadata__`, `__model__`.
- **Global active + `__model__` gate (not `body["model"]`)**: the raw manifold submodel dicts have no `info.meta.filterIds`; a Workspace model wrapping a submodel DOES carry `meta.filterIds`, but direct submodel selections do not. Filters must be global active (`is_global=True`) and gate on the runtime model dict: require `__model__.get("pipe")` and resolve the effective id via `__model__.get("info", {}).get("base_model_id") or body.get("model")`. At the `request` hook `body["model"]` is still the Workspace UUID (`base_model_id` is substituted later in `functions.py:265-266`), so never match on it alone. `model_pattern` is only a secondary discriminator against the resolved id.
- **Fail-open**: a raising `request` filter fails the whole request (`utils/filter.py`). Keep try/except returning the original body. For `tool_call_guard` this is a semantic change (the current pipe guard is NOT fail-open): emit a critical rate-limited warning and document that the guard degrades to open on error.
- **Always-on**: no `toggle`/user chip for the extracted filters. Own `Filter.Valves` (admin), own `DEBUG_LOG` where needed; `Filter.UserValves` only for guard limits (`0 = defer`).
- **Deterministic/cache-safe**: same input/valves → byte-identical body; no timestamps/random IDs; don't rewrite history beyond owned fields.
- **Guard marker is per-call only (0.13.5)**: `process_messages_with_output` shallow-copies tool messages (`dict(message)`, `middleware.py:2062`), so `GUARD_MARKER` does NOT persist into the next iteration's history. The guard still re-fires on repeated calls; the `guarded_ids` grace period does not apply. Correct `DESIGN.md` §6.2/README and re-validate re-fire in live integration.
- **Tests migrate with each component**:
  - `test_attached_files_cleanup.py` → cleanup filter tests
  - `test_reasoning_forcing.py`, `test_reasoning_replay_ab.py`, `test_replay_watchdog.py` → reasoning filter tests
  - `test_valve_resolution.py`, `test_budget_templating.py` → guard filter tests
- **Existing non-RAG filters** (for context): `deepseek_thinking_default_off` (inlet, priority 0, always-on), `deepseek_reasoning_effort_filter` (inlet, priority 1, toggle, UserValves), `image_to_file_storage` (inlet, priority 0), `payload_inspector` (inlet/request/outlet passthrough, priority 999, `tap_point`). Inlet runs once per turn before all `request` filters; it does NOT rerun on tool-call continuations.

## Key lifecycle facts

- Petición: history rebuild → inlet filters (once/turn) → tool schema/features → `request` filters (every provider call) → normalize → pipe.
- En streaming: gateway SSE → `pipe._stream()` → Open WebUI parses chunks → `stream` filters (none in repo today) → tool loop: execute tools → rebuild messages → `request` filters again → normalize → pipe (repeat until final/limit/final_answer_payload). `inlet` does not rerun; approval/resume also runs `request` (`middleware.py:3327`).
- Al final del turno: `outlet` filters run once (only `payload_inspector` passthrough today).

## Force-terminate (future, NOT implemented)

- Must be an **admin-only valve** in `Filter.Valves`, never `UserValves`, default **False** (preserve soft result-replacement behavior).
- If enabled: guard filter marks the returned body; pipe strips the marker and returns the guard message string directly without calling the gateway. Only that minimal pipe-side escape hatch is pipe-bound.
- Prefix cache: does not invalidate already-sent prefixes; it only skips the extra LLM call (no cache warming of the pending tool batch). Keep canned message deterministic and do not mutate prior history.

## Next steps

1. Implement extraction in order: `attached_files_cleanup` → `deepseek_reasoning_replay` → `tool_call_guard` (include budget templating + valve resolution in guard). Create each filter with README + tests alongside (follow Filter contract in PLAN.md). Verify behavior against pre-normalize `form_data`.
2. Do NOT leave duplicate behavior in steady state: cut-over is one release — deploy filters, configure them global active (`is_global=True`) + priorities 10/20/30, verify the `__model__["pipe"]`/`base_model_id` gate for both direct submodel selections and Workspace wrappers, migrate admin valves and per-user `UserValves` from pipe id to filter ids, then remove legacy code from `agent_loop_guard.py` atomically.
3. Update docs: `pipes/agent_loop_guard/README.md` (the "Why a Pipe instead of a Filter?" table/claims are outdated re: `request` hook) and `DESIGN.md` §6.2 (the "message dicts are shared across iterations" claim is false in 0.13.5 — tool messages are shallow-copied), `PLAN.md` status, probes.
4. Verify:
   - `OWUI_BACKEND=/work/open-webui/backend /work/.venv/bin/python -m pytest filters/ pipes/agent_loop_guard/tests/ -q`
   - live integration: streaming + non-streaming, tool-call continuations, thinking enabled/disabled, loop/runaway + notifications, blocklist, budget tokens, cleanup byte-stability.
   - model matching: confirm filters fire for BOTH a direct `agent_loop_guard.<model>` selection and a Workspace-wrapped model; confirm the guard re-fires on repeated calls in 0.13.5 (no marker persistence).
5. Commit on `refactor/agent_loop_guard`; push to origin. User communicates in Spanish; final replies should be concise Spanish.

## Useful references

- `pipes/agent_loop_guard/PLAN.md` (full plan)
- `pipes/agent_loop_guard/COMPATIBILITY.md` (OWUI 0.13.5 audit)
- `pipes/agent_loop_guard/RISKS.md` (ALG-R01..R08)
- Open WebUI source in `/work/open-webui` (tag `v0.13.5`): `utils/middleware.py`, `utils/filter.py`, `utils/plugin.py`, `functions.py`
