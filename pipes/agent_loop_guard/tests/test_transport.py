"""Unit tests for the slim agent_loop_guard pipe (manifold + transport)."""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
import agent_loop_guard  # noqa: E402
from agent_loop_guard import Pipe  # noqa: E402


def test_shared_client_pool_configured():
    pipe = Pipe()
    assert isinstance(pipe._client, httpx.AsyncClient)
    # non-stream default budget is 300s, shared across the pool
    assert pipe._client.timeout.connect == 300.0
    assert pipe._client.timeout.read == 300.0
    # pool is per-instance: two pipes do not share one client
    other = Pipe()
    assert other._client is not pipe._client


def test_pipe_valves_are_transport_only():
    v = Pipe.Valves()
    assert v.GATEWAY_BASE_URL == ""
    assert v.GATEWAY_AUTH_HEADER == "Authorization"
    assert v.GATEWAY_AUTH_VALUE == ""
    assert v.GATEWAY_CUSTOM_HEADERS == ""
    assert v.DEBUG_LOG is False
    for removed in (
        "MAX_TOOL_CALLS_PER_TURN",
        "MAX_CONSECUTIVE_TOOL_CALLS",
        "TOOL_BLOCKLIST",
        "ATTACHED_FILES_CLEANUP",
        "REPLAY_REASONING_TEXT",
    ):
        assert not hasattr(v, removed)
    assert not hasattr(agent_loop_guard.Pipe, "UserValves")
    for removed_flag in (
        "ENABLE_PIPE_ATTACHED_FILES_CLEANUP",
        "ENABLE_PIPE_DEEPSEEK_REASONING_REPLAY",
        "ENABLE_PIPE_TOOL_CALL_GUARD",
    ):
        assert not hasattr(agent_loop_guard, removed_flag)


def test_no_legacy_helpers_left_in_pipe():
    for removed in (
        "_analyse",
        "_apply_tool_blocklist",
        "_effective_limits",
        "_extract_user_valves",
        "_build_guard_message",
        "_force_reasoning_on_gateway_payload",
        "_install_reasoning_replay_patch",
        "_cleanup_attached_files",
        "_resolve_budget_tokens_in_system_prompt",
    ):
        assert not hasattr(agent_loop_guard, removed)
        assert not hasattr(Pipe, removed)


def test_gateway_headers_templates():
    pipe = Pipe()
    pipe.valves.GATEWAY_AUTH_VALUE = "Bearer secret"
    pipe.valves.GATEWAY_CUSTOM_HEADERS = json.dumps(
        {
            "x-user": "{{USER_NAME}}",
            "x-user-id": "{{USER_ID}}",
            "x-chat": "{{CHAT_ID}}",
        }
    )
    headers = pipe._build_gateway_headers(
        user={"id": "u1", "name": "Ana"},
        metadata={"chat_id": "c1"},
    )
    assert headers["Authorization"] == "Bearer secret"
    assert headers["x-user"] == "Ana"
    assert headers["x-user-id"] == "u1"
    assert headers["x-chat"] == "c1"


def test_pipe_empty_messages_returns_empty_string():
    pipe = Pipe()
    out = asyncio.run(pipe.pipe({"model": "agent_loop_guard.x", "messages": []}))
    assert out == ""


def test_pipe_strips_pipe_prefix_and_forwards_body(monkeypatch):
    pipe = Pipe()
    pipe.valves.GATEWAY_BASE_URL = "http://gateway.test"
    captured = {}

    async def fake_call(payload, headers, url):
        captured["payload"] = payload
        captured["headers"] = headers
        captured["url"] = url
        return {"ok": True}

    monkeypatch.setattr(pipe, "_call", fake_call)
    body = {
        "model": "agent_loop_guard.deepseek/deepseek-v4-flash",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
    }
    out = asyncio.run(pipe.pipe(body))
    assert out == {"ok": True}
    assert captured["url"] == "http://gateway.test/chat/completions"
    assert captured["payload"]["model"] == "deepseek/deepseek-v4-flash"
    assert captured["payload"]["messages"] == body["messages"]
