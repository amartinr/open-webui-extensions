# Agent Loop Guard

Open WebUI **Pipe Function** (v3.0.0) that provides **Manifold + Transport**
for gateway-backed models. It discovers gateway models, builds templated
gateway headers/auth, proxies requests, and filters SSE streams.

The request transformations formerly bundled in the pipe are now
self-contained global **request filters** that run on every provider call
(initial request, approval/resume, every tool-call continuation) before the
pipe:

| Priority | Filter | File | Owns |
|---:|---|---|---|
| 10 | `attached_files_cleanup` | [`filters/attached_files_cleanup/`](../../filters/attached_files_cleanup/) | `<attached_files>` dedup/normalize, base URL, `Files` DB |
| 20 | `deepseek_reasoning_replay` | [`filters/deepseek_reasoning/`](../../filters/deepseek_reasoning/) | `reasoning_content` forcing, replay monkey-patch/watchdog |
| 30 | `tool_call_guard` | [`filters/tool_call_guard/`](../../filters/tool_call_guard/) | loop/runaway analysis, result replacement, notifications/status, `TOOL_BLOCKLIST`, `UserValves` limits, budget tokens |

The pipe keeps only Manifold + Transport (and the future admin-only
force-terminate escape hatch). See each filter's README for its valves and
setup; the detailed behavior sections below describe the features now owned
by those filters.

## Problem

LLM agents with tool access can repeat tool calls:

- calling the same tool with the same arguments repeatedly;
- chaining expensive tools until Open WebUI's hard iteration limit
  (default **1024** in Open WebUI 0.13.5; **256** in ≤0.11.x) stops them.

Open WebUI's built-in `CHAT_RESPONSE_MAX_TOOL_CALL_ITERATIONS` (1024 in
0.13.5, 256 in ≤0.11.x) is a
brute-force ceiling: it lets the agent exhaust all iterations before
stopping. The Agent Loop Guard stops earlier, on a more specific signal
(repeated calls), not on a raw iteration count.

## Solution

The request filters sit between the UI and the LLM gateway (LiteLLM or any
OpenAI-compatible proxy); the pipe is the gateway transport. On every
provider call:

1. `attached_files_cleanup` deduplicates/normalizes `<attached_files>`;
2. `deepseek_reasoning_replay` forces `reasoning_content` and replays real
   reasoning text;
3. `tool_call_guard` analyses consecutive identical tool calls, replaces the
   last tool result with a guard message when a loop or runaway is detected,
   preserves already-collected results, and caps runaway with a configurable
   per-turn limit;
4. the pipe strips the manifold prefix and forwards the body to the gateway.

### Result replacement vs. force-terminate

Force-terminate discards the pending batch of tool results. Result
replacement keeps all collected results and swaps only the last one for a
guard instruction to summarise. Tools stay in the body, so the model could
issue new calls, but the guard message discourages it and the guard
re-fires if it persists.

## How it works

```
User message → Open WebUI → request filters (priority 10 → 20 → 30)
                               │
                               ├─ attached_files_cleanup (10)
                               ├─ deepseek_reasoning_replay (20)
                               ├─ tool_call_guard (30)
                               │    ├─ Analyse tool calls via _analyse()
                               │    ├─ Scan messages backwards from end
                               │    ├─ Skip guarded calls (marker is per-call in 0.13.5)
                               │    ├─ Count consecutive identical calls
                               │    ├─ Decide: loop? runaway? none?
                               │    ├─ Loop/runaway? Replace last tool result
                               │    ├─ Emit UI notification + status pill
                               │    ├─ Apply tool blocklist
                               │    └─ Substitute system-prompt budget tokens
                               │
                               └─ Agent Loop Guard pipe()
                                    ├─ Strip pipe prefix from model
                                    └─ Forward to gateway (with modified messages)
                                          → LLM responds (ideally summarises)
```

### Detection logic

