# Agent Loop Guard — Open WebUI 0.13.5 risk register

Working document for the risks identified in the
[0.13.5 compatibility audit](./COMPATIBILITY.md). Each risk has its own
section so it can be decided, fixed, and closed independently.

**Baseline:** the pipe was last validated against Open WebUI **0.11.1**.
**Target:** Open WebUI **0.13.5** (`926f826`).

## How to use this file

- Work one risk at a time; update **Status**, **Decision**, and the
  **Decision log** in its section.
- Keep the code references short (`file:line` is against the vendored
  `open-webui/` clone at v0.13.5).
- A risk is **Closed** only when its acceptance criteria are met (test
  added, doc updated, or explicit "accepted, no action" recorded).
- Status values: `Open`, `In progress`, `Mitigated`, `Accepted`, `Closed`.

## Summary

| ID | Risk | Trigger | Priority | Status | Decision |
|---|---|---|---|---|---|
| ALG-R01 | `TOOL_BLOCKLIST` can be bypassed via `search_tools`/`call_tool` | `ENABLE_TOOL_SEARCH=true` | High (conditional) | Accepted | Accept: keep `ENABLE_TOOL_SEARCH=false`; blocklist is not a security boundary |
| ALG-R02 | A guarded `call_tool` batch loses all batch results; call budget undercounts sub-calls | `ENABLE_TOOL_SEARCH=true` | Medium (conditional) | Accepted | Accept: keep `ENABLE_TOOL_SEARCH=false`; budget counts provider calls |
| ALG-R03 | Open WebUI's built-in repeated-failure stop preempts the pipe's loop guard | Native tool calling (default) | Medium | Accepted | Accept: OWUI owns failed retries; pipe covers successful repeats and budget |
| ALG-R04 | `request` hook runs on every continuation (inlets do not) | Filters defining `request` | Low | Accepted | No action for shipped filters; document |
| ALG-R05 | Replay-effectiveness watchdog false positives | `REPLAY_REASONING_TEXT=true` (default) | Low | Closed | Evidence-based watchdog validated live (v2.17.10) |
| ALG-R06 | Hard iteration cap raised from 256 to 1024 | Pipe disabled / `MAX_TOOL_CALLS_PER_TURN=0` | Medium | Accepted | Not applicable: every model call goes through the pipe |
| ALG-R07 | Pipes gated by `ENABLE_FUNCTIONS` instead of `ENABLE_PLUGINS` | Explicit `ENABLE_FUNCTIONS=false` | Low | Accepted | No action; document |
| ALG-R08 | Assistant message shape changes in `convert_output_to_messages` | Always | Info | Accepted | No action; monitor |

No risks remain open. R01, R02, R03, R04, R06, R07 and R08 are accepted;
R05 was mitigated in v2.17.10 and validated live on 2026-12-10.

## Prefix-cache impact

Provider prefix caching requires the messages **before the new suffix** to
be byte-identical between requests. Assessed per risk:

| ID | Ongoing prefix-cache impact? | Why |
|---|---|---|
| ALG-R01 | One-time, deterministic | Enabling tool search changes the system prompt (`<available_tools>`) and the tool array once. The deferred set is sorted/deterministic and the blocklist filtering is deterministic, so there is no per-iteration churn. |
| ALG-R02 | Edge case | Batch replay is deterministic while `provider_function` / `provider_batch` survive in the stored `output` (they do). A partial batch or approval pause can drop members differently between requests, changing the assistant tool-call boundary. |
| ALG-R03 | No | `final_answer_payload()` appends a user message at the **end**; the earlier prefix is unchanged. The blocked-call error is a new tool result, not a rewrite of history. |
| ALG-R04 | Conditional, not current filters | OWUI now calls the `request` hook on every continuation. The filters shipped here only define `inlet`, so they are unaffected. A third-party `request` hook that injects non-deterministic content can change the prefix per iteration. |
| ALG-R05 | No | Logging only. |
| ALG-R06 | No | Iteration limit only; no payload change. |
| ALG-R07 | No | Feature gate only; no payload change. |
| ALG-R08 | One-time | `content=None` (vs `""`) and the new message fields change the serialized history once at the upgrade boundary; stable afterwards. |

Adjacent observation, not in the register: the replay patch is installed on
the first `pipe()` call. On the **first request after a process start**,
`process_chat_payload` may rebuild history without the patch; later requests
replay the real reasoning. That can cause a one-time prefix difference per
process restart. It is pre-existing (also 0.11.1), not a 0.13.5 change.

