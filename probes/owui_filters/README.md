# Open WebUI filter-pipeline probe

Runs the two DeepSeek filters through a **real** Open WebUI filter pipeline
instead of a local re-implementation. It loads the target checkout's own
`backend/open_webui/utils/filter.py` and `utils/payload.py` with minimal
stubs and mirrors the v0.13.5 call order:

1. `apply_params_to_form_data()` — chat params / model controls, before inlets
2. `resolve_filter_pipeline()` + `process_filter_function('inlet')` — priority
   sort, toggle gate, valve resolution, user valves, inlet dispatch
3. `apply_model_params_to_body_openai()` — model advanced params, after inlets

Location: `pipeline_probe.py`.

## Run against the vendored v0.13.5 clone

```bash
python probes/owui_filters/pipeline_probe.py \
    --backend open-webui/backend
```

Expected: `9/9 cases passed`.

## Compare with v0.11.1

The probe only needs five files from the old tag, so there is no need for a
second checkout:

```bash
tmp=$(mktemp -d)
for f in utils/filter.py utils/payload.py utils/misc.py utils/chat_variables.py; do
  mkdir -p "$tmp/open_webui/$(dirname "$f")"
  git -C open-webui show "v0.11.1:backend/open_webui/$f" > "$tmp/open_webui/$f"
done

python probes/owui_filters/pipeline_probe.py --backend "$tmp"
```

Expected: the same `9/9 cases passed` and, with `--json`, the same `payload`,
`filter_order`, and `status` values as v0.13.5 (only the `backend` path
differs).

## Cases

| Case | What it checks |
|---|---|
| `chip off / pro` | Filter 0 only; `thinking: disabled`, no `reasoning_effort` |
| `chip on / model default` | Per-model map resolves `high` |
| `chip on / user max` | User valve beats the model default |
| `chip on / unlisted model` | `default_effort` fallback |
| `chip on / admin fallback max` | `default_effort` valve is read from stored admin valves |
| `non-deepseek untouched` | `model_pattern` guard on both inlets |
| `chip on / model params cannot override` | Post-inlet model params only fill missing keys |
| `chip on / user params stripped` | Pre-existing `thinking` / `reasoning_effort` is replaced |
| `chip on / reversed registration order` | Priority sort puts Filter 0 before Filter 1 |

## Notes

- The stubs set both `ENABLE_PLUGINS` and `ENABLE_FUNCTIONS` because v0.11.1
  reads the former and v0.13.5 the latter.
- v0.11.1 has no `get_filter_context()`; the probe falls back to `None`, which
  is what v0.11.1 passes for inlet filters.
- The probe does not talk to a model. It proves the request payload Open WebUI
  would send; the provider contract (`thinking`, `reasoning_effort`) is out of
  scope.