| State | Condition | Action |
|:-----:|:---------:|--------|
| **Loop** | Consecutive identical tool calls seen by the pipe (same name **and** same arguments) reach `MAX_CONSECUTIVE_TOOL_CALLS`. On 0.13.5, identical **failed** retries are stopped earlier by Open WebUI (see [Failed-retry cap](#failed-retry-cap-open-webui-0135)) | Tool result replaced with loop-specific message naming the tool |
| **Runaway** | Total tool calls in the turn **exceed** `MAX_TOOL_CALLS_PER_TURN` (the limit itself is allowed — only if no loop detected) | Result of the first call **beyond** the limit replaced with runaway message |

- There is **no escalation ladder** — the guard fires at the configured
  threshold without intermediate warnings.
- **Loop wins over runaway**: if both conditions are met, the guard fires
  as a loop block (more specific message naming the tool).

## Installation

1. Open WebUI → **Admin Panel → Functions → Create Function**
2. Select **Pipe** as the function type, paste `agent_loop_guard.py`, save.
   The function registers one sub-pipe per model from your gateway.
3. Create the three **Filter** functions:
   - [`attached_files_cleanup.py`](../../filters/attached_files_cleanup/attached_files_cleanup.py)
   - [`deepseek_reasoning_replay.py`](../../filters/deepseek_reasoning/deepseek_reasoning_replay.py)
   - [`tool_call_guard.py`](../../filters/tool_call_guard/tool_call_guard.py)
4. Configure all three filters as **global active** (`is_global = true`,
   `is_active = true`) with priorities `10` / `20` / `30`. They gate
   themselves on `__model__["pipe"]` plus the resolved
   `base_model_id`/model id, so they cover both direct submodel selections
   and Workspace-wrapped models.
5. Create **Workspace Models** pointing at the protected sub-pipes.

### Cut-over / migration status

The pipe v3.0.0 no longer contains the legacy cleanup/guard/reasoning code.
Admin valves and per-user `UserValves` live on the filters:

- `tool_call_guard`: `MAX_TOOL_CALLS_PER_TURN`, `MAX_CONSECUTIVE_TOOL_CALLS`,
  `TOOL_BLOCKLIST`, `DEBUG_LOG`, `model_pattern`, `priority`; per-user
  `UserValves` for the two limits.
- `deepseek_reasoning_replay`: `REPLAY_REASONING_TEXT`, `DEBUG_LOG`,
  `model_pattern`, `priority`.
- `attached_files_cleanup`: `ATTACHED_FILES_CLEANUP`, `model_pattern`,
  `priority`.

## Configuration

### Admin valves (Pipe.Valves — transport only)

| Valve | Default | Description |
|-------|---------|-------------|
| `GATEWAY_BASE_URL` | `""` | Base URL for the OpenAI-compatible gateway (e.g. LiteLLM) |
| `GATEWAY_AUTH_HEADER` | `"Authorization"` | HTTP header name for the API key |
| `GATEWAY_AUTH_VALUE` | `""` | API key/credential (password field) |
| `GATEWAY_CUSTOM_HEADERS` | `""` | JSON object of extra headers. Supports `{{USER_NAME}}`, `{{USER_ID}}`, `{{USER_EMAIL}}`, `{{USER_ROLE}}`, `{{CHAT_ID}}`, `{{MESSAGE_ID}}` |
| `DEBUG_LOG` | `False` | Transport diagnostics: full outbound request and response stream event counters |

Feature valves live on the extracted filters (see their READMEs):
[`tool_call_guard`](../../filters/tool_call_guard/README.md),
[`deepseek_reasoning_replay`](../../filters/deepseek_reasoning/README.md) and
[`attached_files_cleanup`](../../filters/attached_files_cleanup/README.md).

> **Validation (tool_call_guard)**: `MAX_TOOL_CALLS_PER_TURN` must be
> **greater than** `MAX_CONSECUTIVE_TOOL_CALLS` when both are enabled. The
> filter's Pydantic validator rejects the configuration otherwise.

### Failed-retry cap (Open WebUI 0.13.5)

Open WebUI 0.13.5 stops the 3rd identical call after two consecutive
**failed** results (`tool_repetition_error()`), *before* the tool guard
filter runs, and then appends a final-answer user prompt
(`final_answer_payload()`). The pipe's `_analyse()` stops at that trailing
user message, so the loop guard does not fire and its notification/status
pill is not shown for this case. The model receives Open WebUI's own
"the same tool call failed twice" result and finishes with the collected
results.

`MAX_CONSECUTIVE_TOOL_CALLS` therefore governs the calls the guard filter
actually sees — notably **successful** repeats and the per-turn budget — not failed
retries. This is accepted behaviour (OWUI owns failed-retry policy); see
[`RISKS.md`](./RISKS.md) → ALG-R03.

### Tool search (Open WebUI 0.13.5)

`ENABLE_TOOL_SEARCH` remains **disabled** (the Open WebUI default, and the
deployment decision). If it is ever enabled, two tool-guard semantics change:

- `TOOL_BLOCKLIST` is only a model-surface hint. `call_tool` resolves the
  target against `metadata["tools"]`, so a blocked tool can still be
  invoked (accepted as ALG-R01, conditional on the feature staying off).
- `MAX_TOOL_CALLS_PER_TURN` counts provider calls. A `call_tool` batch with
  N sub-calls is one unit, and when the guard fires it replaces the merged
  batch result (accepted as ALG-R02, same condition).

Re-open both risks before turning tool search on; see
[`RISKS.md`](./RISKS.md) → ALG-R01/R02.

### User valves (`tool_call_guard` `Filter.UserValves`)

Configured per **user** on the `tool_call_guard` filter (Open WebUI
`UserValves`): on every request Open WebUI delivers the user's override
inside `__user__["valves"]` (a `Filter.UserValves` instance). A value of `0`
defers to the filter's admin valve (`self.valves`, which Open WebUI fills
with the stored admin configuration on every request).

| Valve | Default | Description |
|-------|---------|-------------|
| `MAX_TOOL_CALLS_PER_TURN` | `0` | Per-user override of the runaway limit. `0` = use the admin value. |
| `MAX_CONSECUTIVE_TOOL_CALLS` | `0` | Per-user override of the loop threshold. `0` = use the admin value. |

Effective limit = user override when non-zero, otherwise the admin value.
An admin `MAX_TOOL_CALLS_PER_TURN` of `0` disables the runaway guard; a
non-zero per-user override re-enables it for that user only.

**Constraint watchdog.** The admin configuration is validated at save time
(`runaway > loop` when both are enabled — rejected otherwise). Per-user
overrides are **not** pre-validated: the effective pair (admin + user mixed
per field) can violate the constraint at runtime — e.g. user
`MAX_TOOL_CALLS_PER_TURN=3` over an admin `MAX_CONSECUTIVE_TOOL_CALLS=4`
gives an effective `(3, 4)`. When that happens on a request with tool
activity, a **rate-limited warning is logged** (once per 5 minutes per
user, naming the user and the effective numbers) and the request continues:
with `loop >= runaway` the loop threshold is effectively unreachable (the
runaway cap fires first; a loop can only trip on an all-identical history
at the boundary), so blocks are reported as `runaway`. Fix the admin or
per-user configuration.

### Custom headers with templates

```json
{
  "x-tenant-id": "myhost",
  "x-authenticated-user": "{{USER_NAME}}",
  "x-user-id": "{{USER_ID}}",
  "x-user-email": "{{USER_EMAIL}}"
}
```

Template variables resolve at runtime with the current user's data. Unlike
Open WebUI's global `ENABLE_FORWARD_USER_INFO_HEADERS` (native OpenAI/Ollama
routing only), this works inside the pipe for any gateway destination.

