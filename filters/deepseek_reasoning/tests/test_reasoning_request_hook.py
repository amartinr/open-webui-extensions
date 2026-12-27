"""Request-hook behaviour of the deepseek_reasoning_replay filter."""

import asyncio
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import deepseek_reasoning_replay as drr  # noqa: E402
from deepseek_reasoning_replay import Filter  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def _model_workspace(base_model_id="agent_loop_guard.deepseek/deepseek-v4-flash"):
    return {
        "pipe": {"id": "agent_loop_guard"},
        "info": {"base_model_id": base_model_id},
    }


def _body():
    return {
        "model": "uuid-workspace",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "result"},
        ],
        "tools": [{"type": "function", "function": {"name": "f"}}],
    }


def test_valve_defaults():
    v = Filter.Valves()
    assert v.priority == 20
    assert v.model_pattern == "deepseek"
    assert v.REPLAY_REASONING_TEXT is True
    assert v.DEBUG_LOG is False
    assert not hasattr(Filter, "UserValves")


def test_gate_skips_non_pipe_models():
    f = Filter()
    f.valves.REPLAY_REASONING_TEXT = False
    body = _body()
    original = copy.deepcopy(body)
    out = _run(f.request(body, __model__={"id": "openai"}))
    assert out == original


def test_gate_skips_non_deepseek_pipe_models():
    f = Filter()
    f.valves.REPLAY_REASONING_TEXT = False
    body = _body()
    original = copy.deepcopy(body)
    out = _run(
        f.request(
            body,
            __model__=_model_workspace("agent_loop_guard.anthropic/claude-haiku-4-5"),
        )
    )
    assert out == original


def test_gate_runs_for_workspace_deepseek_pipe_model():
    f = Filter()
    f.valves.REPLAY_REASONING_TEXT = False
    body = _body()
    before = copy.deepcopy(body)
    out = _run(f.request(body, __model__=_model_workspace()))
    assert out["messages"][1]["reasoning_content"] == " "
    assert before["messages"][1].get("reasoning_content") is None


def test_gate_runs_for_direct_submodel_body_model():
    f = Filter()
    f.valves.REPLAY_REASONING_TEXT = False
    body = _body()
    body["model"] = "agent_loop_guard.deepseek/deepseek-v4-flash"
    out = _run(
        f.request(body, __model__={"pipe": {"id": "agent_loop_guard"}})
    )
    assert out["messages"][1]["reasoning_content"] == " "


def test_thinking_passthrough_untouched():
    f = Filter()
    f.valves.REPLAY_REASONING_TEXT = False
    body = _body()
    body["thinking"] = {"type": "disabled"}
    out = _run(f.request(body, __model__=_model_workspace()))
    assert out["thinking"] == {"type": "disabled"}


def test_request_fail_open_returns_body(monkeypatch):
    drr._RATE_LIMITED_WARN_LAST.clear()
    f = Filter()
    f.valves.REPLAY_REASONING_TEXT = False

    def _boom(body):
        raise RuntimeError("boom")

    monkeypatch.setattr(drr, "_force_reasoning_on_gateway_payload", _boom)
    body = _body()
    original = copy.deepcopy(body)
    out = _run(f.request(body, __model__=_model_workspace()))
    assert out == original
