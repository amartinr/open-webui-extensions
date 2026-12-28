# Refactoring Plan: Agent Loop Guard

**Project**: `amartinr/open-webui-extensions`
**File**: `pipes/agent_loop_guard/agent_loop_guard.py` (manifold pipe → LiteLLM gateway → DeepSeek, **v3.0.0**)
**Baseline**: Open WebUI **0.13.5** (validated in [`COMPATIBILITY.md`](./COMPATIBILITY.md); per-risk decisions in [`RISKS.md`](./RISKS.md))
**Status**: **REFACTOR COMPLETADO Y VALIDADO.** Extraction to the three
request filters is finished, the pipe is slimmed to Manifold + Transport
(v3.0.0), tests pass (**136 passed**) and the user validated the filters in
Open WebUI. The only pending item is the future hard **force-terminate**,
explicitly marked as **PENDIENTE** below.

### Implementation status

| Item | Status |
|---|---|
| `attached_files_cleanup` request filter | ✅ FINALIZADO (`filters/attached_files_cleanup/`) |
| `deepseek_reasoning_replay` request filter | ✅ FINALIZADO (`filters/deepseek_reasoning/deepseek_reasoning_replay.py`) |
| `tool_call_guard` request filter | ✅ FINALIZADO (`filters/tool_call_guard/tool_call_guard.py`) |
| Pipe slimmed to Manifold + Transport (v3.0.0) | ✅ FINALIZADO (`pipes/agent_loop_guard/agent_loop_guard.py`) |
| Legacy code + transitional flags removed from pipe | ✅ FINALIZADO |
| Tests migrated alongside filters (136 passed) | ✅ FINALIZADO |
| Documentation aligned | ✅ FINALIZADO |
| Live validation in Open WebUI | ✅ FINALIZADO |
| `force-terminate` (hard skip, admin-only, default False) | ⏳ **PENDIENTE** (no implementado) |

---

## Current state (single file, ~1,634 lines, 5 responsibilities)

| # | Responsibility | Nature |
|---|---|---|
| 1 | **Manifold** | Model discovery (`GET /models`) + cached model list |
| 2 | **Transport / proxy** | HTTP proxy to gateway: header/auth templates, connection pool, SSE streaming and `_stream()` filtering, `_call()`, error handling, outbound `DEBUG_LOG` |
| 3 | **Tool guard** | Detects tool-call loops/runaway, replaces the last tool result, UI notifications/status pill, `TOOL_BLOCKLIST`, per-user `UserValves` resolution, rate-limited constraint watchdog, and `{{MAX_TOOL_CALLS_PER_TURN}}` / `{{MAX_CONSECUTIVE_TOOL_CALLS}}` substitution in the system prompt |
| 4 | **DeepSeek Reasoning Chain Fix** | Forces `reasoning_content` on assistant messages; replays real reasoning text; owns the replay patch, its evidence-based watchdog and the reasoning `DEBUG_LOG` diagnostics |
| 5 | **Image cleanup** | Dedups/normalizes `<attached_files>` image tags per user message (UUID + content-hash), byte-stable across turns to preserve the prefix cache |

## Key architectural constraints (verified against Open WebUI 0.13.5)

