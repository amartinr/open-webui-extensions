# agent_loop_guard — tests

Unit tests for the slim `agent_loop_guard` pipe (Open WebUI function).
The pipe owns only **Manifold + Transport**; the tool guard, reasoning replay
and attached-files cleanup tests live alongside their extracted request
filters:

| Component | Test directory |
|---|---|
| Pipe (manifold + transport) | `pipes/agent_loop_guard/tests/` |
| `attached_files_cleanup` filter | `filters/attached_files_cleanup/tests/` |
| `deepseek_reasoning_replay` filter | `filters/deepseek_reasoning/tests/` |
| `tool_call_guard` filter | `filters/tool_call_guard/tests/` |

## Inventory (pipe)

| File | Kind | What it tests | Needs a live… |
|---|---|---|---|
| `test_transport.py` | unit (pytest) | Pipe valves are transport-only, shared connection pool, header templates, prefix stripping / forwarding, no legacy helpers left in the pipe | nothing (module-only) |

## Unit tests (pytest, no network)

```bash
OWUI_BACKEND=/work/open-webui/backend \
  python3 -m pytest filters/ pipes/agent_loop_guard/tests/ -q
```

The modules insert their own directory into `sys.path` — no Open WebUI
install is required (its imports are lazy inside the functions). Without
`OWUI_BACKEND`, `test_reasoning_replay_ab.py` fails collection because it
loads the real `convert_output_to_messages` from the cloned Open WebUI tree.

## Integration probes (node, need live services)

See `probes/litellm/README.md` for the LiteLLM A/B probes:

- `01_toolcall_ab.js` — tool-call continuation replayed WITH vs WITHOUT
  `reasoning_content` (the latter is how Open WebUI reconstructs it); verdict
  backed by LiteLLM's own warning (`transformation.py`) that a missing field
  injects a blank reasoning chain.
- `02_thinking_disabled.js` — whether `thinking: {"type": "disabled"}` kills
  reasoning through LiteLLM.
