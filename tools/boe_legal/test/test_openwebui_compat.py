"""Open WebUI integration contract: exec loading, cache path, schema, deps."""

import ast
import inspect
import sys
import types
from pathlib import Path

import boe_legal

MODULE_PATH = Path(boe_legal.__file__).resolve()
SOURCE = MODULE_PATH.read_text(encoding="utf-8")


def _fields(model):
    return getattr(model, "model_fields", None) or getattr(model, "__fields__", {})


def test_source_execs_without_dunder_file():
    """Open WebUI runs the tool source from the DB with exec(): no __file__."""
    module = types.ModuleType("function_module")
    assert "__file__" not in module.__dict__
    exec(compile(SOURCE, "boe_legal.py", "exec"), module.__dict__)
    assert module._MODULE_DIR is None
    tools = module.Tools()
    assert tools.valves.max_chars == module.DEFAULT_MAX_CHARS
    assert module.load_synonyms(None) == {} or isinstance(module.load_synonyms(None), dict)


def test_cache_path_uses_open_webui_cache_dir(tmp_path, monkeypatch):
    cache_dir = tmp_path / "data" / "cache"
    config = types.ModuleType("open_webui.config")
    config.CACHE_DIR = cache_dir
    pkg = types.ModuleType("open_webui")
    pkg.config = config
    monkeypatch.setitem(sys.modules, "open_webui", pkg)
    monkeypatch.setitem(sys.modules, "open_webui.config", config)
    assert boe_legal._cache_root("tool-abc") == cache_dir / "tools" / "tool-abc"
    assert boe_legal._db_path("tool-abc") == (
        cache_dir / "tools" / "tool-abc" / "boe_index.db"
    )


def test_cache_path_fallback_outside_open_webui(tmp_path, monkeypatch):
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    root = boe_legal._cache_root("tid")
    assert root == tmp_path / "boe_legal_cache" / "tid"


def test_valve_schemas_and_defaults():
    admin = _fields(boe_legal.Tools.Valves)
    user = _fields(boe_legal.Tools.UserValves)
    assert set(admin) == {"max_chars", "refresh_ttl_hours", "verbose", "timeout_ms"}
    assert set(user) == {"max_chars"}
    valves = boe_legal.Tools.Valves()
    assert valves.max_chars == boe_legal.DEFAULT_MAX_CHARS
    assert valves.refresh_ttl_hours == 0
    assert valves.verbose is True
    assert valves.timeout_ms == boe_legal.DEFAULT_TIMEOUT_MS
    assert boe_legal.Tools.UserValves().max_chars is None
    # bounds declared in the schema
    assert admin["max_chars"].metadata  # ge/le constraints present
    try:
        boe_legal.Tools.Valves(max_chars=1_000_000)
    except Exception:
        pass
    else:
        raise AssertionError("max_chars above the ceiling must be rejected")


def test_public_methods_are_async_and_accept_injected_params():
    expected = {"boe_search", "boe_get_article", "boe_get_toc", "boe_search_norms", "boe_refresh_index"}
    found = set()
    for name in dir(boe_legal.Tools):
        if name.startswith("_"):
            continue
        attr = getattr(boe_legal.Tools, name)
        if inspect.isclass(attr) or not callable(attr):
            continue
        found.add(name)
        assert inspect.iscoroutinefunction(attr), name
        params = inspect.signature(attr).parameters
        for injected in ("__event_emitter__", "__user__", "__id__"):
            assert injected in params, f"{name} lacks {injected}"
    assert expected <= found


def stdlib_module_names():
    return getattr(sys, "stdlib_module_names", set(sys.builtin_module_names))


def test_only_declared_third_party_imports():
    tree = ast.parse(SOURCE)
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0])
    # httpx (declared), pydantic (bundled with Open WebUI), open_webui (optional, guarded)
    third_party = imports - set(stdlib_module_names()) - {"httpx", "pydantic", "open_webui"}
    assert third_party == set(), third_party
    assert "requirements: httpx" in SOURCE
