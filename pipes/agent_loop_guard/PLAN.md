# Refactoring Plan: Agent Loop Guard

**Project**: `amartinr/open-webui-extensions`
**File**: `pipes/agent_loop_guard/agent_loop_guard.py` (manifold pipe → LiteLLM gateway → DeepSeek, v2.17.10)
**Baseline**: Open WebUI **0.13.5** (validated in [`COMPATIBILITY.md`](./COMPATIBILITY.md); per-risk decisions in [`RISKS.md`](./RISKS.md))
**Status**: the `thinking:disabled` strip bug is **fixed** (v2.17.6, commit b96da58). This document covers the **refactoring only**.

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
- **Filter scoping**: manifold submodels (`agent_loop_guard.<model>`) have no `info.meta.filterIds`, so filters cannot be attached to them individually from Workspace. Extracted filters must be **global + `model_pattern`** (or check `__model__["pipe"]` / the `agent_loop_guard.` id prefix), with an explicit `priority` valve.
- **Fail-open**: a `request` filter that raises propagates and fails the request (`utils/filter.py`). Extracted filters must keep the pipe's internal try/except fail-open behavior.

## Extraction map (responsibility → mechanism → destination)

| Responsibility | Current pieces | How it is extracted | Destination | Valves / notes |
|---|---|---|---|---|
| **Manifold** (model discovery) | `Pipe.pipes()`, `_models_cache` | **Not extracted** — pipe-only capability | `pipes/agent_loop_guard/agent_loop_guard.py` (`Pipe`) | `GATEWAY_BASE_URL`, auth header/value, custom headers; unchanged |
| **Transport / proxy** | `_build_gateway_headers()`, `httpx.AsyncClient` pool, `_stream()`, `_call()`, gateway error handling, outbound `DEBUG_LOG` | **Not extracted** — it is the provider/transport; SSE filtering stays in `_stream()` | `pipes/agent_loop_guard/agent_loop_guard.py` (`Pipe`) | Keeps `GATEWAY_*` valves + `DEBUG_LOG` for transport diagnostics |
| **Tool guard + budget templating + limits** | `_analyse()`, `_extract_user_valves()`, `_resolve_limit()`, `_effective_limits()`, `_apply_tool_blocklist()`, `_build_guard_message()`, message templates, `GUARD_MARKER`, `_resolve_budget_tokens_in_system_prompt()`, pipe-side block/notify/status/templating sections | **Extract the whole component** to a filter with `request` hook. It replaces the last tool result, mutates `body["tools"]`/`tool_choice`, emits notifications/status via `__event_emitter__`, resolves per-user limits, substitutes system-prompt tokens. If a hard `force-terminate` (skip the LLM call and return a string) is ever wanted, it must be an **admin-only valve** (in `Filter.Valves`, never `UserValves`) defaulting to **False**; the current guard is a soft result-replacement block and does **not** skip the call. | `filters/tool_call_guard/tool_call_guard.py` (id `tool_call_guard`) | Admin `Valves`: `MAX_TOOL_CALLS_PER_TURN`, `MAX_CONSECUTIVE_TOOL_CALLS`, `TOOL_BLOCKLIST`, `DEBUG_LOG`, `model_pattern` (default `agent_loop_guard`), `priority` (default `30`); future `force-terminate` admin valve default **False**. `UserValves`: both limits, `0 = defer`. Always-on (no `toggle`); fail-open |
| **DeepSeek Reasoning Chain Fix** | `_install_reasoning_replay_patch()`, `_force_reasoning_content_on_assistant()`, `_force_reasoning_on_gateway_payload()`, `_reasoning_replay_snapshot()`, `_thinking_disabled()`, `_should_warn_replay_ineffective()`, reasoning diagnostics, pipe-side replay/forcing/watchdog blocks | **Extract the whole component** to a filter with `request` hook. The hook installs the idempotent monkey-patch (already active before continuation history is rebuilt), forces `reasoning_content`, runs the evidence-based watchdog and diagnostics. `thinking` stays untouched. Verify forcing survives `normalize_messages_for_model()`. | `filters/deepseek_reasoning/deepseek_reasoning_replay.py` (id `deepseek_reasoning_replay`) | Admin `Valves`: `REPLAY_REASONING_TEXT` (default True), `DEBUG_LOG`, `model_pattern` (default `deepseek`), `priority` (default `20`). No `UserValves`. Always-on; fail-open |
| **Image cleanup** | `_parse_file_tags()`, `_count_blocks_with_file_tags()`, `_is_image_attrs()`, `_extract_uuid()`, `_canonical_type()`, `_file_dedup_key()`, `_normalize_tag()`, `_build_block()`, `_dedupe_tags()`, `_collect_image_uuids()`, `_resolve_content_hashes()`, `_cleanup_attached_files()`, `_get_public_base_url()` | **Extract the whole component** to a filter with `request` hook (uses `__request__` for `webui.url` and `Files.get_file_by_id()` for content hashes; fail-open). Optional optimization to evaluate: run in `inlet` once per turn instead of `request` since it only touches user messages and the cleaned form_data is reused across continuations; keep `request` if parity with current behavior is preferred. | `filters/attached_files_cleanup/attached_files_cleanup.py` (id `attached_files_cleanup`) | Admin `Valves`: `ATTACHED_FILES_CLEANUP`, `model_pattern` (default `agent_loop_guard`), `priority` (default `10`). Always-on; deterministic/cache-safe; fail-open. Alternative: fold into `filters/image_filter` (reuses its base-URL helper, but couples two responsibilities) |
| **Shared helpers** (`_rate_limited_warning`, message-summary helpers) | Module-level functions in `agent_loop_guard.py` | **Duplicate inside each self-contained filter** that needs them (single-file execution constraint) | Each filter file's own local helpers | No cross-file imports; pipe keeps no guard/reasoning helpers once split |
| **Tests** | `pipes/agent_loop_guard/tests/` (6 files, 109 tests) | Move/adapt alongside each component; pipe keeps only manifold/transport coverage | `filters/tool_call_guard/tests/` (`test_valve_resolution.py`, `test_budget_templating.py`), `filters/deepseek_reasoning/tests/` (`test_reasoning_forcing.py`, `test_reasoning_replay_ab.py`, `test_replay_watchdog.py`), `filters/attached_files_cleanup/tests/` (`test_attached_files_cleanup.py`) | Update `probes/litellm/owui_misc_stub.py` usage (`OWUI_BACKEND`) |

