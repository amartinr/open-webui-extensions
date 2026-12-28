"""Unit tests for the replay-effectiveness watchdog (ALG-R05).

The watchdog must distinguish a genuinely ineffective get_reasoning_format
patch from legitimate placeholder forcing: tool-call turns without reasoning,
plain assistant messages, thinking disabled, and the first request after the
patch is installed.

The snapshot is taken BEFORE the forcing step mutates every assistant, so an
existing reasoning_content key (including the explicit "" Open WebUI 0.13.5
writes on a tool-call turn) is evidence that the patch was applied.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deepseek_reasoning_replay import (
    _reasoning_replay_snapshot,
    _should_warn_replay_ineffective,
    _thinking_disabled,
)


def _msg(role: str, **extra) -> dict:
    msg = {"role": role, "content": ""}
    msg.update(extra)
    return msg


def test_snapshot_counts_reasoning_evidence_before_forcing():
    messages = [
        _msg("system", content="sys"),
        _msg("user", content="hi"),
        # Tool-call turn with the explicit empty field Open WebUI 0.13.5 adds.
        _msg(
            "assistant",
            content=None,
            tool_calls=[{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
            reasoning_content="",
        ),
        _msg("tool", tool_call_id="c1", content="result"),
        # Plain assistant with real reasoning.
        _msg("assistant", content="answer", reasoning_content="real chain"),
        # Assistant without the field at all.
        _msg("assistant", content="plain"),
    ]

    assistants, tool_call_assistants, with_field, real = _reasoning_replay_snapshot(
        messages
    )

    assert assistants == 3
    assert tool_call_assistants == 1
    assert with_field == 2  # explicit "" + real text
    assert real == 1  # only the non-empty value


def test_snapshot_ignores_non_assistant_messages():
    messages = [
        _msg("user", content="hi"),
        _msg("tool", tool_call_id="c1", content="result"),
    ]
    assert _reasoning_replay_snapshot(messages) == (0, 0, 0, 0)


def test_snapshot_handles_none_and_empty_list():
    assert _reasoning_replay_snapshot(None) == (0, 0, 0, 0)
    assert _reasoning_replay_snapshot([]) == (0, 0, 0, 0)


def test_thinking_disabled_variants():
    assert _thinking_disabled({"thinking": {"type": "disabled"}}) is True
    assert _thinking_disabled({"thinking": {"type": "enabled"}}) is False
    assert _thinking_disabled({"thinking": None}) is False
    assert _thinking_disabled({}) is False


def _decide(**overrides):
    base = dict(
        replay_enabled=True,
        patch_active=True,
        patch_newly_installed=False,
        forced=3,
        history_has_tool_calls=True,
        thinking_disabled=False,
        assistants_with_reasoning_field=0,
    )
    base.update(overrides)
    return _should_warn_replay_ineffective(**base)


def test_warns_when_patch_active_but_no_reasoning_field_evidence():
    assert _decide() is True


def test_does_not_warn_when_any_assistant_carried_the_field():
    # Includes the explicit "" Open WebUI 0.13.5 adds: patch was applied.
    assert _decide(assistants_with_reasoning_field=1) is False


def test_does_not_warn_on_the_request_that_installed_the_patch():
    assert _decide(patch_newly_installed=True) is False


def test_does_not_warn_when_thinking_is_disabled():
    assert _decide(thinking_disabled=True) is False


def test_does_not_warn_when_patch_is_not_active():
    assert _decide(patch_active=False) is False


def test_does_not_warn_when_nothing_was_forced():
    assert _decide(forced=0) is False


def test_does_not_warn_without_tool_call_history():
    assert _decide(history_has_tool_calls=False) is False


def test_does_not_warn_when_replay_valve_is_off():
    assert _decide(replay_enabled=False) is False