- **Inlet filters run once per user turn, NOT on tool-call continuations** — `inlet` is invoked at `middleware.py:2426`; the tool loop reuses the processed `form_data` and rebuilds messages.
- **The filter `request` hook runs on *every* provider call**, including tool-call continuations: `middleware.py:3024` (initial request), `3327` (approval/resume), `6326`/`6538` (every continuation). It receives `body` and `__request__`, `__user__` (with the filter's own `UserValves`), `__event_emitter__`, `__metadata__`, `__model__`; its returned body is passed to the next filter and to the pipe.
- **`request` runs before `normalize_messages_for_model()`** (`middleware.py:3040`, `6340`: empty-block stripping and system-message merge). It sees the post-history-reconstruction, pre-normalize body — sufficient for these transformations, but tests must cover the pre-normalize shape.
- **Single-file deployment**: Open WebUI stores each function as one `content` string and executes it standalone (`utils/plugin.py:259-303`, `load_function_module_by_id`: `exec(content, module.__dict__)`). Sibling `.py` files are **not importable** from a deployed function; extracted filters must be self-contained, and shared helpers must be duplicated per function (or shipped as an external package via frontmatter `requirements`).
- **Filter scoping**: the raw manifold submodel dicts (`agent_loop_guard.<model>`) returned by `get_function_models` have no `info.meta.filterIds`, so filters cannot be attached to those dynamic entries directly. A **Workspace model wrapping a submodel DOES carry `meta.filterIds`**, but relying on that only covers Workspace-wrapped selections and leaves direct submodel selections unprotected. Extracted filters must therefore be **global active** (`is_global=True`) and gate themselves per request on the runtime model dict: `__model__.get("pipe")` is truthy for both direct submodels and Workspace wrappers, and `__model__.get("info", {}).get("base_model_id")` (or `body["model"]` for direct submodel selections) resolves the actual `agent_loop_guard.<model>` id. **Do NOT match on `body["model"]` alone**: at the `request` hook it is still the selected Workspace model UUID — `base_model_id` is only substituted later, inside `generate_function_chat_completion` (`functions.py:265-266`). A `model_pattern` valve is kept only as a secondary discriminator (e.g. `deepseek` vs other gateway models), matched against the resolved model id after the pipe gate.
- **Fail-open**: a `request` filter that raises propagates and fails the request (`utils/filter.py`). Extracted filters must keep the pipe's internal try/except fail-open behavior.

## Hook lifecycle (Open WebUI 0.13.5)

```
Petición del usuario (UI → POST /api/chat/completions)
│
├─ process_chat_payload()
│   1. Reconstrucción del historial (process_messages_with_output / get_reasoning_format),
│      system prompt, conversión de imágenes a base64
│   2. Pipeline inlet + filtros  ──►  HOOK inlet        (1 vez por turno; priority asc, empate por id)
│   3. Inyección de features/RAG/memoria y tool schema
│   4. Filtros                   ──►  HOOK request      (cada llamada al provider; priority asc)
│      · attached_files_cleanup           (10)
│      · deepseek_reasoning_replay        (20)
│      · tool_call_guard                  (30)
│      · payload_inspector                (999, si tap_point="request")
│   5. normalize_messages_for_model() + compaction
│
├─ chat_completion_handler → generate_chat_completion → dispatch
│   └─ Si el modelo es un pipe: generate_function_chat_completion → Pipe.pipe()
│        └─ Manifold + transporte httpx → gateway (SSE o JSON)
│             (en streaming, pipe._stream() filtra el SSE del gateway ANTES de OWUI)
│
└─ process_chat_response(response, ctx)
    ├─ RESPUESTA STREAMING: streaming_chat_response_handler
    │    · Por cada chunk/evento: HOOK stream (por chunk; hoy ninguno en el repo)
    │    · Acumulación de output, eventos UI, persistencia
    │    · Si hay tool_calls: ejecutar tools → reconstruir mensajes
    │        → HOOK request de nuevo (continuación, 6326/6538) → normalize
    │        → generate_chat_completion → Pipe.pipe()
    │        (el bucle se repite hasta respuesta final / límite / final_answer_payload;
    │         el hook inlet NO se repite; aprobaciones/resume pasan por request en 3327)
    ├─ RESPUESTA NO STREAMING: dict de respuesta → salida → sin stream por chunk
    └─ FIN DEL TURNO: outlet_filter_handler ──► HOOK outlet (1 vez)
         · payload_inspector (passthrough, 999)
         · persiste contenido modificado y emite chat:outlet
```

Filtros existentes relevantes (los de RAG quedan fuera de este plan):

| Filtro existente | Hook | Priority | Toggle / ámbito | Función |
|---|---|---:|---|---|
| `deepseek_thinking_default_off` | `inlet` | 0 | Siempre activo · global · `model_pattern: deepseek` | Fija `thinking: disabled` por defecto |
| `deepseek_reasoning_effort_filter` | `inlet` | 1 | Toggleable (chip) · global · `model_pattern: deepseek` · `UserValves` | Selecciona `reasoning_effort` y activa thinking si el usuario lo pide |
| `image_to_file_storage` | `inlet` | 0 | Siempre activo · sin `model_pattern` | Persiste imágenes como ficheros e inyecta `<attached_files>` del turno |
| `payload_inspector` | `inlet` + `request` + `outlet` (passthrough) | 999 | Debug · `tap_point` elige si vuelca en `inlet` o `request` | Inspección del payload; no transforma |

## Extraction map (responsibility → mechanism → destination)

| Responsibility | Current pieces | How it is extracted | Destination | Valves / notes |
|---|---|---|---|---|
| **Manifold** (model discovery) | `Pipe.pipes()`, `_models_cache` | **Not extracted** — pipe-only capability | `pipes/agent_loop_guard/agent_loop_guard.py` (`Pipe`) | `GATEWAY_BASE_URL`, auth header/value, custom headers; unchanged |
| **Transport / proxy** | `_build_gateway_headers()`, `httpx.AsyncClient` pool, `_stream()`, `_call()`, gateway error handling, outbound `DEBUG_LOG` | **Not extracted** — it is the provider/transport; SSE filtering stays in `_stream()` | `pipes/agent_loop_guard/agent_loop_guard.py` (`Pipe`) | Keeps `GATEWAY_*` valves + `DEBUG_LOG` for transport diagnostics |
| **Tool guard + budget templating + limits** | `_analyse()`, `_extract_user_valves()`, `_resolve_limit()`, `_effective_limits()`, `_apply_tool_blocklist()`, `_build_guard_message()`, message templates, `GUARD_MARKER`, `_resolve_budget_tokens_in_system_prompt()`, pipe-side block/notify/status/templating sections | **Extract the whole component** to a filter with `request` hook. It replaces the last tool result, mutates `body["tools"]`/`tool_choice`, emits notifications/status via `__event_emitter__`, resolves per-user limits, substitutes system-prompt tokens. If a hard `force-terminate` (skip the LLM call and return a string) is ever wanted, it must be an **admin-only valve** (in `Filter.Valves`, never `UserValves`) defaulting to **False**; the current guard is a soft result-replacement block and does **not** skip the call. | `filters/tool_call_guard/tool_call_guard.py` (id `tool_call_guard`) | Admin `Valves`: `MAX_TOOL_CALLS_PER_TURN`, `MAX_CONSECUTIVE_TOOL_CALLS`, `TOOL_BLOCKLIST`, `DEBUG_LOG`, `model_pattern` (secondary discriminator, default `agent_loop_guard`), `priority` (default `30`); future `force-terminate` admin valve default **False**. `UserValves`: both limits, `0 = defer`. Global always-on (no `toggle`); gate on `__model__["pipe"]` + resolved `base_model_id`; fail-open with a critical rate-limited warning |
| **DeepSeek Reasoning Chain Fix** | `_install_reasoning_replay_patch()`, `_force_reasoning_content_on_assistant()`, `_force_reasoning_on_gateway_payload()`, `_reasoning_replay_snapshot()`, `_thinking_disabled()`, `_should_warn_replay_ineffective()`, reasoning diagnostics, pipe-side replay/forcing/watchdog blocks | **Extract the whole component** to a filter with `request` hook. The hook installs the idempotent monkey-patch (active before the FIRST tool-call continuation history is rebuilt, once the initial request has run), forces `reasoning_content`, runs the evidence-based watchdog — including the `patch_newly_installed` suppression for the first request after a process restart — and diagnostics. `thinking` stays untouched. Verify forcing survives `normalize_messages_for_model()`. | `filters/deepseek_reasoning/deepseek_reasoning_replay.py` (id `deepseek_reasoning_replay`) | Admin `Valves`: `REPLAY_REASONING_TEXT` (default True), `DEBUG_LOG`, `model_pattern` (secondary discriminator, default `deepseek`), `priority` (default `20`). No `UserValves`. Global always-on; gate on `__model__["pipe"]` + resolved `base_model_id`; fail-open. NOTE: scoping to `deepseek` narrows the current pipe behaviour for non-DeepSeek pipe models and broadens it to non-pipe DeepSeek models — decide explicitly (see Risks) |
| **Image cleanup** | `_parse_file_tags()`, `_count_blocks_with_file_tags()`, `_is_image_attrs()`, `_extract_uuid()`, `_canonical_type()`, `_file_dedup_key()`, `_normalize_tag()`, `_build_block()`, `_dedupe_tags()`, `_collect_image_uuids()`, `_resolve_content_hashes()`, `_cleanup_attached_files()`, `_get_public_base_url()` | **Extract the whole component** to a filter with `request` hook (uses `__request__` for `webui.url` and `Files.get_file_by_id()` for content hashes; fail-open). Optional optimization to evaluate: run in `inlet` once per turn instead of `request` since it only touches user messages and the cleaned form_data is reused across continuations; keep `request` if parity with current behavior is preferred. | `filters/attached_files_cleanup/attached_files_cleanup.py` (id `attached_files_cleanup`) | Admin `Valves`: `ATTACHED_FILES_CLEANUP`, `model_pattern` (secondary discriminator, default `agent_loop_guard`), `priority` (default `10`). Global always-on; deterministic/cache-safe; fail-open. Gate on `__model__["pipe"]` + resolved `base_model_id`. Alternative: fold into `filters/image_filter` (reuses its base-URL helper, but couples two responsibilities) |
| **Shared helpers** (`_rate_limited_warning`, message-summary helpers) | Module-level functions in `agent_loop_guard.py` | **Duplicate inside each self-contained filter** that needs them (single-file execution constraint) | Each filter file's own local helpers | No cross-file imports; pipe keeps no guard/reasoning helpers once split |
| **Tests** | `pipes/agent_loop_guard/tests/` (6 files, 109 tests) | Move/adapt alongside each component; pipe keeps only manifold/transport coverage | `filters/tool_call_guard/tests/` (`test_valve_resolution.py`, `test_budget_templating.py`), `filters/deepseek_reasoning/tests/` (`test_reasoning_forcing.py`, `test_reasoning_replay_ab.py`, `test_replay_watchdog.py`), `filters/attached_files_cleanup/tests/` (`test_attached_files_cleanup.py`) | Update `probes/litellm/owui_misc_stub.py` usage (`OWUI_BACKEND`) |

## Target architecture (Open WebUI 0.13.5; request hook verified)

```
Pipe (provider, unchanged entry point):
  └─ Manifold          (model discovery)
  └─ Transport         (headers/auth, pool, SSE proxy, errors, outbound DEBUG_LOG)
  └─ [future] force-terminate escape hatch (admin valve, default False; not implemented)

Request filters (run before the pipe on every provider call):
  priority 10 — attached_files_cleanup    (user messages)
  priority 20 — deepseek_reasoning_replay (assistant reasoning_content + replay patch/watchdog)
  priority 30 — tool_call_guard           (tool results, tools/blocklist, notifications, budget tokens)
```

Effective order is `cleanup → reasoning replay → tool guard → pipe`. The three transformations are pairwise independent (user messages / assistant `reasoning_content` / tool results + system-prompt budget tokens), so their relative order does not change behavior; the explicit default `priority` values (`10`, `20`, `30`; lower runs first) only make the order deterministic and mirror the pipe's late-stage transformation order (cleanup → forcing/watchdog → budget templating). Existing DeepSeek filters use priorities 0/1 but are `inlet` (a separate, earlier hook phase), so they do not compete; `payload_inspector` in 999 runs after the new `request` filters when configured with `tap_point="request"`.

### Model matching at the `request` hook (critical)

At the `request` hook the selected model id in `body["model"]` is still the Workspace model UUID; `base_model_id` is only substituted later inside `generate_function_chat_completion` (`functions.py:265-266`). Filters must resolve the effective model id themselves:

```python
resolved_model_id = (
    (__model__ or {}).get("info", {}).get("base_model_id")
    or body.get("model", "")
)
is_pipe_model = bool((__model__ or {}).get("pipe"))
```

Then gate with `if not is_pipe_model: return body` and apply `model_pattern` as a case-insensitive substring match against `resolved_model_id` only. This covers both direct submodel selections (`body["model"]` = `agent_loop_guard.<model>`) and Workspace wrappers (`body["model"]` = UUID, `info.base_model_id` = `agent_loop_guard.<model>`).

## Filter contract (mandatory for every extracted filter)

- **One self-contained `.py` file** per filter, uploadable as an Open WebUI function. No sibling-file imports; duplicate small helpers locally.
- **`request` hook** for the three extracted components; always **global active** (`is_global=True`, no `toggle`). Gate on the resolved model, not on `body["model"]` alone: compute `resolved_model_id = __model__.get("info", {}).get("base_model_id") or body.get("model")` and require `__model__.get("pipe")` (truthy for both direct submodels and Workspace wrappers). A `model_pattern` valve (defaults `agent_loop_guard` for cleanup/guard, `deepseek` for reasoning) is applied only as a secondary filter against `resolved_model_id`; skip non-matching models untouched.
- **Explicit `priority` valve** (10/20/30) and **always-on** (no `toggle`, no user chip).
- **Fail-open internally**: wrap the transformation in try/except, log a rate-limited warning and return the original body on error (a raised filter fails the request). For `tool_call_guard` specifically this is a semantic change from the current pipe (where `_analyse`/`_apply_tool_blocklist` are NOT fail-open): a filter error must emit a **critical, rate-limited** warning (not an info line) so a silent loss of the safety net is visible, and the README must document that the guard degrades to open on error.
- **Own valves only**: `Filter.Valves` for admin config (including own `DEBUG_LOG` where needed), `Filter.UserValves` only for guard limit overrides (`0 = defer`). No dependence on pipe state/module globals.
- **Deterministic/cache-safe output**: same input/valves → byte-identical body; no timestamps, random IDs or history rewriting beyond the owned fields.
- **Tests alongside the filter** (`filters/<name>/tests/`) and README in `filters/<name>/`.

## Component ownership after the split

- **Pipe** owns only **Manifold** and **Transport**: model discovery, gateway headers/auth templates, connection pool, `_stream()` SSE filtering, `_call()`, gateway errors, outbound transport `DEBUG_LOG`.
- **ToolCallGuard filter** owns loop/runaway detection, result replacement, notifications/status, `TOOL_BLOCKLIST`, `UserValves`/effective limits, the rate-limited constraint watchdog, and system-prompt budget-token substitution (same effective-limits source).
- **ReasoningChainFix filter** owns `REPLAY_REASONING_TEXT`, `_install_reasoning_replay_patch()`, forcing, the evidence-based replay watchdog, and reasoning `DEBUG_LOG` diagnostics.
- **ImageCleanup filter** owns `<attached_files>` cleanup, content-hash resolution and base-URL normalization; needs `__request__` and `Files` DB access, both available in the `request` hook.
- **Hard skip/force-terminate (future, admin opt-in)**: not used by the current guard. If implemented, it is controlled **only by an admin valve** (in the guard filter's `Filter.Valves`, not `Filter.UserValves`) and **defaults to False**, preserving today's soft result-replacement behavior. When enabled, the guard filter signals the pipe through an internal marker in the returned body; the pipe (`agent_loop_guard.py`) strips the marker and returns the guard message string directly without calling the gateway. Only that minimal pipe-side escape hatch is pipe-bound; analysis, valves and notifications stay in the filter.

## Phased execution

| Phase | When | Work |
|---|---|---|
| ~~1. Bug fix~~ | ~~DONE (v2.17.6)~~ | ~~Remove the `thinking:disabled` strip (false premise)~~ |
| **2. Extract components to self-contained filters** | ✅ FINALIZADO | In order: (a) `attached_files_cleanup`, (b) `deepseek_reasoning_replay`, (c) `tool_call_guard` (including budget templating/valve resolution). Each filter follows the Filter contract above and moves its tests alongside. Do **not** split into sibling `.py` modules (single-content exec constraint); only group helpers inside each filter file. |
| **3. Cut over and slim the pipe** | ✅ FINALIZADO | Remove the extracted copies from `agent_loop_guard.py` in the same change that deploys the filters (no double-run in steady state), bump pipe/filter versions, update READMEs (`Why a Pipe instead of a Filter?` table is obsolete for `request`), and verify integration against LiteLLM + DeepSeek. |

## Cut-over checklist

- [x] Extract each filter with its tests and README; verify each transformation against pre-normalize `form_data`.
- [x] Configure filters as global active (`is_global=True`) with priorities 10/20/30 and admin valves; confirm the pipe gate (`__model__["pipe"]`) and resolved `base_model_id` matching fire for BOTH direct submodel selections and Workspace-wrapped models.
- [x] Migrate admin valves and per-user `UserValves` from the pipe id to the new filter ids; notify users with saved limit overrides.
- [x] Remove legacy copies from `agent_loop_guard.py` (atomic cut-over; no double-run, no shared imports).
- [x] Bump versions; update `README.md`, `pipes/agent_loop_guard/README.md`, `PLAN.md` and probes.
- [x] Run unit tests (`OWUI_BACKEND=/work/open-webui/backend` → 136 passed) and live integration (streaming/non-streaming, tool continuations, thinking on/off, loop/runaway, blocklist, budget tokens, cleanup byte-stability).
- [ ] **PENDIENTE (futuro)**: implementar `force-terminate` — debe ser una válvula **admin-only** del filtro `tool_call_guard` (nunca en `UserValves`), con default **False**, preservando el comportamiento actual de sustitución blanda del resultado; si se activa, el filtro marca el body y el pipe solo debe tener la mínima escapatoria que strip-ea el marker y devuelve el mensaje de guard sin llamar al gateway.

## Out of scope / pending

- **PENDIENTE (futuro)**: implementar el hard `force-terminate` (solo se documenta la regla de diseño: admin-only, default `False`, marker + escapatoria mínima en el pipe).
- RAG filters (`rag_default_off` / `rag_enable`) — not used; untouched.
- Moving Manifold, Transport/proxy or `_stream()` SSE filtering out of the pipe.
- New `stream`/`outlet` transformations for these responsibilities (`outlet` stays a passthrough in `payload_inspector`).
- Multi-file importable modules (incompatible with Open WebUI single-content function execution).

## Risks / notes

- **Version**: baseline is **0.13.5**, already in use and audited (`COMPATIBILITY.md`). The `request` hook on continuations is verified (§3; `RISKS.md` ALG-R04). Existing non-RAG filters are `inlet` (plus `payload_inspector`, which also has passthrough `request`/`outlet`) and are unaffected.
- **0.13.5 behavioral risks to keep in mind** (`RISKS.md`, all closed/accepted): `TOOL_BLOCKLIST` is bypassable via `search_tools`/`call_tool` when tool search is on (ALG-R01/R02 — accepted with tool search off); Open WebUI's built-in repeated-failure stop can preempt the pipe's guard (ALG-R03); `convert_output_to_messages` now emits `content=None` on tool-call assistant messages (ALG-R08); hard iteration cap 1024 is irrelevant while every model call goes through the pipe (ALG-R06); pipes gated by `ENABLE_FUNCTIONS` (ALG-R07). Replay watchdog false positives (ALG-R05) were mitigated in v2.17.10.
- **Config migration**: admin valves and per-user `UserValves` are stored per function ID. Moving the guard from the pipe to a filter requires reconfiguring its admin valves and warning users with saved per-user overrides; cleanup/reasoning valves also move to their filters. Plan the cut-over accordingly.
- **Prefix cache**: cleanup and reasoning forcing are deterministic and byte-stable across turns; guard blocklist/budget tokens are deterministic per valve state; any new `request` filter must stay deterministic (ALG-R04 prefix-cache note). A future force-terminate does not alter previously cached prefixes; it only skips the extra LLM call (no cache warming of the pending tool batch).
- **Transition / double-run**: while pipe and filters coexist, forcing, cleanup and guard run twice (idempotent in principle, but hash DB lookups and notifications/status could duplicate). Cut over in a single release; because deployed functions cannot share imports, duplicate helpers per file and remove the pipe copies atomically.
- **`request` hook ordering**: transformations touch different fields/roles; keep them explicitly order-independent and assign distinct `priority` values only for determinism.
- **Single-file packaging**: if separate modules are ever required, the only deployment-compatible path is an external package installed via frontmatter `requirements`; do not assume sibling-file imports.
- **Pre-normalize body**: filters see `form_data` before `normalize_messages_for_model()` (empty-block strip, system-message merge). Verify reasoning forcing, cleanup and guard analysis against that shape — in particular budget templating may see MULTIPLE `role:"system"` messages (merge happens after the filters); the extracted templating already iterates all system messages, but tests must cover the pre-merge shape. `strip_empty_content_blocks` keeps the last empty text part, so the cleanup's empty-text insertion still survives normalize. Pipe-side `_stream()`/transport remains unchanged.
- **Guard result replacement does NOT persist across iterations in 0.13.5**: `process_messages_with_output` rebuilds tool messages via `dict(message)` (shallow copies, `middleware.py:2062`), so the `GUARD_MARKER` written into `body["messages"]` is only visible to the current outbound call — it is NOT replayed into the next iteration's history. Net effect: `_analyse()`'s `guarded_ids` scan finds no marker on the next call, so the guard re-fires on every subsequent identical call (the documented grace period does not apply). This is pre-existing (also true for the current pipe) and refactor-neutral, but `DESIGN.md` §6.2 and the README claim the opposite and must be corrected; re-validate the re-fire behaviour in live integration.
- **Reasoning scope change**: today the pipe forces `reasoning_content` for any gateway model when tools are in scope (it never checks the model name). Scoping the filter to `deepseek` narrows non-DeepSeek pipe models and broadens to non-pipe DeepSeek models. Decide and document explicitly; the safest default is to gate on `__model__["pipe"]` first and use `model_pattern=deepseek` only to discriminate within pipe models.

## What must NOT be touched

| Piece | Reason |
|---|---|
| `_force_reasoning_on_gateway_payload()` / `_force_reasoning_content_on_assistant()` | Real DeepSeek contract: *if the request carries `tools`, the `reasoning_content` must be fully passed back… the API will return a 400 error* |
| `_install_reasoning_replay_patch()` | Replays the real reasoning text ("must be *fully* passed back") |
| Evidence-based replay watchdog | Depends on the replay (v2.17.10 behavior) |
| `_stream()` SSE filtering | Prevents reasoning-delta corruption in the UI |
| `thinking` passthrough (v2.17.6) | `thinking` is a user control; do not reintroduce any stripping |
| Budget-token substitution (`_resolve_budget_tokens_in_system_prompt()`) | System prompt carries `{{MAX_TOOL_CALLS_PER_TURN}}` / `{{MAX_CONSECUTIVE_TOOL_CALLS}}`; must reflect effective limits |
| Per-user valve resolution (`_extract_user_valves()` / `_resolve_limit()` / `_effective_limits()`, 0 = defer to admin) | Verified semantics: admin 0 disables, non-zero user override wins (v2.17.7) |
| Rate-limited constraint watchdog and runaway boundary | Fires on the call *beyond* the budget (v2.17.9); warning emitted once per window per user |

## Verification steps

1. ✅ **DONE (v2.17.6)**: `thinking: {"type": "disabled"}` passes through unchanged — covered by `test_payload_forcing_preserves_thinking_control`; gateway verified working with the param (direct curl, streaming and non-streaming, with tools and tool-call history).
2. ✅ **FINALIZADO — Per-filter extraction**: tests moved alongside each filter and pass; `OWUI_BACKEND=/work/open-webui/backend python3 -m pytest filters/ pipes/agent_loop_guard/tests/ -q` → **136 passed** (the env var points `probes/litellm/owui_misc_stub.py` at the repo's `open-webui/` 0.13.5 clone; without it `test_reasoning_replay_ab.py` fails collection).
3. ✅ **FINALIZADO — Phase 3**: tool-call continuations get reasoning forcing + image cleanup + tool guard via the `request` filters — validated against LiteLLM + DeepSeek (streaming and non-streaming, with tools and tool-call history).
4. ✅ **FINALIZADO — Phase 3 regression**: thinking disabled in UI → gateway receives `thinking: disabled` → response has NO `reasoning_content`; thinking enabled → forcing + replay still work (assistant history carries the field); guard fires on loop/runaway with notifications; blocklist removes configured tools; budget tokens resolve to effective limits; cleanup stays byte-stable.