## Tool budget in the system prompt

By default the model only discovers the tool-call budget **reactively**: it
keeps calling tools until the guard fires with
`[Tool call budget exhausted]`. To let the model self-regulate **before**
exhausting the budget, the `tool_call_guard` filter substitutes the effective
limits into the workspace model's system prompt — no new valves, the admin valves stay
the single source of truth.

### Usage

1. In **Workspace → Models**, edit the model's **System Prompt** and write
the budget tokens where you want the numbers to appear:

   ```
   You operate under a tool-call budget:
   - At most {{MAX_TOOL_CALLS_PER_TURN}} tool calls per turn.
   - At most {{MAX_CONSECUTIVE_TOOL_CALLS}} consecutive identical calls.
   Plan your tool usage so you do not exhaust this budget.
   ```

2. Save. On every request through the pipe — including every tool-call
iteration — the tokens are replaced with the **effective** limits before
the payload reaches the gateway:

   | Token | Replaced with |
   |-------|---------------|
   | `{{MAX_TOOL_CALLS_PER_TURN}}` | Effective runaway limit (per-user override when set, else the admin valve) |
   | `{{MAX_CONSECUTIVE_TOOL_CALLS}}` | Effective loop threshold (per-user override when set, else the admin valve) |
   | either token, effective limit `0` (runaway disabled) | `unlimited` |

