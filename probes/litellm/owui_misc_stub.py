"""Load Open WebUI's convert_output_to_messages (from the cloned repo) with
minimal stubs, so the reasoning-replay behavior can be tested without a full
Open WebUI install.

The cloned repo lives at /tmp/open-webui (see probes/litellm/README.md).
Override with OWUI_BACKEND=/path/to/open-webui/backend to test another clone
(e.g. the v0.13.5 subrepo at /work/open-webui/backend).
"""

import importlib.util
import json
import os
import sys
import types
from pathlib import Path

OWUI_BACKEND = Path(
    os.environ.get("OWUI_BACKEND", "/tmp/open-webui/backend")
)


def _load_owui_module(name: str, path: Path) -> types.ModuleType:
    """Load a single-file open_webui module without importing the package."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _stub_fastapi() -> None:
    """misc.py v0.13.5 imports HTTPException; the full package is not needed."""
    if "fastapi" in sys.modules:
        return
    try:
        import fastapi  # noqa: F401
        return
    except ImportError:
        pass

    fastapi = types.ModuleType("open_webui_fastapi_stub")

    class HTTPException(Exception):
        def __init__(self, status_code: int, detail=None):
            self.status_code = status_code
            self.detail = detail
            super().__init__(detail)

    fastapi.HTTPException = HTTPException
    sys.modules["fastapi"] = fastapi


def _load_owui_misc() -> types.ModuleType:
    """Import open_webui.utils.misc with stubbed dependencies."""
    sys.path.insert(0, str(OWUI_BACKEND))
    _stub_fastapi()

    # --- stub open_webui package chain -------------------------------
    open_webui = types.ModuleType("open_webui")
    open_webui.__path__ = []  # namespace package marker
    env = types.ModuleType("open_webui.env")
    env.CHAT_STREAM_RESPONSE_CHUNK_MAX_BUFFER_SIZE = 65536
    utils = types.ModuleType("open_webui.utils")
    utils.__path__ = []
    json_codec = types.ModuleType("open_webui.utils.json_codec")

    class _JSONCodec:
        @staticmethod
        def dumps(obj, *args, **kwargs):
            kwargs.pop("ensure_ascii", None)
            return json.dumps(obj, *args, **kwargs)

        @staticmethod
        def loads(s, *args, **kwargs):
            return json.loads(s, *args, **kwargs)

    json_codec.JSONCodec = _JSONCodec
    sys.modules["open_webui"] = open_webui
    sys.modules["open_webui.env"] = env
    sys.modules["open_webui.utils"] = utils
    sys.modules["open_webui.utils.json_codec"] = json_codec

    utils_dir = OWUI_BACKEND / "open_webui" / "utils"
    tool_calling_path = utils_dir / "tool_calling.py"
    if tool_calling_path.exists():
        # v0.13.5 imports prepare_tool_call at module level (pure stdlib).
        _load_owui_module("open_webui.utils.tool_calling", tool_calling_path)

    return _load_owui_module("owui_misc", utils_dir / "misc.py")
