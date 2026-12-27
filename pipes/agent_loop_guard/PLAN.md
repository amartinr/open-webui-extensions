# Refactoring Plan: Agent Loop Guard

**Project**: `amartinr/open-webui-extensions`
**File**: `pipes/agent_loop_guard/agent_loop_guard.py` (manifold pipe → LiteLLM gateway → DeepSeek, v2.17.10)
**Baseline**: Open WebUI **0.13.5** (validated in [`COMPATIBILITY.md`](./COMPATIBILITY.md); per-risk decisions in [`RISKS.md`](./RISKS.md))
**Status**: the `thinking:disabled` strip bug is **fixed** (v2.17.6, commit b96da58). This document covers the **refactoring only**.

---

## Current state (single file, ~1,634 lines, 4 responsibilities)

| # | Responsibility | Nature |
|---|---|---|
| 1 | **Manifold** | Model discovery (`GET /models`) + HTTP proxy to gateway (SSE streaming, connection pool, header templates) |
| 2 | **Tool guard** | Detects tool-call loops/runaway, replaces tool results, UI notifications, tool blocklist, per-user `UserValves` resolution, budget-token substitution in the system prompt, rate-limited constraint watchdog |
| 3 | **DeepSeek Reasoning Chain Fix** | Forces `reasoning_content` on assistant messages; replays real reasoning text; owns the replay patch, its evidence-based watchdog and the reasoning `DEBUG_LOG` diagnostics |
| 4 | **Image cleanup** | Dedups/normalizes `<attached_files>` image tags per user message (UUID + content-hash), byte-stable across turns to preserve the prefix cache |

## Key architectural constraint (verified against Open WebUI 0.13.5)

- **Inlet filters run once per user turn, NOT on tool-call continuations** — `process_chat_payload` runs once; the tool loop reuses the processed `form_data` and rebuilds messages. `inlet` is invoked at `middleware.py:2426`. Only the pipe sees every outbound request, including continuations. This is why all four responsibilities currently live in the pipe.
- **The filter `request` hook runs on *every* provider call**, including tool-call continuations: `process_filter_functions(..., filter_type="request", ...)` at `middleware.py:3024` (initial request), `3327` (approval/resume), `6326`/`6538` (every continuation), dispatching by hook name (`utils/filter.py:161-169`). This enables moving the pure transformations out of the pipe.
- **Single-file deployment constraint**: Open WebUI stores each function as one `content` string and executes it as a standalone module (`utils/plugin.py:259-303`, `load_function_module_by_id`: `exec(content, module.__dict__)` from a temp file). Sibling `.py` files in this repo are **not importable** from a deployed function. Any in-code modularization must stay inside the single uploadable file (cohesive classes/sections), unless the code is moved to an external package installed via frontmatter `requirements`.

## Target architecture (requires Open WebUI ≥ 0.13.5; request hook verified)

```
Pipe (unchanged entry point):
  └─ Manifold          (discovery + transport proxy)
  └─ Tool guard        (loop detection, result replacement, blocklist, valve resolution, budget templating)

Filter A — request hook:  DeepSeek Reasoning Chain Fix
Filter B — request hook:  Image cleanup
```