The pipe's own transforms are deterministic per valve state:
attached-files cleanup, budget-token substitution, and the single-space
`reasoning_content` placeholder. The guard's result replacement intentionally
changes one outbound request when it fires and is not persisted; a following
iteration replays the real tool result (pre-existing behaviour).

---

## ALG-R01 — `TOOL_BLOCKLIST` can be bypassed via `search_tools`/`call_tool`

**Status:** Accepted · **Priority:** High when tool search is enabled, none
otherwise · **Decision:** Accept: keep `ENABLE_TOOL_SEARCH=false`; blocklist is not a security boundary

### What changed in 0.13.5

Tool search is a new, opt-in subsystem (`ENABLE_TOOL_SEARCH`, default
`false`, `config.py:2284`). When enabled:

- `apply_tool_search()` runs **before** the pipe. It computes `deferred`
  from the full `tools_dict` (spec JSON larger than
  `chat.tool_search.defer_threshold`, default 400 bytes, unless matched by
  `always_loaded`) (`utils/tool_search.py:42-70`);
- deferred tools are removed from the provider `body["tools"]` array and
  listed in an `<available_tools>` system message when
  `chat.tool_search.list_tools` is true (default) (`utils/tool_search.py:107-121`);
- two hidden builtins are added to the authoritative tool map
  `metadata["tools"]`: `search_tools` and `call_tool`
  (`utils/tool_search.py:122-167`);
- `search_tools` searches **only** `metadata["deferred_tools"]` and returns
  full definitions (`tools/builtin.py:4211-4247`); an exact tool name wins
  outright;
- `call_tool` arguments name a target tool and its params; middleware
  unwraps it and resolves the target against `metadata["tools"]` — it does
  **not** check `body["tools"]` or whether the target was deferred
  (`utils/tool_search.py:209-235`, `middleware.py:3221`);
- `metadata["tools"]` — not `body["tools"]` — is what
  `resolve_tool_call()` / `execute_tool_call()` consult.

### Why it matters to the guard

`_apply_tool_blocklist()` (`filters/tool_call_guard/tool_call_guard.py`) only
removes names from `body["tools"]`. In 0.11.1 the model could not see a blocked tool, so
the blocklist was effectively advisory but not reachable in normal use. In
0.13.5 with tool search on, the model can discover the blocked tool through
`search_tools` and invoke it through `call_tool`; execution will find it in
`metadata["tools"]`.

### Impact if unchanged

Only when `ENABLE_TOOL_SEARCH=true`. `TOOL_BLOCKLIST` becomes a UI-surface
filter, not an enforcement boundary:

- a blocked tool that was **deferred** is listed in `<available_tools>`
  (default `list_tools=true`) and searchable via `search_tools`, so the
  model can name it directly in `call_tool`;
- a blocked tool that was **not** deferred is not listed anywhere, but
  `call_tool` still accepts its name if the model knows it (history,
  prompt, prior turns);
- a model or a prompt injection can therefore still execute a blocked tool.

With tool search off (default), behavior matches 0.11.1: the model only
knows the names in `body["tools"]`.

### Options

1. **Accept and document.** Treat the blocklist as "hide from the model",
   not as a security control. Lowest effort; requires a doc warning.
2. **Harden against the dispatcher.** Remove blocked names from the nested
   `__metadata__["tools"]` dict in place. `dispatch_chat_completion()`
   shallow-copies metadata, but the nested `tools` dict is shared with
   middleware, so popping a key affects execution and discovery.
   Also consider `metadata["deferred_tools"]` and the generated
   `<available_tools>` message.
3. **Disable tool search for pipe models.** Operational workaround, no code
   change.

**Chosen:** option 1, conditional on the feature remaining disabled. This
deployment does not enable `ENABLE_TOOL_SEARCH`, so behaviour is unchanged.
If the feature is ever enabled, this decision is void: re-open the risk and
harden the blocklist (or keep tool search off for pipe models).

**Justification:** the risk only exists when tool search is on; keeping the
feature off avoids it entirely. `TOOL_BLOCKLIST` is used as a model-surface
hint, not as an access-control boundary, and enabling tool search would
require hardening the pipe against `metadata["tools"]` first.

### Acceptance criteria / tests

- A test proves whether mutating `__metadata__["tools"]` in the pipe is
  visible to middleware (live staging or a focused integration test).
