"""Exercise the DeepSeek filters through a real Open WebUI filter pipeline.

The probe loads the target checkout's own ``utils/filter.py`` and
``utils/payload.py`` with minimal stubs, then mirrors the v0.13.5 request
order:

  1. ``apply_params_to_form_data``            (chat params, before inlets)
  2. ``resolve_filter_pipeline`` + inlets     (real priority sort + dispatch)
  3. ``apply_model_params_to_body_openai``    (model params, after inlets)

Run it against any Open WebUI checkout:

    OWUI_BACKEND=/path/to/open-webui/backend \\
        python probes/owui_filters/pipeline_probe.py

The v0.11.1 comparison is described in ``README.md`` next to this file.
Exit code is non-zero if any case drifts from the expected behavior.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import sys
import types
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BACKEND = REPO_ROOT / "open-webui" / "backend"
DEFAULT_FILTERS = REPO_ROOT / "filters" / "deepseek_reasoning"

THINKING_ID = "deepseek_thinking_default_off"
EFFORT_ID = "deepseek_reasoning_effort_filter"


# ---------------------------------------------------------------------------
# Minimal Open WebUI stubs
# ---------------------------------------------------------------------------


def _load_module(name: str, path: Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _install_stubs(backend: Path) -> None:
    for name in [m for m in sys.modules if m == "open_webui" or m.startswith("open_webui.")]:
        del sys.modules[name]

    package = types.ModuleType("open_webui")
    package.__path__ = []
    env = types.ModuleType("open_webui.env")
    env.CHAT_STREAM_RESPONSE_CHUNK_MAX_BUFFER_SIZE = 65536
    env.ENABLE_ORJSON = False
    # v0.13.5 gates filters on ENABLE_FUNCTIONS; v0.11.1 used ENABLE_PLUGINS.
    env.ENABLE_FUNCTIONS = True
    env.ENABLE_PLUGINS = True
    utils = types.ModuleType("open_webui.utils")
    utils.__path__ = []
    sys.modules.update({"open_webui": package, "open_webui.env": env, "open_webui.utils": utils})

    try:
        import fastapi  # noqa: F401
    except ImportError:
        fastapi = types.ModuleType("fastapi")

        class HTTPException(Exception):
            def __init__(self, status_code: int, detail=None):
                self.status_code = status_code
                self.detail = detail

        fastapi.HTTPException = HTTPException
        sys.modules["fastapi"] = fastapi

    json_codec = types.ModuleType("open_webui.utils.json_codec")

    class JSONCodec:
        dumps = staticmethod(json.dumps)
        loads = staticmethod(json.loads)

    json_codec.JSONCodec = JSONCodec
    sys.modules["open_webui.utils.json_codec"] = json_codec

    tool_calling = backend / "open_webui/utils/tool_calling.py"
    if tool_calling.exists():  # v0.13.5 imports this from utils.misc
        _load_module("open_webui.utils.tool_calling", tool_calling)
    _load_module("open_webui.utils.misc", backend / "open_webui/utils/misc.py")
    _load_module("open_webui.utils.chat_variables", backend / "open_webui/utils/chat_variables.py")

    # payload.py imports task helpers; only the two prompt hooks are needed.
    task = types.ModuleType("open_webui.utils.task")

    async def prompt_template(template, user=None, variables=None):
        return template

    async def prompt_variables_template(template, variables):
        return template

    task.prompt_template = prompt_template
    task.prompt_variables_template = prompt_variables_template
    sys.modules["open_webui.utils.task"] = task


class FakeMeta:
    description = ""
    manifest: dict = {}


class FakeFunction:
    def __init__(self, function_id: str):
        self.id = function_id
        self.name = function_id
        self.meta = FakeMeta()


class FakeFunctions:
    active: list[tuple[str, bool]] = []
    valves: dict[str, dict] = {}
    functions: dict[str, FakeFunction] = {}
    user_valves: dict[tuple[str, str], dict] = {}

    @classmethod
    async def get_active_filter_ids(cls):
        return cls.active

    @classmethod
    async def get_functions_by_ids(cls, ids):
        return [cls.functions[i] for i in ids if i in cls.functions]

    @classmethod
    async def get_function_valves_by_ids(cls, ids):
        return {i: cls.valves.get(i, {}) for i in ids}

    @classmethod
    async def get_user_valves_by_id_and_user_id(cls, function_id, user_id):
        return cls.user_valves.get((function_id, user_id), {})


@dataclass
class Runtime:
    filter_module: types.ModuleType
    payload_module: types.ModuleType
    instances: dict[str, object]


def _load_runtime(backend: Path, filters_dir: Path) -> Runtime:
    _install_stubs(backend)

    models = types.ModuleType("open_webui.models")
    models.__path__ = []
    functions_model = types.ModuleType("open_webui.models.functions")
    functions_model.Functions = FakeFunctions
    sys.modules["open_webui.models"] = models
    sys.modules["open_webui.models.functions"] = functions_model

    instances: dict[str, object] = {}
    plugin = types.ModuleType("open_webui.utils.plugin")

    async def get_function_module_from_cache(request, function_id, function=None, load_from_db=True):
        return instances[function_id], "filter", {}

    plugin.get_function_module_from_cache = get_function_module_from_cache
    sys.modules["open_webui.utils.plugin"] = plugin

    filter_module = _load_module("owui_filter", backend / "open_webui/utils/filter.py")
    payload_module = _load_module("owui_payload", backend / "open_webui/utils/payload.py")

    thinking = _load_module(
        "deepseek_thinking_default_off", filters_dir / "deepseek_thinking_default_off.py"
    )
    effort = _load_module(
        "deepseek_reasoning_effort_filter",
        filters_dir / "deepseek_reasoning_effort_filter.py",
    )
    instances.update({THINKING_ID: thinking.Filter(), EFFORT_ID: effort.Filter()})
    FakeFunctions.functions = {fid: FakeFunction(fid) for fid in instances}
    return Runtime(filter_module, payload_module, instances)


# ---------------------------------------------------------------------------
# Request harness
# ---------------------------------------------------------------------------


class FakeRequest:
    class State:
        pass

    def __init__(self):
        self.state = self.State()


async def _run_case(
    runtime: Runtime,
    *,
    label: str,
    model: str,
    enabled: bool,
    body: dict | None = None,
    model_params: dict | None = None,
    user_valves: dict | None = None,
    admin_valves: dict | None = None,
    active_order: list[tuple[str, bool]] | None = None,
) -> dict:
    body = body or {"messages": []}
    admin = {
        THINKING_ID: {"priority": 0, "model_pattern": "deepseek"},
        EFFORT_ID: {
            "priority": 1,
            "model_pattern": "deepseek",
            "model_effort_map": '{"deepseek-v4-pro": "high", "deepseek-v4-flash": "low"}',
            "default_effort": "low",
        },
    }
    if admin_valves:
        admin[EFFORT_ID] = {**admin[EFFORT_ID], **admin_valves}
    FakeFunctions.valves = admin
    FakeFunctions.active = active_order or [(THINKING_ID, True), (EFFORT_ID, False)]
    FakeFunctions.user_valves = user_valves or {}

    events: list[dict] = []

    async def emitter(event: dict):
        events.append(event)

    request = FakeRequest()
    model_dict = {"id": model, "info": {"meta": {"filterIds": [EFFORT_ID]}}}
    form_data = {**body, "model": model}

    # 1. Chat params / model controls, before filter inlets.
    form_data = runtime.payload_module.apply_params_to_form_data(form_data, model_dict)

    # 2. Real filter resolution (priority sort + toggle gate) and inlet dispatch.
    test_filter_ids, functions = await runtime.filter_module.resolve_filter_pipeline(
        request, model_dict, {EFFORT_ID} if enabled else set()
    )
    extra_params = {
        "__user__": {"id": "user-1"},
        "__event_emitter__": emitter,
        "__metadata__": {},
        "__request__": request,
        "__model__": model_dict,
        "__chat_id__": "chat-1",
        "__message_id__": "msg-1",
    }
    filter_context = (
        runtime.filter_module.get_filter_context(request)
        if hasattr(runtime.filter_module, "get_filter_context")
        else None
    )
    for function in functions:
        form_data, _, _ = await runtime.filter_module.process_filter_function(
            request,
            function,
            "inlet",
            form_data,
            extra_params,
            filter_context,
            None,
            test_filter_ids,
        )

    # 3. The OpenAI router re-applies model advanced params after the inlets.
    if model_params:
        form_data = runtime.payload_module.apply_model_params_to_body_openai(
            dict(model_params), form_data
        )

    return {
        "label": label,
        "filter_order": test_filter_ids,
        "payload": {
            key: form_data[key]
            for key in ("thinking", "reasoning_effort", "temperature")
            if key in form_data
        },
        "status": [e["data"]["description"] for e in events],
    }


def _cases() -> list[dict]:
    return [
        {
            "label": "chip off / pro",
            "model": "deepseek/deepseek-v4-pro",
            "enabled": False,
            "expected_payload": {"thinking": {"type": "disabled"}},
            "expected_order": [THINKING_ID],
        },
        {
            "label": "chip on / model default",
            "model": "deepseek/deepseek-v4-pro",
            "enabled": True,
            "expected_payload": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
            "expected_order": [THINKING_ID, EFFORT_ID],
            "expected_status": ["🧠 Reasoning effort: high (model)"],
        },
        {
            "label": "chip on / user max",
            "model": "deepseek/deepseek-v4-pro",
            "enabled": True,
            "user_valves": {(EFFORT_ID, "user-1"): {"reasoning_effort": "max"}},
            "expected_payload": {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
            "expected_order": [THINKING_ID, EFFORT_ID],
            "expected_status": ["🧠 Reasoning effort: max (user)"],
        },
        {
            "label": "chip on / unlisted model",
            "model": "deepseek/deepseek-v4-exp",
            "enabled": True,
            "expected_payload": {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
            "expected_order": [THINKING_ID, EFFORT_ID],
            "expected_status": ["🧠 Reasoning effort: low (system)"],
        },
        {
            "label": "chip on / admin fallback max",
            "model": "deepseek/deepseek-v4-exp",
            "enabled": True,
            "admin_valves": {"default_effort": "max"},
            "expected_payload": {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
            "expected_order": [THINKING_ID, EFFORT_ID],
            "expected_status": ["🧠 Reasoning effort: max (system)"],
        },
        {
            "label": "non-deepseek untouched",
            "model": "anthropic/claude-haiku-4-5",
            "enabled": True,
            "expected_payload": {},
            "expected_order": [THINKING_ID, EFFORT_ID],
            "expected_status": [],
        },
        {
            "label": "chip on / model params cannot override",
            "model": "deepseek/deepseek-v4-pro",
            "enabled": True,
            "model_params": {
                "reasoning_effort": "max",
                "thinking": {"type": "disabled"},
                "temperature": 0.3,
            },
            "expected_payload": {
                "thinking": {"type": "enabled"},
                "reasoning_effort": "high",
                "temperature": 0.3,
            },
            "expected_order": [THINKING_ID, EFFORT_ID],
            "expected_status": ["🧠 Reasoning effort: high (model)"],
        },
        {
            "label": "chip on / user params stripped",
            "model": "deepseek/deepseek-v4-pro",
            "enabled": True,
            "body": {
                "messages": [],
                "params": {
                    "thinking": {"type": "disabled"},
                    "reasoning_effort": "max",
                },
            },
            "expected_payload": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
            "expected_order": [THINKING_ID, EFFORT_ID],
            "expected_status": ["🧠 Reasoning effort: high (model)"],
        },
        {
            "label": "chip on / reversed registration order",
            "model": "deepseek/deepseek-v4-pro",
            "enabled": True,
            "active_order": [(EFFORT_ID, False), (THINKING_ID, True)],
            "expected_payload": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
            "expected_order": [THINKING_ID, EFFORT_ID],
            "expected_status": ["🧠 Reasoning effort: high (model)"],
        },
    ]


async def run(backend: Path, filters_dir: Path) -> list[dict]:
    runtime = _load_runtime(backend, filters_dir)
    results = []
    for case in _cases():
        expected_payload = case.pop("expected_payload")
        expected_order = case.pop("expected_order")
        expected_status = case.pop("expected_status", [])
        result = await _run_case(runtime, **case)
        result["ok"] = (
            result["payload"] == expected_payload
            and result["filter_order"] == expected_order
            and result["status"] == expected_status
        )
        results.append(result)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--backend",
        type=Path,
        default=Path(os.environ.get("OWUI_BACKEND", DEFAULT_BACKEND)),
        help="Open WebUI backend directory (contains open_webui/)",
    )
    parser.add_argument(
        "--filters",
        type=Path,
        default=Path(os.environ.get("FILTERS_DIR", DEFAULT_FILTERS)),
        help="Directory containing the two DeepSeek filter files",
    )
    parser.add_argument("--json", action="store_true", help="Dump the full result JSON")
    args = parser.parse_args()

    results = asyncio.run(run(args.backend, args.filters))
    failed = [r for r in results if not r["ok"]]

    if args.json:
        print(json.dumps({"backend": str(args.backend), "cases": results}, indent=2, ensure_ascii=False))
    else:
        for result in results:
            print(f"[{'PASS' if result['ok'] else 'FAIL'}] {result['label']}")
            print(f"       order={result['filter_order']}")
            print(f"       payload={json.dumps(result['payload'], ensure_ascii=False)}")
            print(f"       status={result['status']}")
        print(f"\n{len(results) - len(failed)}/{len(results)} cases passed for {args.backend}")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