| Component | Lives in | Why |
|---|---|---|
| Manifold | **Pipe** | It IS the provider/transport |
| Tool guard | **Pipe** | Needs pipe-only powers: *definitively remove tools from body* and *skip the LLM call / force-terminate* (documented in the pipe's README "Why a Pipe instead of a Filter?"); also owns the pipe's valve resolution and system-prompt budget tokens |
| Reasoning fix | **Filter** (`request`) | Pure payload transformation; the `request` hook sees the final payload on every call incl. continuations |
| Image cleanup | **Filter** (`request`) | Pure transformation of user messages; same coverage requirement |

**Ordering** — request filters run BEFORE the pipe (the pipe is the provider), so the effective chain is:

```
image cleanup → reasoning fix (request filters) → tool guard → transport (pipe)
```

The three transformations are pairwise **order-independent**: cleanup touches user messages only, the reasoning fix touches assistant `reasoning_content` only, the guard touches tool-result content only. The move therefore does not change behavior.

## Component ownership after the split

- The **ReasoningChainFix component** (filter) must own, together with the forcing logic:
  - `REPLAY_REASONING_TEXT` valve (currently `Pipe.Valves`, default True)
  - `_install_reasoning_replay_patch()` (idempotent monkey-patch of `middleware.get_reasoning_format`)
  - The evidence-based replay-effectiveness watchdog (v2.17.10; rate-limited warning on silent degradation, validated live on DeepSeek)
  - The `reasoning_content` `DEBUG_LOG` diagnostics
- The **ImageCleanup component** (filter) needs `__request__` (base_url for the canonical tag format) and `Files` DB access for content-hash resolution — both available in the `request` hook's `extra_params`.
- **Model scoping**: today the reasoning fix only covers models behind the pipe's manifold. As global `request` filters the components would apply to every model — each needs a `model_pattern` valve (same convention as `filters/deepseek_reasoning/*`, which already use `model_pattern`) so non-DeepSeek providers are never touched.
- **Pipe-only pieces that stay in the pipe**: `MAX_TOOL_CALLS_PER_TURN` / `MAX_CONSECUTIVE_TOOL_CALLS` (admin + `UserValves` override with 0 = defer), `TOOL_BLOCKLIST`, the rate-limited constraint watchdog, and `{{MAX_TOOL_CALLS_PER_TURN}}` / `{{MAX_CONSECUTIVE_TOOL_CALLS}}` substitution in the system prompt.

## Phased execution

| Phase | When | Work |
|---|---|---|
| ~~1. Bug fix~~ | ~~DONE (v2.17.6)~~ | ~~Remove the `thinking:disabled` strip (false premise)~~ |
| **2. In-code modularization** | Now (any Open WebUI version) | Group the single file into 4 cohesive internal sections/classes (transport, tool guard, reasoning, image cleanup) orchestrated by the `Pipe` class — **within one uploadable `.py` file** (see deployment constraint). Must cover the post-v2.17.6 additions: valve resolution/`UserValves` overrides, budget-token templating, constraint watchdog, evidence-based replay watchdog, runaway boundary. Version-independent; makes Phase 3 a mechanical move. Its main value: groups the patch + forcing + watchdog under one owner |
| **3. Pipe + filters split** | On 0.13.5 (current target) | Move `ReasoningChainFix` and `ImageCleanup` to Filters with the `request` hook; keep Manifold + Tool guard in the pipe. Needs `model_pattern` valves and a single-release cut-over |

## Risks / notes

- **Version**: target is now **0.13.5**, already in use and audited (`COMPATIBILITY.md`). The `request` hook on continuations is verified (§3; `RISKS.md` ALG-R04), so the Phase 3 dependency is met. Shipped filters still only define `inlet` (except `payload_inspector`, a passthrough `request`) and are unaffected.
- **0.13.5 behavioral risks to keep in mind** (`RISKS.md`, all closed/accepted): `TOOL_BLOCKLIST` is bypassable via `search_tools`/`call_tool` when tool search is on (ALG-R01/R02 — accepted with tool search off; guard must handle `call_tool` batches if it is ever enabled); Open WebUI's built-in repeated-failure stop can preempt the pipe's guard (ALG-R03); `convert_output_to_messages` now emits `content=None` on tool-call assistant messages (ALG-R08); hard iteration cap 1024 is irrelevant while every model call goes through the pipe (ALG-R06); pipes gated by `ENABLE_FUNCTIONS` (ALG-R07). Replay watchdog false positives (ALG-R05) were mitigated in v2.17.10.
- **Prefix cache**: cleanup and reasoning forcing are deterministic and byte-stable across turns; any new `request` filter must stay deterministic (ALG-R04 prefix-cache note).
- **Regression coverage**: split the pipe's unit tests (`pipes/agent_loop_guard/tests/`, 6 files, 109 tests) across the components; add tests that reasoning fix and image cleanup run on tool-call continuations once they live in filters.
- **`request` hook ordering**: the two filters touch different message roles, so their relative execution order is irrelevant — keep them explicitly order-independent.
- **Transition / double-run**: while pipe and filters coexist, forcing and cleanup run twice (idempotent, but content-hash DB lookups run twice per request). Cut over in a single release: remove the pipe-side copies in the same change that adds the filters.
- **The tool guard's "skip LLM call" remains pipe-only**: do not attempt to move it to a filter.
- **Single-file packaging**: if separate modules are ever required, the only deployment-compatible path is an external package installed via frontmatter `requirements`; do not assume sibling-file imports.

## What must NOT be touched (either phase)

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
2. **Phase 2**: `OWUI_BACKEND=/work/open-webui/backend python3 -m pytest pipes/agent_loop_guard/tests/ -q` — all green after the in-file modularization. Current baseline: **109 passed** (the env var points `probes/litellm/owui_misc_stub.py` at the repo's `open-webui/` 0.13.5 clone; without it `test_reasoning_replay_ab.py` fails collection).
3. **Phase 3**: tool-call continuations still get reasoning forcing + image cleanup (now via `request` filters) — integration against LiteLLM + DeepSeek.
4. **Phase 3 regression**: thinking disabled in UI → gateway receives `thinking: disabled` → response has NO `reasoning_content`; thinking enabled → forcing + replay still work (assistant history carries the field).
