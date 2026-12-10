# DeepSeek filters — Open WebUI 0.13.5 compatibility audit

Scope: `deepseek_thinking_default_off.py` v1.0.0 and
`deepseek_reasoning_effort_filter.py` v1.3.2 against Open WebUI **v0.13.5**
(commit `926f826`, `package.json` → `0.13.5`), compared with the previously
validated **v0.11.1** (tag `v0.11.1`, commit `d3e8bf3`).

Method:

- diffed every Open WebUI interface the filters use between `v0.11.1` and
  `v0.13.5`;
- ran [`probes/owui_filters/pipeline_probe.py`](../../probes/owui_filters/)
  against the **real** v0.13.5 `utils/filter.py` + `utils/payload.py` and
  against the same files from `v0.11.1`.

## Verdict

**The filters behave identically on the main path.** All 9 probe cases
produce the same `thinking`, `reasoning_effort`, filter order, and status
events on both versions:

- chip off → `thinking: {"type": "disabled"}`, no `reasoning_effort`;
- chip on → `thinking: {"type": "enabled"}` plus the resolved
  `reasoning_effort` (`user` > `model_effort_map` > `default_effort`);
- non-DeepSeek models are untouched;
- pre-existing `thinking` / `reasoning_effort` are stripped and replaced;
- priority sorting (0 then 1) is unchanged, even with reversed registration;
- post-inlet model params cannot override the injected values.

No code change is required for 0.13.5. The items below are deployment
caveats, not regressions.

## Interfaces verified

| Filter assumption | v0.11.1 | v0.13.5 | Status |
|---|---|---|---|
| Loader returns `module.Filter()` as the function module | `plugin.py` | `utils/plugin.py:297` | ✅ |
| `self.toggle = True` is read from the instance | `utils/models.py:413` | `utils/models.py:473`; `routers/functions.py:174` stores it on create/update | ✅ |
| Global filter resolution + `model.meta.filterIds` | `utils/filter.py:59` | same | ✅ |
| Priority sort ascending, ties broken by filter id | `utils/filter.py:91` | `utils/filter.py:103` | ✅ |
| `inlet(body, __user__, __event_emitter__)` kwargs | `utils/filter.py:123` | `utils/filter.py:135` | ✅ |
| `__user__["valves"]` is a `UserValves` instance | `utils/filter.py:135` | `utils/filter.py:147` | ✅ (filter handles dict and object) |
| Nested `Filter.UserValves` exposed to the valves spec endpoint | `routers/functions.py` | `routers/functions.py:585` | ✅ |
| `input.type=select` + `input.options` list of `{value,label}` | `NativeSelect` | `NativeSelect` + `localizedContent.ts` | ✅ |
| Post-inlet model params only fill **missing** body keys | `utils/payload.py:74` | `utils/payload.py:94` | ✅ |

Both orders are the same:

- **v0.11.1:** `apply_params_to_form_data` (`middleware.py:2403`) → inlets
  (`middleware.py:2634`) → model params (`routers/openai.py` /
  `functions.py`).
- **v0.13.5:** `apply_params_to_form_data` (`middleware.py:2129`) → inlets
  (`middleware.py:2430`) → model params (`routers/openai.py:1496`,
  `functions.py:272`).

## 0.13.5 changes to know about

### 1. Filters are gated by `ENABLE_FUNCTIONS`

v0.11.1 checked only `ENABLE_PLUGINS`; v0.13.5 adds a feature gate:

```text
backend/open_webui/env.py:1183
ENABLE_PLUGINS    = os.getenv('ENABLE_PLUGINS', 'True').lower() == 'true'
ENABLE_FUNCTIONS  = ENABLE_PLUGINS and os.getenv('ENABLE_FUNCTIONS', 'True').lower() == 'true'
```

`ENABLE_PLUGINS` remains the master switch, and both default to `True`. If a
deployment explicitly sets `ENABLE_FUNCTIONS=false` (or `ENABLE_PLUGINS=false`),
both filters silently stop running. This is the first thing to check if the
chips disappear or requests stop being modified after an upgrade.