- With the chosen option, `call_tool` targeting a blocked name returns
  "Tool ... is not available" (or the limitation is documented).
- `search_tools` does not return blocked definitions (if hardening).

### Decision log

- 2026-12-10 — Risk identified. Decision pending.
- 2026-12-10 — Accepted (option 1). Tool search stays off; `TOOL_BLOCKLIST`
  is documented as a model-surface hint, not an enforcement boundary.
  Re-open before enabling `ENABLE_TOOL_SEARCH`.

---

## ALG-R02 — `call_tool` batches: whole-batch replacement and budget undercount

**Status:** Accepted · **Priority:** Medium when tool search is enabled ·
**Decision:** Accept: keep `ENABLE_TOOL_SEARCH=false`; budget counts provider calls

### What changed in 0.13.5

`split_tool_call_batches()` expands one provider `call_tool` into N staged
calls tagged with `provider_batch` (`utils/tool_search.py:171-206`). Each
staged call is then unwrapped by `resolve_tool_call()` and validated against
its **target** schema, and `tool_repetition_error()` is evaluated per
resolved sub-call. On replay, `merge_tool_call_batches()` collapses the N
results back into **one** assistant tool call and **one**
`function_call_output` containing `{"results": [...]}`
(`utils/misc.py:394-456`).

### Why it matters to the guard

- `_analyse()` counts the merged `call_tool` as **one** call, so
  `MAX_TOOL_CALLS_PER_TURN` measures provider calls, not executed sub-calls.
- When the guard fires, `tool_call_guard.request()` replaces the last
  `role="tool"` message (`filters/tool_call_guard/tool_call_guard.py`). With a merged batch that message holds
  **all** sub-results, so replacing it discards the entire batch's work.

### Impact if unchanged

Only with tool search on. The guard keeps its safety effect (the model is
told to stop), but the "preserve already-collected results" design promise
is broken for batches, and the per-turn budget can be much higher than the
valve suggests (e.g. 15 `call_tool` calls × 10 sub-calls each).

### Options

1. **Accept and document.** State that budget units are provider calls.
2. **Count sub-calls.** Parse `call_tool` arguments / `provider_batch`
   metadata in `_analyse()` and count each sub-call toward the budget. More
   faithful, more code, coupled to the dispatcher format.
3. **Partial result rewrite.** When replacing a merged batch result, keep
   the JSON `{"results":[...]}` shape and replace only the last entry. Most
   faithful, but tightly coupled to Open WebUI's private format.
4. **Disable tool search for pipe models.** Operational workaround.

**Chosen:** option 1, conditional on the feature remaining disabled. With
tool search off, one provider call is one execution and the guard keeps the
full results. The provider-call budget unit is documented for any future
enablement; counting sub-calls or partial rewriting is deferred until then.

**Justification:** batch semantics do not exist while tool search is off;
the natural budget unit is therefore the provider call. Counting sub-calls
or rewriting Open WebUI's private `{"results": [...]}` format would add
complexity and coupling for a feature this deployment does not use.

### Acceptance criteria / tests

- Unit test: a history with a merged `call_tool` batch triggers the guard
  at the intended budget and does not silently drop unrelated results
  (according to the chosen option).
- Doc states the budget unit (provider calls vs sub-calls).

### Decision log

- 2026-12-10 — Risk identified. Decision pending.
- 2026-12-10 — Accepted (option 1). Tool search stays off; the guard keeps
  one-call/one-result semantics. Budget is documented in provider calls.
  Re-open before enabling `ENABLE_TOOL_SEARCH`.

---

## ALG-R03 — Built-in repeated-failure stop preempts the pipe's loop guard

**Status:** Accepted · **Priority:** Medium · **Decision:** Accept: OWUI owns failed retries; pipe covers successful repeats and budget

### What changed in 0.13.5

`utils/tool_calling.py` is new. `tool_repetition_error()`
(`utils/tool_calling.py:299`) blocks the **third** identical call after two
consecutive failures. When a round is blocked, `stop_reason` is set and
`final_answer_payload()` (`utils/tool_calling.py:335`) appends a user
message and sets `tool_choice="none"` before the next call.

### Why it matters to the guard

`_analyse()` (`filters/tool_call_guard/tool_call_guard.py`) scans backwards from the end of
`messages` and stops at the first `role="user"`. On the forced final-answer
request the appended user message is the last message, so the pipe sees no
tool history and does not block. Open WebUI's own error message reaches the
model instead of the pipe's loop message, and the status pill is not shown
for that request.