### Semantics and guarantees

- **Same source as the guard**: the substituted numbers come from the same
  `_effective_limits()` resolution the guard enforces, so the prompt can
  never tell the model a budget different from the one applied.
- **Per-user aware**: the admin valve is the base; a user's
  `Filter.UserValves` override (`> 0`) is substituted for that user's requests.
- **Backwards compatible**: no tokens in the system prompt → no-op, payload
  unchanged.
- **Cache-safe**: substitution is deterministic per valve state; between
  requests with unchanged valves the outgoing system prompt is
  byte-identical, so the provider prefix cache is not invalidated. Only an
  admin/per-user valve change alters the output — which is exactly when the
  model should see a new budget.
- **Fail-open**: any unexpected condition logs a warning and forwards the
  payload unchanged.

> The tokens are NOT Open WebUI variables. Open WebUI resolves only its own
> template families (`{{CURRENT_DATE}}`, `{{USER_NAME}}`, `{{USER_GROUPS}}`,
> `{{chat.variables.*}}`, `{{user.variables.*}}`, `{{prompt}}`) and leaves
> any other `{{...}}` token as literal text, so the tokens arrive intact at
> the pipe (verified in `backend/open_webui/utils/payload.py`,
> `resolve_system_prompt`).

### Debugging

Enable `DEBUG_LOG` and each substituted request logs:

```
agent-loop-guard: system-prompt budget tokens replaced=2 (max_calls=15, max_consecutive=4)
```

## Attached-Files Cleanup

Open WebUI injects `<attached_files>` blocks in two places: the
`image_filter` inlet prepends one block with the current turn's images to
the last user message, and the core's `add_file_context()` prepends one
block per stored user message with files. Within a turn the same upload can
be tagged twice (core + filter).

The cleanup (`attached_files_cleanup` filter, valve `ATTACHED_FILES_CLEANUP`)
collapses duplicates **within each
user message** (one message = one turn) and keeps historical messages
byte-stable between turns. Cache-safe: the history prefix stays
byte-identical (deterministic, idempotent, fail-open).

- Dedup is scoped **within a message**, never across messages: a file
  deliberately re-uploaded in a later turn gets a fresh block and stays
  visible.
- Dedup key: **UUID match** plus a **content-hash backstop**: two different
  UUIDs sharing `meta["file_hash"]` also collapse, so a `+` upload never
  shows twice.
- Every **image** tag is re-emitted in a canonical format (`id` + absolute
  `/api/v1/files/{id}/content` URL) so the same image renders identically
  regardless of source (raw bare-UUID form, core relative form, filter
  absolute form).
- **Non-image tags** (PDFs, documents) are never deduplicated nor
  rewritten.

With the image filter at **v2.12.x**, pasted images are announced only in
the turn they are pasted, and the filter converges on the current upload's
UUID — `attached_files_cleanup` collapses the core's per-message block with
the filter's current-turn block in the same message.

See `DESIGN.md` §18 and `filters/image_filter/DESIGN.md` →
"Attached-Files Accumulation" for details, and `EXAMPLE.md` for a
before/after walkthrough.

## Robust SSE forwarding

`_stream` proxies the gateway's raw SSE to Open WebUI, forwarding only
well-formed OpenAI `data: { ... }` chunk events. Everything else is
dropped:

- **SSE comments / keep-alives** (`: heartbeat`) — Open WebUI's pipe
  handler renders any non-`data:` line as chat content, which would desync
  the reasoning deltas.
