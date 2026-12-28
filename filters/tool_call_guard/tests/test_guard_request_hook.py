"""Request-hook behaviour of the tool_call_guard filter."""

import asyncio
import copy
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tool_call_guard as tcg  # noqa: E402
from tool_call_guard import Filter, GUARD_MARKER  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def _model_workspace(base_model_id="agent_loop_guard.deepseek/deepseek-v4-flash"):
    return {
        "pipe": {"id": "agent_loop_guard"},
        "info": {"base_model_id": base_model_id},
    }


def _turn(n_calls: int, identical: bool = True) -> dict:
    msgs = [{"role": "user", "content": "hi"}]
    for i in range(n_calls):
        cid = f"call-{i}"
        args = "{}" if identical else json.dumps({"q": f"query-{i}"})
        msgs.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": "web_search", "arguments": args},
                    }
                ],
            }
        )
        msgs.append({"role": "tool", "tool_call_id": cid, "content": f"result {i}"})
    return {"model": "uuid-workspace", "messages": msgs}


def test_valve_defaults():
    v = Filter.Valves()
    assert v.priority == 30
    assert v.model_pattern == "agent_loop_guard"
    assert v.MAX_TOOL_CALLS_PER_TURN == 15
    assert v.MAX_CONSECUTIVE_TOOL_CALLS == 4
    assert v.TOOL_BLOCKLIST == ""
    assert v.DEBUG_LOG is False


def test_gate_skips_non_pipe_models():
    f = Filter()
    body = _turn(4)
    original = copy.deepcopy(body)
    out = _run(f.request(body, __model__={"id": "openai"}))
    assert out == original
    assert GUARD_MARKER not in out["messages"][-1]["content"]


def test_gate_skips_pipe_models_not_matching_pattern():
    f = Filter()
    body = _turn(4)
    original = copy.deepcopy(body)
    out = _run(f.request(body, __model__=_model_workspace("other_pipe.model")))
    assert out == original


def test_request_blocks_loop_and_emits_events():
    f = Filter()
    body = _turn(4, identical=True)
    events = []

    async def emit(ev):
        events.append(ev)

    out = _run(
        f.request(body, __event_emitter__=emit, __model__=_model_workspace())
    )
    assert GUARD_MARKER in out["messages"][-1]["content"]
    assert any(e["type"] == "notification" for e in events)
    assert any(e["type"] == "status" for e in events)
    status = next(e for e in events if e["type"] == "status")
    assert "Remaining tool calls: 11/15" in status["data"]["description"]


def test_request_applies_blocklist_and_resets_tool_choice():
    f = Filter()
    f.valves.TOOL_BLOCKLIST = "delete_file, terminal_execute"
    body = _turn(1, identical=False)
    body["tools"] = [
        {"type": "function", "function": {"name": "keep_me"}},
        {"type": "function", "function": {"name": "delete_file"}},
    ]
    body["tool_choice"] = "delete_file"
    out = _run(f.request(body, __model__=_model_workspace()))
    assert [t["function"]["name"] for t in out["tools"]] == ["keep_me"]
    assert "tool_choice" not in out


def test_request_substitutes_budget_tokens_with_effective_limits():
    f = Filter()
    body = _turn(1, identical=False)
    body["messages"].insert(
        0,
        {
            "role": "system",
            "content": (
                "max {{MAX_TOOL_CALLS_PER_TURN}} / "
                "loop {{MAX_CONSECUTIVE_TOOL_CALLS}}"
            ),
        },
    )
    __user__ = {"id": "u1", "valves": {"MAX_TOOL_CALLS_PER_TURN": 5}}
    out = _run(
        f.request(body, __user__=__user__, __model__=_model_workspace())
    )
    assert out["messages"][0]["content"] == "max 5 / loop 4"


def test_request_substitutes_multiple_system_messages_pre_normalize():
    # The request hook runs BEFORE normalize_messages_for_model(), so the
    # body may carry several system messages; all are substituted.
    f = Filter()
    body = _turn(1, identical=False)
    body["messages"].insert(0, {"role": "system", "content": "a {{MAX_TOOL_CALLS_PER_TURN}}"})
    body["messages"].insert(1, {"role": "system", "content": "b {{MAX_CONSECUTIVE_TOOL_CALLS}}"})
    out = _run(f.request(body, __model__=_model_workspace()))
    assert out["messages"][0]["content"] == "a 15"
    assert out["messages"][1]["content"] == "b 4"


def test_request_fail_open_is_critical_and_rate_limited(caplog):
    tcg._RATE_LIMITED_WARN_LAST.clear()
    caplog.set_level(logging.CRITICAL)
    f = Filter()
    # Malformed messages (non-dict) makes _analyse raise.
    body = {"model": "uuid-workspace", "messages": [None]}
    out = _run(f.request(body, __model__=_model_workspace()))
    assert out == body
    records = [r for r in caplog.records if "degrading to OPEN" in r.getMessage()]
    assert len(records) == 1
    assert records[0].levelno == logging.CRITICAL
    # Same error within the window is throttled (no duplicate critical line).
    _run(f.request(body, __model__=_model_workspace()))
    records = [r for r in caplog.records if "degrading to OPEN" in r.getMessage()]
    assert len(records) == 1