### Impact if unchanged

- Repeated **successful** calls: unchanged; the pipe fires at
  `MAX_CONSECUTIVE_TOOL_CALLS`.
- Repeated **failing** calls: Open WebUI stops at the 3rd attempt
  regardless of the pipe valve. Raising `MAX_CONSECUTIVE_TOOL_CALLS` above 3
  has no effect for failures; lowering it below 3 can still fire earlier
  only if the pipe sees the history before the forced final request (it
  usually will not).
- The user-facing diagnosis is Open WebUI's generic
  "the same tool call failed twice" instead of the pipe's guard message.

### Options

1. **Accept and document.** The guard remains a safety net for successful
   loops; Open WebUI owns failed-retry policy. Update the valve description.
2. **Align the valve semantics.** Rename/document `MAX_CONSECUTIVE...` as
   applying to successful calls; keep the hard cap at 3 for failures.
3. **Remove the pipe's failed-call counting.** Avoids implying a threshold
   the pipe cannot enforce. Not necessary unless R03 becomes confusing.

**Chosen:** option 1. Open WebUI owns the failed-retry policy; the pipe's
loop guard remains the safety net for successful repeats and the per-turn
budget. README updated to describe the effective scope of
`MAX_CONSECUTIVE_TOOL_CALLS`.

### Acceptance criteria / tests

- Live staging test with a tool that always fails: confirm the 3rd call is
  blocked by Open WebUI and identify the exact user/model-visible messages.
- README/valve description explains the failure cap.

### Decision log

- 2026-12-10 — Risk identified. Decision pending.
- 2026-12-10 — Accepted (option 1). No pipe code change; documented in the
  component README. Failed identical retries are Open WebUI's policy; the
  pipe covers successful repeats and the per-turn budget.
- Follow-up (non-blocking): the admin UI `Field` description in the
  `tool_call_guard` filter carries the wording about successful repeats
  (Open WebUI owns failed-retry policy).

---

## ALG-R04 — `request` hook runs on every tool-call continuation (inlets do not)

**Status:** Accepted · **Priority:** Low · **Decision:** No action for shipped filters; document

### What changed in 0.13.5

In 0.11.1 the tool loop only ran `filter_type="stream"` filters on
continuation chunks; there was no `request` hook call in the loop. v0.13.5
adds `process_filter_functions(..., filter_type="request", ...)` at:

- `middleware.py:3024` — initial request, after tools/files/RAG and before
  the pipe;
- `middleware.py:3327` — approval/resume path;
- `middleware.py:6326` and `6538` — every tool-call continuation, before
  the pipe.

`process_filter_function()` dispatches by hook name:
`handler = getattr(function_module, filter_type, None)`
(`utils/filter.py:161-169`). With `filter_type="request"` it calls the
filter's **`request`** method, **not** `inlet`. The initial `inlet` still
runs once per user request (`middleware.py:2426`). Therefore a filter only
participates in tool-call continuations if it defines a `request` method.

### Why it matters to the pipe

- The filters in this repository (`image_filter`, `rag_default_off`,
  `rag_enable`, both DeepSeek filters) implement only `inlet`. They are
  **not** called on continuations; the pipe README's statement that
  "filter inlets do not run on tool-call continuations" is still correct.
- `payload_inspector` defines `request`. It runs on every continuation, but
  it is a passthrough (logs and a status preview only, no payload
  mutation), so it has no cache or guard impact.
- The generic risk is a third-party filter whose `request` hook injects
  non-deterministic content or mutates history. That changes the prefix on
  every iteration and changes what `_analyse()` / `_apply_tool_blocklist()`
  see.

### Impact if unchanged

For the filters shipped in this repository: **none**. For third-party
filters with a `request` hook: depends on whether that hook is
deterministic. This risk does **not** require changing
`ATTACHED_FILES_CLEANUP`; the earlier duplicate-attachments concern came
from mistakenly assuming inlets rerun on continuations.

### Options

1. **Accept and document.** Clarify that `request` is the continuation
   hook and `inlet` is once-per-request. Audit third-party filters that
   define `request`.
2. **Fix the offending filter**, not the pipe, if a `request` hook injects
   non-deterministic content.
3. **Optional diagnostic.** `payload_inspector` with
   `tap_point="request"` already dumps the payload on every continuation,
   which is useful to verify what a `request` filter changed.

### Acceptance criteria / tests

