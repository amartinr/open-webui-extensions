"""Transitional feature flags in agent_loop_guard keep legacy behavior
disableable while the extracted request filters are validated."""

import asyncio
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_loop_guard as alg  # noqa: E402
from agent_loop_guard import Pipe  # noqa: E402


def _body_with_duplicate_attached_files():
    f1 = "11111111-2222-4333-8444-555555555555"
    text = (
        f'<attached_files>\n<file type="image" id="{f1}" url="/api/v1/files/{f1}/content"/>\n</attached_files>\n\n'
        f'<attached_files>\n<file type="image" id="{f1}" url="http://h/api/v1/files/{f1}/content"/>\n</attached_files>\n\n'
        "Hi"
    )
    return {
        "model": "agent_loop_guard.deepseek/deepseek-v4-flash",
        "messages": [{"role": "user", "content": text}],
        "stream": False,
    }


def test_pipe_cleanup_flag_default_off():
    assert alg.ENABLE_PIPE_ATTACHED_FILES_CLEANUP is False


def test_pipe_cleanup_flag_enables_legacy_cleanup(monkeypatch):
    pipe = Pipe()
    pipe.valves.GATEWAY_BASE_URL = "http://gateway.test"

    async def fake_call(payload, headers, url):
        return payload

    monkeypatch.setattr(pipe, "_call", fake_call)
    body = _body_with_duplicate_attached_files()

    # Default flag off: legacy pipe leaves the body untouched for the filter.
    original = copy.deepcopy(body)
    out_off = asyncio.run(pipe.pipe(copy.deepcopy(body)))
    assert out_off["messages"] == original["messages"]

    # Flag on: legacy pipe cleanup still runs as fallback.
    monkeypatch.setattr(alg, "ENABLE_PIPE_ATTACHED_FILES_CLEANUP", True)
    out_on = asyncio.run(pipe.pipe(copy.deepcopy(body)))
    assert out_on["messages"][0]["content"].count("<file") == 1


def test_pipe_reasoning_replay_flag_default_off():
    assert alg.ENABLE_PIPE_DEEPSEEK_REASONING_REPLAY is False


def test_pipe_reasoning_replay_flag_enables_legacy_forcing(monkeypatch):
    pipe = Pipe()
    pipe.valves.GATEWAY_BASE_URL = "http://gateway.test"
    pipe.valves.REPLAY_REASONING_TEXT = False

    async def fake_call(payload, headers, url):
        return payload

    monkeypatch.setattr(pipe, "_call", fake_call)
    body = {
        "model": "agent_loop_guard.deepseek/deepseek-v4-flash",
        "messages": [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "f", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "result"},
        ],
        "tools": [{"type": "function", "function": {"name": "f"}}],
        "stream": False,
    }

    out_off = asyncio.run(pipe.pipe(copy.deepcopy(body)))
    assert "reasoning_content" not in out_off["messages"][1]

    monkeypatch.setattr(alg, "ENABLE_PIPE_DEEPSEEK_REASONING_REPLAY", True)
    out_on = asyncio.run(pipe.pipe(copy.deepcopy(body)))
    assert out_on["messages"][1]["reasoning_content"] == " "


def test_pipe_tool_call_guard_flag_default_off():
    assert alg.ENABLE_PIPE_TOOL_CALL_GUARD is False


def test_pipe_tool_call_guard_flag_enables_legacy_guard(monkeypatch):
    pipe = Pipe()
    pipe.valves.GATEWAY_BASE_URL = "http://gateway.test"
    pipe.valves.REPLAY_REASONING_TEXT = False

    async def fake_call(payload, headers, url):
        return payload

    monkeypatch.setattr(pipe, "_call", fake_call)
    msgs = [{"role": "user", "content": "hi"}]
    for i in range(4):
        cid = f"call-{i}"
        msgs.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": "web_search", "arguments": "{}"},
                    }
                ],
            }
        )
        msgs.append({"role": "tool", "tool_call_id": cid, "content": f"result {i}"})
    body = {
        "model": "agent_loop_guard.deepseek/deepseek-v4-flash",
        "messages": msgs,
        "stream": False,
    }

    out_off = asyncio.run(pipe.pipe(copy.deepcopy(body)))
    assert out_off["messages"][-1]["content"] == "result 3"

    monkeypatch.setattr(alg, "ENABLE_PIPE_TOOL_CALL_GUARD", True)
    out_on = asyncio.run(pipe.pipe(copy.deepcopy(body)))
    assert alg.GUARD_MARKER in out_on["messages"][-1]["content"]