### 2. A new `request` hook runs on tool-call continuations

v0.11.1 only ran `stream` hooks on continuation chunks. v0.13.5 calls
`process_filter_functions(..., filter_type='request', ...)` on the initial
request (`middleware.py:3028`), on approval/resume (`3331`), and on every
tool-call continuation (`6330`, `6542`).

Both DeepSeek filters implement only `inlet`, so this is a **no-op** for
them. `thinking` and `reasoning_effort` survive continuations because the
loop builds the next request with `{**form_data, ...}`
(`middleware.py:6180`). If a future hook is added to these filters, remember
that `inlet` runs once per turn while `request` runs on every continuation.

### 3. Model controls (new) do not override the filters

v0.13.5 can expand a model control selection into `form_data["params"]`
(`main.py:1734`) before `apply_params_to_form_data`. If a control sets
`thinking` or `reasoning_effort`, the filter pops and re-injects them, so the
filter still wins. A control for any other parameter (for example
`temperature`) is applied normally.

### 4. `thinking` / `reasoning_effort` are still forwarded verbatim

The OpenAI-compatible path builds `payload = {**form_data}` and sends JSON
without a whitelist, so top-level `thinking` and `reasoning_effort` reach the
provider. This is what DeepSeek/LiteLLM expects.

**Caveat — Responses API:** if the DeepSeek connection is configured with
`api_type: responses`, `convert_to_responses_payload()` keeps
`reasoning_effort` as-is and leaves `thinking` as an unknown top-level key;
it does not translate them to the Responses `reasoning: {effort: ...}` shape.
Use the default Chat Completions connection for these filters. (The pipe path
`agent_loop_guard` is unaffected: `agent_loop_guard.py` forwards `{**body}`.)

### 5. Filters do not fix `reasoning_content` replay

`get_reasoning_format()` still returns `None` for plain OpenAI-compatible
DeepSeek models (`middleware.py:1960`), so Open WebUI rebuilds assistant
turns without `reasoning_content`. That is the same behavior as v0.11.1 and
is orthogonal to these filters: enabling thinking (Filter 1) makes the
DeepSeek reasoning contract relevant on tool-call turns, and
`agent_loop_guard` (or an equivalent replay patch) is what satisfies it.
Without the guard, LiteLLM injects a single-space placeholder and warns.

### 6. Priority ties are resolved by filter id

`filter_ids.sort(key=lambda fid: (priority, fid))` exists in both versions.
If an administrator gives both filters the same priority, the ids sort as
`deepseek_reasoning_effort_filter` before `deepseek_thinking_default_off`, so
Filter 0 would disable thinking **after** Filter 1 enables it. Keep the
default priorities (0 and 1).

## Correction to the filter README

The main README says model advanced parameters would overwrite
`reasoning_effort` / `thinking` injected by the filters. That is not true on
either version: `apply_model_params_to_body()` only writes a key when it is
**absent** from the body (`utils/payload.py:94`), and the filter has already
inserted it. The probe's `chip on / model params cannot override` case
confirms the filter wins.

Leaving those two keys unset in the model's advanced parameters is still
recommended: it keeps the source of truth in one place and avoids confusing
values if the filter is later detached from the model.

## Reproducing

```bash
# v0.13.5
python probes/owui_filters/pipeline_probe.py --backend open-webui/backend

# v0.11.1 files extracted from the tag
tmp=$(mktemp -d)
for f in utils/filter.py utils/payload.py utils/misc.py utils/chat_variables.py; do
  mkdir -p "$tmp/open_webui/$(dirname "$f")"
  git -C open-webui show "v0.11.1:backend/open_webui/$f" > "$tmp/open_webui/$f"
done
python probes/owui_filters/pipeline_probe.py --backend "$tmp"
```

Both runs report `9/9 cases passed`. See
[`probes/owui_filters/README.md`](../../probes/owui_filters/README.md) for the
case list.