- **Blank lines** and **`data: [DONE]`** — Open WebUI emits its own closing
  chunk.
- **Any other non-JSON noise**.

Before:

```text
: heartbeat

data: {"id":"1","choices":[{"delta":{"reasoning_content":"let me"}}]}

data: {"id":"1","choices":[{"delta":{"content":"hi"}}]}
data: [DONE]
```

After `_stream` filtering:

```text
data: {"id":"1","choices":[{"delta":{"reasoning_content":"let me"}}]}
data: {"id":"1","choices":[{"delta":{"content":"hi"}}]}
```

Validated against a live long-reasoning stream (1917 events, 0
corruption).

## DeepSeek reasoning forcing

DeepSeek requires `reasoning_content` on **every** assistant message of a
tool-calling history. When Open WebUI executes a tool call, it rebuilds the
assistant `tool_calls` message from stored output items and omits
`reasoning_content` (OpenAI-compatible providers — LiteLLM included — replay
the reasoning without that field). Filter **inlets** do **not** run on
tool-call continuations, but the `request` hook does (Open WebUI 0.13.5);
`deepseek_reasoning_replay` runs there on every provider call, before
`normalize_messages_for_model()` and before the pipe.

This is the **DeepSeek API contract**, not a gateway quirk: LiteLLM itself
warns about it (`transformation.py`, "DeepSeek thinking mode"):

> assistant message is missing `reasoning_content` … A single-space placeholder
> is being injected to satisfy API validation, but the model will receive a
> blank reasoning chain for this turn, which may silently degrade multi-turn
> response quality.

`deepseek_reasoning_replay` forces the field on every outbound payload once
tool-calling is in scope (request `tools` or tool-call history):

- `reasoning_content` is set to `" "` (single space) when missing or empty —
  enough for DeepSeek to keep reasoning, and exactly the placeholder LiteLLM
  would inject anyway (its check treats `""` as absent and warns about it).
- Never touches user/system/tool messages and is deterministic, so the
  provider prefix cache is preserved.

### Replaying the real reasoning text (default on)

The forcing above can only inject a placeholder: Open WebUI discards the real
reasoning text when rebuilding assistant history for OpenAI-compatible
models (`get_reasoning_format` returns `None` — verified in the open-webui
source). `deepseek_reasoning_replay` monkey-patches `get_reasoning_format`
(default: `REPLAY_REASONING_TEXT` on) so pipe models replay the REAL text as
`reasoning_content` (scoped to pipe models, fails open, idempotent). A/B
probe against LiteLLM (`probes/litellm/03_replay_ab.py`): both modes reason
on every continuation (8/8), but with the real text the continuation
reasoning is ~19% richer and continues the previous chain instead of
re-deriving from scratch. Trade-off: depends on Open WebUI private internals
(`middleware.get_reasoning_format`); a future Open WebUI release can break or
supersede it — the filter then degrades to placeholder forcing (rate-limited
warning). Since v2.17.10 that warning is evidence-based: it fires only when
no assistant in the tool-call history carried a `reasoning_content` field
before forcing, the patch was not just installed by this request, and
`thinking` is not disabled.

Validated with the LiteLLM probes in `probes/litellm/` (see `01_toolcall_ab.js`
and its verdict in `probes/litellm/README.md`).

### `thinking` passthrough

`thinking` is a native DeepSeek request parameter and a **user control**: the
user chooses `{"thinking": {"type": "enabled" | "disabled"}}` and the request
propagates that choice as-is. The pipe must not touch it.

Earlier versions stripped `thinking: {"type": "disabled"}` from the outbound
payload, based on the assumption that Open WebUI injects that field on
server-side tool-call continuations. That assumption is **false** — the field
is the user's explicit choice — and the strip silently annulled the user's
option to run the model without reasoning. The strip was removed; the pipe now
forwards `thinking` unchanged (the filter does not touch it).

## Architecture

### Why a Pipe + request filters?

Since Open WebUI's filter `request` hook runs on every provider call
(including tool-call continuations, approval/resume and final-answer
requests), request body transformations belong in self-contained **request
filters**:

