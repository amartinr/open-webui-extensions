"""Truncation behaviour of the payload_inspector filter."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from payload_inspector import Filter  # noqa: E402


def _body(*messages):
    return {"model": "agent_loop_guard.model", "messages": list(messages)}


def test_truncates_long_string_content():
    f = Filter()
    out = f._truncate_body(
        _body({"role": "user", "content": "x" * 100}), preview_len=10
    )
    assert out["messages"][0]["content"] == "xxxxxxxxxx... [100 chars total]"


def test_short_string_content_unchanged():
    f = Filter()
    out = f._truncate_body(
        _body({"role": "user", "content": "hello"}), preview_len=80
    )
    assert out["messages"][0]["content"] == "hello"


def test_content_none_does_not_raise():
    f = Filter()
    body = _body(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call-1"}],
        }
    )
    out = f._truncate_body(body, preview_len=10)
    assert out["messages"][0]["content"] is None


def test_system_message_untouched():
    f = Filter()
    long_system = "s" * 500
    out = f._truncate_body(
        _body({"role": "system", "content": long_system}), preview_len=10
    )
    assert out["messages"][0]["content"] == long_system


def test_multimodal_list_content_preserved_and_base64_summarized():
    f = Filter()
    data_uri = "data:image/png;base64," + "A" * 5000
    body = _body(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "t" * 100},
                {"type": "image_url", "image_url": {"url": data_uri}},
            ],
        }
    )
    out = f._truncate_body(body, preview_len=10)
    parts = out["messages"][0]["content"]
    assert parts[0]["text"] == "tttttttttt... [100 chars total]"
    summarized = parts[1]["image_url"]["url"]
    assert summarized.startswith("data:image/png;base64,...")
    assert "A" * 100 not in summarized
    assert f"{len(data_uri)} chars total" in summarized


def test_original_body_not_mutated():
    f = Filter()
    body = _body({"role": "user", "content": "x" * 100})
    original = body["messages"][0]["content"]
    f._truncate_body(body, preview_len=10)
    assert body["messages"][0]["content"] == original