## Target architecture (Open WebUI 0.13.5; request hook verified)

```
Pipe (provider, unchanged entry point):
  └─ Manifold          (model discovery)
  └─ Transport         (headers/auth, pool, SSE proxy, errors, outbound DEBUG_LOG)

Request filters (run before the pipe on every provider call):
  Filter — attached_files_cleanup   (user messages)
  Filter — deepseek_reasoning_replay (assistant reasoning_content + replay patch/watchdog)
  Filter — tool_call_guard           (tool results, tools/blocklist, notifications, budget tokens)
```

Effective order is `cleanup → reasoning replay → tool guard → pipe`. The three transformations are pairwise independent (user messages / assistant `reasoning_content` / tool results + system-prompt budget tokens), so their relative order does not change behavior; the explicit default `priority` values (`attached_files_cleanup=10`, `deepseek_reasoning_replay=20`, `tool_call_guard=30`, lower runs first) only make the order deterministic and mirror the pipe's late-stage transformation order (cleanup → forcing/watchdog → budget templating). Existing DeepSeek filters use priorities 0/1 but are `inlet` (a separate, earlier hook phase), so they do not compete.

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
| **2. Extract components to self-contained filters** | Now (Open WebUI 0.13.5) | In order: (a) `attached_files_cleanup`, (b) `deepseek_reasoning_replay`, (c) `tool_call_guard` (including budget templating/valve resolution). Each filter is one uploadable `.py` file, self-contained, global + `model_pattern`, fail-open, with its tests moved alongside. Do **not** split into sibling `.py` modules (single-content exec constraint); only group helpers inside each filter file. |
| **3. Cut over and slim the pipe** | Same release as Phase 2 completion | Remove the extracted copies from `agent_loop_guard.py` in the same change that deploys the filters (no double-run in steady state), bump pipe/filter versions, update READMEs (`Why a Pipe instead of a Filter?` table is obsolete for `request`), and verify integration against LiteLLM + DeepSeek. |

