# Agent Loop Guard — Open WebUI 0.13.5 compatibility audit

Scope: `agent_loop_guard.py` v2.17.9 against Open WebUI **v0.13.5**
(historical pre-split audit; v3.0.0 keeps only Manifold + Transport, while
the request transformations moved to the three request filters)
(commit `926f826`, `package.json` → `0.13.5`), compared with the previously
validated **v0.11.1**.

Method:

- cloned `open-webui` at tag `v0.13.5` into `open-webui/` (git-ignored
  subrepo) and `git fetch`ed `v0.11.1` for diffs;
- traced every Open WebUI interface the pipe uses (pipe dispatch, valves,
  model dicts, message reconstruction, reasoning format, file/config APIs,
  event emitter, SSE handling);
- ran the pipe's unit suite against the **real** v0.13.5
  `convert_output_to_messages()` (see `probes/litellm/owui_misc_stub.py`).

## Verdict

**No hard interface break found in the main path.** The pipe still loads,
discovers models, receives user valves, is called on every tool-call
iteration, proxies the gateway, and its reasoning-replay monkey patch still
has the exact shape it expects. The full unit suite passes (97 tests), and
the 8 replay tests exercise the **real** v0.13.5
`convert_output_to_messages()` (via `probes/litellm/owui_misc_stub.py`).

There are **behavioral changes and edge cases** that should be known before
declaring the deployment fully validated (live smoke test still recommended).
Per-risk decisions and follow-up work are tracked in
[`RISKS.md`](./RISKS.md).

## Interfaces verified

