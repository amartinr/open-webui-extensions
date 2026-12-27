"""Request-hook behaviour of the attached_files_cleanup filter."""

import asyncio
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import attached_files_cleanup as afc  # noqa: E402
from attached_files_cleanup import Filter  # noqa: E402


class _FakeRequest:
    def __init__(self, base_url="http://open-webui.private"):
        self.base_url = base_url


def _run(coro):
    return asyncio.run(coro)


def _model_workspace(base_model_id="agent_loop_guard.deepseek/deepseek-v4-flash"):
    return {
        "pipe": {"id": "agent_loop_guard"},
        "info": {"base_model_id": base_model_id},
    }


def _duplicate_block_user():
    f1 = "11111111-2222-4333-8444-555555555555"
    text = (
        f'<attached_files>\n<file type="image" id="{f1}" url="/api/v1/files/{f1}/content"/>\n</attached_files>\n\n'
        f'<attached_files>\n<file type="image" id="{f1}" url="http://h/api/v1/files/{f1}/content"/>\n</attached_files>\n\n'
        "Hi"
    )
    return {"model": "uuid-workspace", "messages": [{"role": "user", "content": text}]}


def test_valve_defaults():
    v = Filter.Valves()
    assert v.priority == 10
    assert v.model_pattern == "agent_loop_guard"
    assert v.ATTACHED_FILES_CLEANUP is True


def test_gate_skips_non_pipe_models():
    f = Filter()
    body = _duplicate_block_user()
    original = copy.deepcopy(body)
    out = _run(f.request(body, __model__={"id": "direct-openai"}, __request__=_FakeRequest()))
    assert out == original


def test_gate_skips_pipe_models_not_matching_pattern():
    f = Filter()
    body = _duplicate_block_user()
    original = copy.deepcopy(body)
    out = _run(
        f.request(
            body,
            __model__=_model_workspace("some-other-pipe.model"),
            __request__=_FakeRequest(),
        )
    )
    assert out == original


def test_gate_runs_for_workspace_wrapper_resolved_id():
    f = Filter()
    body = _duplicate_block_user()
    out = _run(f.request(body, __model__=_model_workspace(), __request__=_FakeRequest()))
    text = out["messages"][0]["content"]
    assert text.count("<file") == 1
    assert "11111111-2222-4333-8444-555555555555" in text


def test_gate_runs_for_direct_submodel_body_model():
    f = Filter()
    body = _duplicate_block_user()
    body["model"] = "agent_loop_guard.deepseek/deepseek-v4-flash"
    # Direct submodel selections carry no info.base_model_id.
    out = _run(
        f.request(
            body,
            __model__={"pipe": {"id": "agent_loop_guard"}},
            __request__=_FakeRequest(),
        )
    )
    assert out["messages"][0]["content"].count("<file") == 1


def test_disabled_valve_is_noop():
    f = Filter()
    f.valves.ATTACHED_FILES_CLEANUP = False
    body = _duplicate_block_user()
    original = copy.deepcopy(body)
    out = _run(f.request(body, __model__=_model_workspace(), __request__=_FakeRequest()))
    assert out == original


def test_request_fail_open_returns_body(monkeypatch):
    afc._RATE_LIMITED_WARN_LAST.clear()
    f = Filter()

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(afc, "_cleanup_attached_files", _boom)
    body = _duplicate_block_user()
    original = copy.deepcopy(body)
    out = _run(f.request(body, __model__=_model_workspace(), __request__=_FakeRequest()))
    assert out == original
