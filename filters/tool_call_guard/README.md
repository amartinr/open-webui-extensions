# Tool Call Guard Filter

Open WebUI **request filter** (`id: tool_call_guard`) that prevents tool-calling
loops and runaway tool budgets on every provider call, replaces the offending
tool result with a guard message, emits notifications/status, applies
`TOOL_BLOCKLIST`, resolves per-user limit overrides, and substitutes effective
budget tokens into the system prompt.

Extracted from the `agent_loop_guard` pipe (transitional phase: the pipe keeps
its legacy implementation behind the global flag `ENABLE_PIPE_TOOL_CALL_GUARD`,
default `False`, until the filter is validated).

## How it runs

- **Hook**: `request` — runs on every provider call, including tool-call
  continuations, approval/resume, and final-answer requests, before
  `normalize_messages_for_model()` and before the pipe.
- **Global always-on**: no `toggle` / user chip. Install as a global active
  filter (`is_global = true`, `is_active = true`).
- **Gate**: requires `__model__["pipe"]` and resolves the effective model id as
  `__model__["info"]["base_model_id"] or body["model"]`. `model_pattern`
  (default `agent_loop_guard`) is a secondary case-insensitive substring match
  against that resolved id. Do not match on `body["model"]` alone (Workspace
  wrappers still carry the UUID at the request hook).
- **Default priority**: `30` (runs after cleanup at 10 and reasoning replay at
  20).
- **Fail-open with a loud warning**: a raising request filter fails the whole
  request (`utils/filter.py`). The guard therefore wraps its transform in
  try/except, emits a **critical, rate-limited** warning (once per 5 min) so a
  silent loss of the safety net is visible, and returns the body unchanged.
  **On error the guard degrades to open** (no loop/runaway protection for
  matching requests).

## Valves (admin: `Filter.Valves`)

| Valve | Default | Description |
|---|---|---|
| `priority` | `30` | Request-hook execution order (lower runs first). |
| `model_pattern` | `agent_loop_guard` | Secondary case-insensitive substring matched against the resolved model id. Empty matches every pipe model. |
| `MAX_TOOL_CALLS_PER_TURN` | `15` | Max tool calls allowed per turn; the guard fires on the first call **beyond** the limit. `0` = runaway disabled. |
| `MAX_CONSECUTIVE_TOOL_CALLS` | `4` | Consecutive identical calls (same name AND arguments) before the loop guard fires (min 3). |
| `TOOL_BLOCKLIST` | `""` | Comma/newline-separated tool names to remove from the agent's tool list. `tool_choice` targeting a blocked tool is reset. |
| `DEBUG_LOG` | `False` | Per-request guard diagnostics (budget token substitutions and effective limits). |

**Validation**: when both limits are enabled, `MAX_TOOL_CALLS_PER_TURN` must be
greater than `MAX_CONSECUTIVE_TOOL_CALLS` (Pydantic `@model_validator` rejects
invalid admin configs).

## Valves (user: `Filter.UserValves`)

| Valve | Default | Description |
|---|---|---|
| `MAX_TOOL_CALLS_PER_TURN` | `0` | Per-user override of the runaway limit. `0` = use admin value. |
| `MAX_CONSECUTIVE_TOOL_CALLS` | `0` | Per-user override of the loop threshold. `0` = use admin value. |

Effective limit = user override when non-zero, else admin value. Per-user
overrides are not pre-validated: if the effective pair violates
`runaway > loop`, a rate-limited warning is logged (once per 5 min per user)
and the request continues (blocks report as `runaway`).

## Behavior

- **Loop**: consecutive identical calls ≥ `MAX_CONSECUTIVE_TOOL_CALLS` and
  `MAX_CONSECUTIVE_TOOL_CALLS > 0` → replace the last tool result with the
  loop guard message; emit an error notification and status pill.
- **Runaway**: total calls > `MAX_TOOL_CALLS_PER_TURN` and limit > 0 (and no
  loop) → replace the last tool result with the runaway guard message; emit an
  error notification and status pill. The budget itself is allowed; the call
  beyond it is blocked.
- **Loop wins over runaway** when both conditions hold.
- **Result replacement does not persist across iterations in Open WebUI
  0.13.5**: `process_messages_with_output` shallow-copies tool messages, so
  `GUARD_MARKER` is only visible to the current outbound call. The guard
  re-fires on repeated calls; there is no cross-iteration grace period.
- **Blocklist**: exact tool-name match, removed from `body["tools"]`;
  unknown names logged as warnings.
- **Budget templating**: replaces `{{MAX_TOOL_CALLS_PER_TURN}}` /
  `{{MAX_CONSECUTIVE_TOOL_CALLS}}` in every `role:"system"` string message
  with the effective limits (`0` → `unlimited`), using the same
  `_effective_limits()` source as `_analyse()`. Multiple system messages are
  handled because the request hook runs before Open WebUI's system-message
  merge. Deterministic per valve state (cache-safe).
- **Notifications/status**: emitted via `__event_emitter__` when supplied;
  emitter failures are swallowed.
- **No hard force-terminate**: the guard is a soft result-replacement block
  and never skips the LLM call. Any future force-terminate must be an
  admin-only valve defaulting to `False`, with a minimal marker-stripping
  escape hatch in the pipe.

## Testing alongside the pipe

1. Install the filter as a global active filter (`is_global = true`,
   `is_active = true`).
2. Copy admin valves (`MAX_TOOL_CALLS_PER_TURN`, `MAX_CONSECUTIVE_TOOL_CALLS`,
   `TOOL_BLOCKLIST`, `DEBUG_LOG`) to the filter.
3. The pipe's legacy guard is disabled by default
   (`ENABLE_PIPE_TOOL_CALL_GUARD = False` in
   `pipes/agent_loop_guard/agent_loop_guard.py`), so there is no double-run.
4. If anything fails, set the flag to `True` to recover the legacy pipe
   behavior without redeploying.
5. Migrate saved per-user `UserValves` overrides from `agent_loop_guard` to
   `tool_call_guard` when cutting over.
6. Remove the flag and legacy pipe code only after validation.

## Tests

```bash
OWUI_BACKEND=/work/open-webui/backend python3 -m pytest \
  filters/tool_call_guard/tests/ -q
```

Covers admin validation, valve resolution, effective limits, loop/runaway
analysis, constraint watchdog, budget templating, request-hook gating,
notifications/status, blocklist, pre-normalize system messages, and fail-open
critical throttling.