- Confirm by log/instrumentation that an `inlet`-only filter is not called
  on a continuation.
- Confirm `payload_inspector(request)` logs on each continuation and returns
  the body unchanged.
- Documentation states the hook distinction.

### Decision log

- 2026-12-10 — Risk identified as "request inlets run on continuations".
- 2026-12-10 — Corrected after tracing `filter_type="request"`: OWUI calls
  the `request` hook, not `inlet`. Current filters are unaffected.
- 2026-12-10 — Accepted: the only shipped filter with `request` is
  `payload_inspector` (passthrough, no payload change). No pipe change;
  residual risk is limited to third-party `request` hooks.

---

## ALG-R05 — Replay-effectiveness watchdog false positives

**Status:** Closed · **Priority:** Low · **Decision:** Evidence-based watchdog validated live (v2.17.10)

### What changed in 0.13.5

`convert_output_to_messages()` now emits `reasoning_content=""` on a
tool-call assistant message when `reasoning_format ==
"reasoning_content"` and no reasoning was stored (`utils/misc.py:513-515`).

### Why it mattered

`_force_reasoning_content_on_assistant()` treats `""` as missing and
replaces it with `" "`, incrementing `forced`. The old watchdog warned when
`forced > 0` on a tool-call history and concluded the monkey patch was
ineffective. But `forced` also counted:

- tool-call turns where the model legitimately produced no reasoning
  (`thinking: disabled`, non-reasoning models);
- plain assistant messages in the history that never had reasoning;
- the first request after the patch was installed, whose history was
  rebuilt before installation.

### Fix (v2.17.10)

The watchdog is now evidence-based:

- a pre-force snapshot (`_reasoning_replay_snapshot`) counts assistants,
  tool-call assistants, assistants already carrying a `reasoning_content`
  key (including the explicit `""`), and real non-empty reasoning;
- the warning fires only when the replay valve is on, the patch is active,
  it was **not** installed by this request, `forced > 0`, the history has
  tool calls, `thinking` is not disabled, and **no** assistant carried the
  field before forcing;
- the first request that installs the patch is skipped (known transient);
- the log line now reports `forced`, `tool_call_assistants`, and
  `real_reasoning`.

No payload or guard behaviour changed.

### Live evidence (2026-12-10, deepseek-v4-flash)

- First continuation after enabling: patch installed mid-request,
  `forced=3`, old watchdog warned. Transient; now suppressed.
- Second request: `forced=4` (first turn's tool calls plus the plain
  greeting). It did not warn only because the 5-minute rate limiter was
  armed; without it, this was a false positive. The tool-call assistants
  carried the explicit `""` field, so the new evidence check suppresses it.