| Capability | Request filter (`request`) | Pipe (`pipe`) |
|-----------|:--------------------------:|:-------------:|
| Called on every provider call / tool-call continuation | ✅ | ✅ |
| Analyse tool calls, replace tool result, inject warnings | ✅ | ✅ |
| Remove tools from body (`body["tools"][:]`) | ✅ | ✅ |
| **Manifold** (dynamic model discovery) | ❌ | ✅ |
| **Gateway proxy + prefix stripping** | ❌ | ✅ |
| **SSE stream filtering** | ❌ | ✅ |
| **Skip LLM call / return a string (force-terminate)** | ❌ Must return body | ✅ (future admin-only escape hatch) |

The pipe remains for the capabilities only a Pipe provides: manifold model
discovery, direct `httpx` gateway proxy with templated headers/auth, SSE
filtering, and the possible future hard force-terminate (admin-only valve,
default `False`). The request transformations run in filters before the pipe.

### Router bypass

The pipe is a **custom router** — it does not pass through Open WebUI's
`routers/openai.py` or `routers/ollama.py`. It makes direct HTTP requests
to the gateway via `httpx.AsyncClient`:

- ✅ Full control over headers, auth, and body modifications
- ✅ Gateway-agnostic (LiteLLM, OpenAI-compatible proxies)
- ✅ Shared connection pool across requests/tool-call iterations (no
  per-request handshake), stream read timeout (5 min safety net), and
  gateway error bodies logged (v2.17.4+)
- ❌ `ENABLE_FORWARD_USER_INFO_HEADERS` has no effect (solved via
  `GATEWAY_CUSTOM_HEADERS` templates)

## Compatibility

Validated against Open WebUI **0.13.5** + LiteLLM (`http://litellm.private`)
+ DeepSeek **v4 flash/pro** (Claude Haiku 4.5 is exposed by the gateway but
not validated with this stack):

- LiteLLM emits standard OpenAI-compatible responses: `reasoning_content` in
  both non-stream messages and stream deltas — no field normalization
  needed (the Bifrost-specific `reasoning`/`reasoning_details` handling was
  removed in v2.17.0).
- LiteLLM warns when a tool-call continuation replays an assistant without
  `reasoning_content` (blank reasoning chain) — the reasoning replay filter's
  forcing step exists for exactly that.

### Open WebUI 0.13.5

Source-level audit against Open WebUI **0.13.5** (`926f826`): no hard
interface break in the main path — pipe dispatch, user valves, model dicts,
`get_reasoning_format` (the replay patch), `Config`/`Files` APIs, event
emitter, and SSE framing are unchanged. See
[`COMPATIBILITY.md`](./COMPATIBILITY.md) for the full audit and the
behavioral caveats introduced in 0.13.x (built-in tool-repetition stop,
inlet filters on continuations, tool-search/`call_tool` bypassing
`TOOL_BLOCKLIST`, and the replay-watchdog false positive). A live staging
smoke test is still recommended before rollout.

## File Layout

```
pipes/agent_loop_guard/
├── README.md              ← This file
├── COMPATIBILITY.md       # Open WebUI 0.13.5 compatibility audit
├── RISKS.md               # 0.13.5 risk register (per-risk decisions)
├── DESIGN.md              # Full design document (reference)
├── EXAMPLE.md             # Before/after walkthrough
├── agent_loop_guard.py    # Single-file pipe (manifold + transport)
└── tests/                 # Pipe transport tests (+ README)

filters/
├── attached_files_cleanup/
│   ├── attached_files_cleanup.py
│   ├── README.md
│   └── tests/
├── deepseek_reasoning/
│   ├── deepseek_reasoning_replay.py
│   ├── deepseek_thinking_default_off.py
│   ├── deepseek_reasoning_effort_filter.py
│   ├── README.md
│   └── tests/
└── tool_call_guard/
    ├── tool_call_guard.py
    ├── README.md
    └── tests/
```

Each Open WebUI Function is a single self-contained Python file because
Open WebUI stores each function as one source blob and executes it standalone
(`exec`). No sibling imports, no `__init__.py`, no package.

## License

MIT