| Pipe assumption | v0.13.5 reality | Status |
|---|---|---|
| `pipe(body, __user__, __metadata__, __event_emitter__, __request__)` | same params built in `backend/open_webui/functions.py:196-270` | ✅ |
| `self.valves` replaced with stored admin valves per request | `functions.py:53-70` | ✅ |
| User valves under `__user__["valves"]` as `Pipe.UserValves` (now `Filter.UserValves` on `tool_call_guard`) | `functions.py:205-214` | ✅ |
| Pipe model dict: `owned_by="openai"`, truthy `pipe` key | `functions.py:72-151`; workspace models inherit them in `utils/models.py:265-292` | ✅ |
| `open_webui.utils.middleware.get_reasoning_format(model)` | `utils/middleware.py:1960`; still returns `None` for pipe models (the patch's trigger) | ✅ |
| Hard-coded `backend/open_webui/utils/middleware.py` call sites call the module global (patch effective) | 9 call sites, all in `middleware.py` | ✅ |
| `open_webui.models.config.Config.get("webui.url")` | `models/config.py:144` | ✅ |
| `open_webui.models.files.Files.get_file_by_id()` + `meta["file_hash"]` | `models/files.py:153`, upload path still writes `meta.file_hash` (`routers/files.py:439-458`) | ✅ |
| `notification` / `status` events | `socket/main.py:1677`, shared-event handling unchanged | ✅ |
| Raw OpenAI SSE chunks from `_stream` | `functions.py` still forwards `data:` lines and appends its own finish/`[DONE]` | ✅ |
| `{{MAX_TOOL_CALLS_PER_TURN}}` / `{{MAX_CONSECUTIVE_TOOL_CALLS}}` survive Open WebUI prompt resolution | `utils/payload.py:36-61` only substitutes its own token families | ✅ |

The monkey patch was also exercised against the **real** v0.13.5
`get_reasoning_format` extracted from source:

```text
pipe model          -> reasoning_content
workspace pipe      -> reasoning_content
plain openai model  -> None
ollama              -> thinking
llama.cpp           -> reasoning_content
vllm                -> reasoning
```

## Behavioral changes / risks

Each item below has a tracked entry in [`RISKS.md`](./RISKS.md) with status,
options, acceptance criteria, and a decision log.

### 1. `TOOL_BLOCKLIST` is bypassable when tool search is enabled (new in 0.13.x)

v0.13.5 can defer large tool schemas behind `search_tools` + `call_tool`
(`utils/tool_search.py:85`), opt-in via `ENABLE_TOOL_SEARCH` (default
`False`, `config.py:2284`). The authoritative tool map used by
`resolve_tool_call()` / `execute_tool_call()` is `metadata["tools"]`
(`middleware.py:3221`), not `body["tools"]`. The pipe's blocklist only
filters `body["tools"]`, so when tool search is on, a blocked tool can be
discovered through `search_tools` and invoked through `call_tool`.

Related: a `call_tool` batch is replayed as **one** tool call + **one**
combined tool result (`utils/misc.py:394`, `merge_tool_call_batches`), so
when the guard replaces the last tool result it discards the whole batch's
results, not one call's result.

Suggested hardening (not applied): when blocking, also remove the names
from the nested `__metadata__["tools"]` map. `dispatch_chat_completion()`
shallow-copies metadata, but the nested `tools` dict is shared with the
middleware, so an in-place removal affects execution and tool discovery
too.

**Accepted (ALG-R01/R02).** This deployment keeps
`ENABLE_TOOL_SEARCH=false`, so the dispatcher path is not active.
`TOOL_BLOCKLIST` is documented as a model-surface hint, not an enforcement
boundary, and `MAX_TOOL_CALLS_PER_TURN` counts provider calls (a `call_tool`
batch would be one unit). Both decisions are conditional on keeping the
feature off; re-open the risks before enabling it.

### 2. Open WebUI now has its own repetition stop (0.13.x)

`tool_repetition_error()` (`utils/tool_calling.py:299`) blocks the **third**
identical call after two consecutive failures; on stop, `final_answer_payload()`
appends a user message and sets `tool_choice="none"`
(`utils/tool_calling.py:335`). Consequences:

- failing repeated calls are stopped by Open WebUI before the pipe's
  default `MAX_CONSECUTIVE_TOOL_CALLS=4`, so the pipe's loop notification
  may not be shown in that case;
- on the forced final-answer request the appended user message is the last
  message, so `_analyse()` deliberately sees no tool history (the guard is
  not needed there — tools are disabled).

Successful repeated calls are unaffected and still hit the pipe.

**Accepted (ALG-R03).** Open WebUI owns the failed-retry policy; the pipe
covers successful repeats and the per-turn budget. The effective scope of
`MAX_CONSECUTIVE_TOOL_CALLS` is documented in the component README. No pipe
code change. See [`RISKS.md`](./RISKS.md) → ALG-R03.

### 3. The `request` hook now runs on tool-call continuations (inlets do not)

v0.11.1 only ran `filter_type="stream"` on continuation chunks; it had no
`request` hook call in the tool loop. v0.13.5 calls
`process_filter_functions(..., filter_type="request", ...)` at
`middleware.py:3024` (initial request), `3327` (approval/resume), and
`6326`/`6538` (every tool-call continuation). `process_filter_function()`
dispatches by hook name, so this runs the filter's **`request`** method,
not `inlet` (`utils/filter.py:161-169`). The initial `inlet` still runs
once per user request (`middleware.py:2426`).

The pipe's README statement that filter inlets do not run on continuations
remains correct. The filters shipped here (`image_filter`, `rag_default_off`,
`rag_enable`, both DeepSeek filters) only define `inlet`, so they are not
called on continuations. `payload_inspector` defines `request`; it runs on
every continuation but is a passthrough (logs/status only, no payload
change). A third-party `request` hook that injects non-deterministic
content or mutates history is the generic cache/behavior risk.

### 4. `convert_output_to_messages()` changes (real v0.13.5 code)

Verified in `utils/misc.py:459`:

- tool-call assistant messages now carry `content=None` (v0.11.1: `""`).
  The pipe never depends on assistant `content`, so this is safe;
- when `reasoning_format == "reasoning_content"`, a tool-call assistant
  with no stored reasoning is emitted with `reasoning_content=""`
  (`utils/misc.py:513-515`). The pipe normalizes it to `" "` as intended;
- new `reasoning_items` (encrypted reasoning) and `reasoning_details`
  fields may be added on `raw=True` (`utils/misc.py:630-632`). The pipe
  forwards them unchanged; Chat Completions gateways targeted by the pipe
  do not normally emit `encrypted_content`, so this is theoretical;
- `reconcile_tool_pairs()` / `merge_tool_call_batches()` may drop
  unpaired calls and merge `call_tool` batches. Guarded tool results remain
  paired and are not dropped.

### 5. Replay-effectiveness watchdog can false-positive

With `REPLAY_REASONING_TEXT` on, the old watchdog warned whenever
`forced > 0` on a tool-call history. `forced` counts **every** assistant
message that lacks a non-empty `reasoning_content` — including plain
assistant messages, tool-call turns where the model legitimately produced
no reasoning (`thinking: disabled`, non-reasoning models), and the first
request after the patch is installed. v0.13.5 makes the empty field
explicit on every tool-call turn, so the warning could appear while the
patch was working.

**Mitigated and validated live (ALG-R05, v2.17.10).** The watchdog is now
evidence-based: it snapshots the assistants before forcing and warns only
when the patch is active, was not installed by this request, `thinking` is
not disabled, and **no** assistant carried a `reasoning_content` field
(including `""`) before forcing. Unit tests cover the warning/no-warning
matrix. Live logs on v2.17.10 (2026-12-10) show no false-positive warnings
on the first continuation (`forced=3`), the second turn (`forced=4`), or
the real `smart_fetch_url` continuation (`forced=0`, real reasoning).

### 6. `MAX_TOOL_CALL_ITERATIONS` default changed

`CHAT_RESPONSE_MAX_TOOL_CALL_ITERATIONS` default is now **1024**
(`env.py:1086`), up from **256** in v0.11.1. This does not affect the pipe,
but it makes the guard more valuable as a first-line stop.

**Accepted (ALG-R06).** Not applicable in this deployment: every model call
goes through the pipe, so `MAX_TOOL_CALLS_PER_TURN` is always in front of
the 1024-iteration ceiling. Re-open if the pipe is bypassed or disabled.

### 7. `ENABLE_PLUGINS` → `ENABLE_FUNCTIONS`

Functions/pipes are now gated by `ENABLE_FUNCTIONS`
(`env.py:1186`), derived as `ENABLE_PLUGINS and ENABLE_FUNCTIONS`
(default `True`). Existing `ENABLE_PLUGINS` deployments are unaffected,
but a deployment that disables `ENABLE_FUNCTIONS` explicitly would stop
loading the pipe.

### 8. Pre-existing caveats (not 0.13.5 regressions)

Two items that show up in a v0.13.5 deployment were already present in
v0.11.1 and are listed only so they are not mistaken for upgrade damage:

- **`FileModel.hash` / `update_file_hash_by_id()`** already existed in
  v0.11.1. Uploads still write `meta["file_hash"]`; knowledge/retrieval
  rehash writes the `hash` column (`models/files.py:362`), so those files
  fall back to UUID-only dedup in `_resolve_content_hashes()`. Fail-open,
  images are unaffected in the normal upload path.
- **Stateful Responses API** (`ENABLE_RESPONSES_API_STATEFUL`) already
  existed and is incompatible with a Chat Completions pipe by design: it
  sends a `previous_response_id` continuation with only the current output
  messages (`middleware.py:6186-6190`), which the pipe forwards to
  `/chat/completions`. Default is `False`; leave it off for pipe models.

### 9. The `openwebui-29052-middleware.patch` hot patch is obsolete

The deployment used to apply `openwebui-29052-middleware.patch` at
container start. It removed the empty assistant message item appended
after every tool round (upstream PR #29052 / issue #29040), which made the
frontend hold one item more than the backend and streamed the next
round's thinking as normal text.

v0.13.5 no longer contains that block at all. The stream handler now
creates a message item only when actual content arrives
(`middleware.py:3643-3660`), and the Chat Completions tool loop calls
`emit_output()` and rebuilds `new_form_data` without a placeholder
(`middleware.py:6169-6180`). The hunk's unique comment and the
`tc.get('function')` context are absent, so `patch -N` would fail (or
leave a `.rej`) rather than silently skip. Remove the patch file and the
`patch.sh` step from the container start; it is not the same as the
pipe's `_install_reasoning_replay_patch` monkey patch, which is still
validated for v0.13.5.

## Impact of leaving the pipe behavior unchanged

| Situation | Without pipe changes |
|---|---|
| Defaults (tool search off, `ATTACHED_FILES_CLEANUP=True`, stateful Responses off) | No functional break. Guard, reasoning forcing, streaming, valves and attached-files cleanup keep working. |
| `ENABLE_TOOL_SEARCH=true` | `TOOL_BLOCKLIST` becomes advisory: blocked tools can be discovered via `search_tools` and invoked via `call_tool`. A guarded `call_tool` batch loses the whole batch's results. |
| Repeated **failing** calls | Open WebUI blocks the 3rd identical call after 2 failures, regardless of `MAX_CONSECUTIVE_TOOL_CALLS`. The pipe's loop notification is not shown; lowering the valve below 3 still works, raising it above 3 does not. |
| Repeated **successful** calls | Unchanged: the pipe fires at its configured threshold. |
| Inlet filters that mutate tools/messages | They now run on every continuation before the pipe. The guard sees their output, not the raw Open WebUI payload. With image attachments and cleanup off, duplicate `<attached_files>` blocks can reach the gateway. |
| Replay diagnostics | False-positive `REPLAY_REASONING_TEXT ... patch appears ineffective` warning at most once per 5 minutes; log noise only. |
| Pipe disabled/misconfigured | Open WebUI's hard stop is now 1024 iterations instead of 256, so a runaway can cost ~4× more before it is stopped. |
| Stateful Responses / file-hash backstop | Pre-existing (also in 0.11.1), not caused by 0.13.5. |

Bottom line: keeping the pipe code as-is is safe for the default
configuration. The only case that requires a decision before enabling it is
`ENABLE_TOOL_SEARCH=true` (blocklist authority); everything else is
observability or a changed stopping threshold for failing retries.

## Test-harness fix

`probes/litellm/owui_misc_stub.py` used to hard-code
`/tmp/open-webui/backend` and only stub `open_webui.env` +
`open_webui.utils.json_codec`. v0.13.5's `misc.py` added module-level
imports of `fastapi.HTTPException` and `open_webui.utils.tool_calling`,
which broke collection of `test_reasoning_replay_ab.py` against the new
source.

The stub now:

- reads `OWUI_BACKEND` (default `/tmp/open-webui/backend`), so it can
  point at this repo's `open-webui/backend`;
- stubs `fastapi.HTTPException` only when FastAPI is not installed;
- loads the pure-stdlib `open_webui.utils.tool_calling` module.

Results:

```text
$ OWUI_BACKEND=/work/open-webui/backend \
  python -m pytest filters/ pipes/agent_loop_guard/tests/ -q
97 passed

# regression against the previously validated source
$ OWUI_BACKEND=/tmp/owui-0.11.1/backend \
  python -m pytest filters/deepseek_reasoning/tests/test_reasoning_replay_ab.py -q
8 passed
```

## Recommended validation before rollout

1. Staging smoke test through the pipe with a workspace model based on the
   pipe: a normal tool call, a 4× identical loop, a >15-call runaway, and
   a pasted-image turn (attached-files dedup).
2. Decide whether `TOOL_BLOCKLIST` must remain authoritative when
   `ENABLE_TOOL_SEARCH=true`; if yes, harden it against
   `metadata["tools"]` (see §1).
3. Update README statements that are now stale: filters on tool-call
   continuations (they run), and the 256-iteration default (now 1024).