- Real `smart_fetch_url` continuation: `forced=0`, last assistant
  `reasoning_content` was real text (42 chars: "The user asks to fetch
  http://example.com."). The patch works.

### Tests

`tests/test_replay_watchdog.py` (8 tests) covers the snapshot, thinking
disabled, newly installed, patch inactive, no forced messages, no tool-call
history, valve off, and the warning/no-warning matrix. Full suite:
**109 passed**.

### Live validation after redeploy (2026-12-10)

v2.17.10 deployed; same two-turn flow with `deepseek-v4-flash`:

- first tool continuation: `forced=3`, **no** watchdog warning (patch
  installed by the request / newly installed path);
- second turn: `forced=4`, **no** warning (the tool-call assistants already
  carried the explicit `""` field; the old watchdog would have warned);
- real `smart_fetch_url` continuation: `forced=0`, last assistant
  `reasoning_content` real text (`len=12`, `"Simple call."`);
- no `replay_effectiveness_watchdog` line in the whole window.

A genuine failure (no assistant carries the field and the patch is active,
not newly installed, thinking enabled) still warns; covered by unit tests.
Re-open if a future Open WebUI release changes the field shape.

### Decision log

- 2026-12-10 — Risk identified. Decision pending.
- 2026-12-10 — Live logs confirm the false positive; real reasoning is
  replayed on continuations (`forced=0`, len=42).
- 2026-12-10 — Mitigated in v2.17.10 with an evidence-based watchdog and
  unit tests.
- 2026-12-10 — Closed after live validation: no false-positive warnings on
  the first continuation, second turn, or real tool continuation.

---

## ALG-R06 — Hard iteration cap raised from 256 to 1024

**Status:** Accepted · **Priority:** Medium · **Decision:** Not applicable: every model call goes through the pipe

### What changed in 0.13.5

`CHAT_RESPONSE_MAX_TOOL_CALL_ITERATIONS` default is now **1024**
(`env.py:1086`), up from **256** in 0.11.1.

### Why it matters to the pipe

The pipe is the early stop. If it is disabled, fails open, or is configured
with `MAX_TOOL_CALLS_PER_TURN=0`, Open WebUI is the only ceiling — and that
ceiling is now 4× higher.

### Impact if unchanged

No impact while the guard is active. In a misconfiguration or failure
scenario, a runaway can burn ~4× more tokens/time before Open WebUI stops
it.

### Options

1. **Accept and document.** Recommend an explicit
   `CHAT_RESPONSE_MAX_TOOL_CALL_ITERATIONS` (e.g. 64) as defense-in-depth.
2. **Add a startup hint.** The pipe cannot read the env var reliably from
   the function sandbox; logging it is not guaranteed. Not recommended.
3. **Keep a non-zero default budget.** Already the case
   (`MAX_TOOL_CALLS_PER_TURN=15`).

**Chosen:** accept as not applicable. Every model call goes through the
pipe, so `MAX_TOOL_CALLS_PER_TURN` (default 15) is always in front of the
1024-iteration ceiling. The risk only returns if the pipe is bypassed or
disabled.

### Acceptance criteria / tests

- README states the 1024 default and the defense-in-depth recommendation.
- Ops runbook documents the env var.

### Decision log

- 2026-12-10 — Risk identified. Decision pending.
- 2026-12-10 — Accepted as not applicable: all model calls go through the
  pipe, so the pipe's per-turn budget is always in front of Open WebUI's
  1024-iteration ceiling. Re-open if the pipe is bypassed or disabled.

---

## ALG-R07 — Pipes gated by `ENABLE_FUNCTIONS`

**Status:** Accepted · **Priority:** Low · **Decision:** No action; document

In 0.13.5 the pipe registry is gated by `ENABLE_FUNCTIONS`
(`env.py:1186`), derived as `ENABLE_PLUGINS and ENABLE_FUNCTIONS` (default
`True`). Deployments that only set `ENABLE_PLUGINS` are unaffected; an
explicit `ENABLE_FUNCTIONS=false` disables all pipes. No code change
needed; mention it in deployment docs.

---

## ALG-R08 — Assistant message shape changes in `convert_output_to_messages`

**Status:** Accepted · **Priority:** Info · **Decision:** No action; monitor

Tracked because the pipe forwards messages verbatim. v0.13.5 changes:

- `content=None` on tool-call assistant messages (pipe ignores content);
- `reasoning_content=""` on reasoning-format tool-call turns (pipe
  normalizes to `" "`);
- optional `reasoning_items` / `reasoning_details` (only with encrypted
  reasoning; Chat Completions gateways targeted by the pipe do not emit
  `encrypted_content`);
- `reconcile_tool_pairs()` / `merge_tool_call_batches()` (guarded results
  remain paired).

No functional impact found. Re-open if a gateway rejects an unknown
message field or if a live trace shows `reasoning_items` in a pipe payload.

---

## Pre-existing caveats (not 0.13.5 regressions)

Listed to avoid misattributing them to the upgrade. No action planned here.

- **Stateful Responses API.** `ENABLE_RESPONSES_API_STATEFUL` already
  existed in 0.11.1 and is incompatible with a Chat Completions pipe:
  continuations use `previous_response_id` and only the current output
  messages (`middleware.py:6186-6190`). Keep it off for pipe models.
- **File content-hash backstop.** `FileModel.hash` and
  `update_file_hash_by_id()` already existed in 0.11.1. Uploads write
  `meta["file_hash"]`; knowledge/retrieval rehash writes the `hash` column,
  so those files fall back to UUID-only dedup. Fail-open and limited to the
  content-hash backstop for images.

---

## Verified while auditing (no follow-up needed)

- Pipe dispatch, `__user__["valves"]`, `__metadata__`,
  `__event_emitter__`, `__request__` — unchanged.
- `get_reasoning_format` signature and `None` default for OpenAI-compatible
  models — unchanged; the replay patch still applies to pipe models.
- `Config.get("webui.url")`, `Files.get_file_by_id`, event
  `notification`/`status`, SSE passthrough — unchanged.
- Budget tokens survive Open WebUI prompt resolution — unchanged.
- Unit suite against v0.13.5: **97 passed** (8 replay tests exercise the
  real `convert_output_to_messages`).