## Risks / notes

- **Version**: baseline is **0.13.5**, already in use and audited (`COMPATIBILITY.md`). The `request` hook on continuations is verified (§3; `RISKS.md` ALG-R04). Shipped filters still only define `inlet` (except `payload_inspector`, a passthrough `request`) and are unaffected.
- **0.13.5 behavioral risks to keep in mind** (`RISKS.md`, all closed/accepted): `TOOL_BLOCKLIST` is bypassable via `search_tools`/`call_tool` when tool search is on (ALG-R01/R02 — accepted with tool search off); Open WebUI's built-in repeated-failure stop can preempt the pipe's guard (ALG-R03); `convert_output_to_messages` now emits `content=None` on tool-call assistant messages (ALG-R08); hard iteration cap 1024 is irrelevant while every model call goes through the pipe (ALG-R06); pipes gated by `ENABLE_FUNCTIONS` (ALG-R07). Replay watchdog false positives (ALG-R05) were mitigated in v2.17.10.
- **Config migration**: admin valves and per-user `UserValves` are stored per function ID. Moving the guard from the pipe to a filter requires reconfiguring its admin valves and warning users with saved per-user overrides; cleanup/reasoning valves also move to their filters. Plan the cut-over accordingly.
- **Filter selection**: global filters with `model_pattern` (default `agent_loop_guard` for guard/cleanup; `deepseek` for reasoning) because manifold submodels cannot be individually assigned filters. Non-matching models must be skipped untouched.
- **Prefix cache**: cleanup and reasoning forcing are deterministic and byte-stable across turns; guard blocklist/budget tokens are deterministic per valve state; any new `request` filter must stay deterministic (ALG-R04 prefix-cache note).
- **Transition / double-run**: while pipe and filters coexist, forcing, cleanup and guard run twice (idempotent in principle, but hash DB lookups and notifications/status could duplicate). Cut over in a single release; because deployed functions cannot share imports, duplicate helpers per file and remove the pipe copies atomically.
- **`request` hook ordering**: transformations touch different fields/roles; keep them explicitly order-independent and assign distinct `priority` values only for determinism.
- **Single-file packaging**: if separate modules are ever required, the only deployment-compatible path is an external package installed via frontmatter `requirements`; do not assume sibling-file imports.
- **Pre-normalize body**: filters see `form_data` before `normalize_messages_for_model()` (empty-block strip, system-message merge). Verify reasoning forcing, cleanup and guard analysis against that shape; pipe-side `_stream()`/transport remains unchanged.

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
2. **Per-filter extraction**: tests moved alongside each filter stay green; run `OWUI_BACKEND=/work/open-webui/backend python3 -m pytest filters/ pipes/agent_loop_guard/tests/ -q` — current baseline **109 passed** in the pipe suite (the env var points `probes/litellm/owui_misc_stub.py` at the repo's `open-webui/` 0.13.5 clone; without it `test_reasoning_replay_ab.py` fails collection).
3. **Phase 3**: tool-call continuations still get reasoning forcing + image cleanup + tool guard (now via `request` filters) — integration against LiteLLM + DeepSeek (streaming and non-streaming, with tools and tool-call history).
4. **Phase 3 regression**: thinking disabled in UI → gateway receives `thinking: disabled` → response has NO `reasoning_content`; thinking enabled → forcing + replay still work (assistant history carries the field); guard fires on loop/runaway with notifications; blocklist removes configured tools; budget tokens resolve to effective limits; cleanup stays byte-stable.
