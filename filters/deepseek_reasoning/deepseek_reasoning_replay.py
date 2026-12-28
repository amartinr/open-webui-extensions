"""
title: DeepSeek Reasoning Replay
id: deepseek_reasoning_replay
author: A. Martin
author_url: https://github.com/amartinr
git_url: https://github.com/amartinr/open-webui-extensions.git
description: Request filter that enforces the DeepSeek reasoning_content contract on every provider call (including tool-call continuations). Forces a non-empty reasoning_content on assistant messages once tool-calling is in scope, optionally replays the real reasoning text by monkey-patching Open WebUI's get_reasoning_format for pipe models, and runs an evidence-based degradation watchdog. Leaves thinking passthrough untouched. Global always-on, fail-open, deterministic; runs before the pipe (priority 20).
required_open_webui_version: 0.13.5
version: 1.0.0
licence: MIT
"""

import logging
import time
from typing import Optional

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

_REASONING_REPLAY_PATCHED = False
# Per-slot throttle for _rate_limited_warning: {slot key: last emission}.
_RATE_LIMITED_WARN_LAST: dict[str, float] = {}
_RATE_LIMITED_WARN_INTERVAL = 300.0


def _rate_limited_warning(key: str, level: str, msg: str, *args) -> bool:
    """Emit a log line at most once per 5 minutes, PER WARNING SLOT."""
    now = time.monotonic()
    last = _RATE_LIMITED_WARN_LAST.get(key, 0.0)
    if now - last < _RATE_LIMITED_WARN_INTERVAL:
        return False
    _RATE_LIMITED_WARN_LAST[key] = now
    if level == "critical":
        log.critical(msg, *args)
    elif level == "warning":
        log.warning(msg, *args)
    else:
        log.info(msg, *args)
    return True


def _install_reasoning_replay_patch() -> bool:
    """Monkey-patch Open WebUI's get_reasoning_format so pipe models replay the
    REAL reasoning text as `reasoning_content` on tool-call continuations.

    Open WebUI's get_reasoning_format() returns None for every OpenAI-compatible
    model (owned_by='openai'), so convert_output_to_messages() DISCARDS the
    stored reasoning when it rebuilds assistant history for a tool-call
    continuation (verified against the open-webui source: with
    reasoning_format=None the reasoning block is skipped). The replayed
    assistant then reaches the gateway without reasoning_content and the filter
    can only force a single-space placeholder. Patching get_reasoning_format to
    return 'reasoning_content' for pipe models makes Open WebUI rebuild the
    assistant with the real text (reasoning_format='reasoning_content' ->
    pending_reasoning -> message['reasoning_content']).

    Scoped to pipe models only (owned_by='openai' AND a 'pipe' key), so direct
    OpenAI connections and Ollama/llama.cpp models keep their original
    behavior. Fails open: if Open WebUI changes these internals the patch
    raises and the filter falls back to placeholder forcing (no crash).
    Idempotent via a module marker.

    Returns True when the patch is (or was) active.
    """
    global _REASONING_REPLAY_PATCHED
    if _REASONING_REPLAY_PATCHED:
        return True
    try:
        from open_webui.utils import middleware as _mw

        current = _mw.get_reasoning_format
        if getattr(current, "_alg_reasoning_patched", False):
            _REASONING_REPLAY_PATCHED = True
            return True

        original = current

        def _patched(model):
            result = original(model)
            if result is not None:
                return result
            if (
                isinstance(model, dict)
                and model.get("owned_by") == "openai"
                and model.get("pipe")
            ):
                return "reasoning_content"
            return result

        _patched._alg_reasoning_patched = True
        _mw.get_reasoning_format = _patched
        _REASONING_REPLAY_PATCHED = True
        log.info(
            "deepseek-reasoning-replay: reasoning replay patch installed "
            "(REPLAY_REASONING_TEXT valve on)"
        )
    except Exception as exc:
        # Rate-limited: with the valve on and the failure persistent, this
        # would otherwise fire on every request.
        _rate_limited_warning(
            "reasoning_replay_patch_install",
            "warning",
            "deepseek-reasoning-replay: could not install reasoning replay patch "
            "(falling back to placeholder forcing): %s",
            str(exc),
        )
    return _REASONING_REPLAY_PATCHED


# --------------------------------------------------------------------------
# DeepSeek reasoning forcing (transport-independent)
# --------------------------------------------------------------------------
#
# DeepSeek requires `reasoning_content` on every assistant message of a
# tool-calling history; a missing field silently degrades multi-turn reasoning.
# This is the DeepSeek API contract — it applies through ANY OpenAI-compatible
# gateway. LiteLLM itself warns about it (transformation.py): when the field is
# missing it injects a blank placeholder and the model receives an empty
# reasoning chain. Open WebUI rebuilds assistant messages from stored output
# items and, for OpenAI-compatible providers (owned_by='openai', which includes
# LiteLLM and Bifrost), omits `reasoning_content` on tool-call continuations.
# The request hook runs on every provider call, including tool-call
# continuations, so this filter forces the field (a single space is enough for
# DeepSeek to keep reasoning — and it matches the placeholder LiteLLM would
# inject anyway).


def _messages_summary(messages: list, verbose: bool = False) -> str:
    """Compact per-message shape summary for diagnostics.

    One token per message: role + flags — T (has tool_calls), R (has
    reasoning_content), c (content is a list).

    With `verbose=True` the reasoning flag distinguishes R0 (present-but-
    empty — the dangerous case for DeepSeek: an empty reasoning chain is
    replayed to the model) from R<n> (present with text of length n).
    """
    parts = []
    for m in messages if isinstance(messages, list) else []:
        if not isinstance(m, dict):
            parts.append("?")
            continue
        role = m.get("role", "?")
        flags = ""
        if isinstance(m.get("tool_calls"), list) and len(m["tool_calls"]) > 0:
            flags += "T"
        rc = m.get("reasoning_content")
        if isinstance(rc, str):
            if verbose:
                flags += "R0" if rc == "" else f"R{len(rc)}"
            else:
                flags += "R"
        if isinstance(m.get("content"), list):
            flags += "c"
        parts.append(f"{role}{flags or '-'}")
    return "[" + " ".join(parts) + "]"


def _history_has_tool_calls(messages: list) -> bool:
    """True when the history contains an assistant message with tool calls."""
    return any(
        isinstance(msg, dict)
        and msg.get("role") == "assistant"
        and isinstance(msg.get("tool_calls"), list)
        and len(msg["tool_calls"]) > 0
        for msg in messages
    )


def _force_reasoning_content_on_assistant(messages: list) -> int:
    """Guarantee every assistant message carries a non-empty `reasoning_content`.

    DeepSeek silently degrades multi-turn reasoning when a tool-calling
    history replays an assistant message without `reasoning_content`.
    Open WebUI rebuilds assistant messages without the field on tool-call
    continuations, and LiteLLM treats a MISSING or EMPTY ("") value as
    absent: it injects a single-space placeholder and warns about it
    (transformation.py, "DeepSeek thinking mode"). Forcing a single space
    is exactly what LiteLLM would inject anyway, so the placeholder is
    explicit and the warning is silenced.

    Returns the number of assistant messages that were forced (diagnostics).
    """
    forced = 0
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            if not isinstance(msg.get("reasoning_content"), str) or not msg["reasoning_content"]:
                msg["reasoning_content"] = " "
                forced += 1
    return forced


def _force_reasoning_on_gateway_payload(body: dict) -> int:
    """Force `reasoning_content` on assistant messages once tool-calling is in
    scope (request `tools` or tool-call history). DeepSeek contract fix,
    transport-independent (validated against LiteLLM + Bifrost).

    Never touches user/system/tool messages and is deterministic, so the
    provider prefix cache is not invalidated by the rewrite.

    Returns the number of assistant messages that were forced (diagnostics).
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0
    has_tools = isinstance(body.get("tools"), list) and len(body["tools"]) > 0
    if not (has_tools or _history_has_tool_calls(messages)):
        return 0
    return _force_reasoning_content_on_assistant(messages)


def _reasoning_replay_snapshot(messages: list) -> tuple[int, int, int, int]:
    """Snapshot assistant reasoning state BEFORE the forcing step mutates it.

    The forced placeholder overwrites missing/empty reasoning_content with a
    single space, so the watchdog must inspect the rebuilt history first.

    Returns (assistants, tool_call_assistants, with_reasoning_field,
    real_reasoning). `with_reasoning_field` counts assistant messages that
    already carry a reasoning_content key, including the explicit empty string
    Open WebUI 0.13.5 adds to a tool-call turn when the reasoning format is
    active. Any such key is evidence that the replay patch was applied.
    """
    assistants = tool_call_assistants = with_reasoning_field = real_reasoning = 0
    for msg in messages if isinstance(messages, list) else []:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        assistants += 1
        if isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
            tool_call_assistants += 1
        if "reasoning_content" in msg:
            with_reasoning_field += 1
            value = msg.get("reasoning_content")
            if isinstance(value, str) and value:
                real_reasoning += 1
    return (
        assistants,
        tool_call_assistants,
        with_reasoning_field,
        real_reasoning,
    )


def _thinking_disabled(body: dict) -> bool:
    """True when the request explicitly disables provider-side reasoning."""
    thinking = body.get("thinking")
    return isinstance(thinking, dict) and thinking.get("type") == "disabled"


def _should_warn_replay_ineffective(
    *,
    replay_enabled: bool,
    patch_active: bool,
    patch_newly_installed: bool,
    forced: int,
    history_has_tool_calls: bool,
    thinking_disabled: bool,
    assistants_with_reasoning_field: int,
) -> bool:
    """Whether the replay watchdog should emit its degradation warning.

    Warn only when the patch is active, it was not installed by this very
    request (whose history was rebuilt before installation), the request is
    not deliberately thinking-disabled, and NO assistant already carried a
    reasoning_content field before forcing. Any field (including "") is
    evidence that Open WebUI applied the reasoning format; forcing then only
    fills the legitimate empty cases.
    """
    return bool(
        replay_enabled
        and patch_active
        and not patch_newly_installed
        and forced > 0
        and history_has_tool_calls
        and not thinking_disabled
        and assistants_with_reasoning_field == 0
    )


class Filter:
    class Valves(BaseModel):
        priority: int = Field(
            default=20,
            description=(
                "Request-hook execution order (lower runs first). Default 20 "
                "runs after attached files cleanup (10) and before tool call "
                "guard (30)."
            ),
        )
        model_pattern: str = Field(
            default="deepseek",
            description=(
                "Secondary case-insensitive substring matched against the "
                "resolved pipe model id. The filter only runs for pipe models "
                "whose resolved id contains this pattern. Empty matches every "
                "pipe model. Default: 'deepseek'."
            ),
        )
        REPLAY_REASONING_TEXT: bool = Field(
            default=True,
            description=(
                "Replay the REAL reasoning text on tool-call continuations by "
                "monkey-patching Open WebUI's get_reasoning_format for pipe "
                "models. Without it, Open WebUI discards the reasoning when "
                "rebuilding assistant history and the filter can only force a "
                "single-space placeholder. Fragile: depends on Open WebUI "
                "internals; fails open (falls back to placeholder forcing). "
                "On by default."
            ),
        )
        DEBUG_LOG: bool = Field(
            default=False,
            description=(
                "Per-request reasoning diagnostics: messages summary with R0 "
                "(present-but-empty) vs R<n> (text length) reasoning flags and "
                "the last assistant reasoning_content length/empty/prefix. "
                "Off by default — verbose, only needed when debugging reasoning "
                "behavior."
            ),
        )

    def __init__(self):
        self.valves = self.Valves()

    async def request(
        self,
        body: dict,
        __model__: Optional[dict] = None,
    ) -> dict:
        model = __model__ if isinstance(__model__, dict) else {}
        if not model.get("pipe"):
            return body
        info = model.get("info")
        resolved_model_id = (
            (info.get("base_model_id") if isinstance(info, dict) else None)
            or body.get("model", "")
            or ""
        )
        pattern = (getattr(self.valves, "model_pattern", "") or "").strip().lower()
        if pattern and pattern not in str(resolved_model_id).lower():
            return body

        try:
            messages = body.get("messages")
            if not isinstance(messages, list):
                return body

            # Open WebUI discards the real reasoning text when rebuilding
            # assistant history for OpenAI-compatible models
            # (get_reasoning_format -> None). With REPLAY_REASONING_TEXT on,
            # patch get_reasoning_format so the real text is replayed as
            # reasoning_content on tool-call continuations. The initial
            # request installs it before any continuation is rebuilt; the
            # patch is idempotent.
            replay_enabled = bool(getattr(self.valves, "REPLAY_REASONING_TEXT", False))
            patch_was_active = _REASONING_REPLAY_PATCHED
            if replay_enabled:
                _install_reasoning_replay_patch()
            # A patch installed by THIS request is too late for the history
            # that Open WebUI already rebuilt for it: skip one watchdog cycle
            # instead of reporting a guaranteed transient degradation.
            patch_newly_installed = (
                replay_enabled and not patch_was_active and _REASONING_REPLAY_PATCHED
            )
            # Must be captured before forcing mutates every assistant.
            replay_snapshot = (
                _reasoning_replay_snapshot(messages)
                if replay_enabled
                else (0, 0, 0, 0)
            )

            # --- DeepSeek reasoning forcing ---------------------------------
            forced = _force_reasoning_on_gateway_payload(body)
            has_tools = isinstance(body.get("tools"), list) and len(body["tools"]) > 0
            if getattr(self.valves, "DEBUG_LOG", False):
                params = {
                    k: v
                    for k, v in body.items()
                    if k not in ("messages", "tools", "model", "metadata", "files")
                }
                log.info(
                    "deepseek-reasoning-replay: forced=%d "
                    "(model=%s, tools=%s, history_has_tool_calls=%s) "
                    "| messages: %s | params: %s",
                    forced,
                    resolved_model_id,
                    has_tools,
                    _history_has_tool_calls(messages),
                    _messages_summary(messages, verbose=True),
                    params,
                )
                last_rc = None
                for m in reversed(messages):
                    if isinstance(m, dict) and m.get("role") == "assistant":
                        last_rc = m.get("reasoning_content")
                        break
                if isinstance(last_rc, str):
                    preview = last_rc[:80].replace("\n", "\\n")
                    log.info(
                        "deepseek-reasoning-replay: last assistant "
                        "reasoning_content len=%d empty=%s preview=%r",
                        len(last_rc),
                        last_rc == "",
                        preview,
                    )
                elif last_rc is None:
                    log.info(
                        "deepseek-reasoning-replay: last assistant has NO "
                        "reasoning_content field"
                    )
                else:
                    log.info(
                        "deepseek-reasoning-replay: last assistant "
                        "reasoning_content is non-string (%s)",
                        type(last_rc).__name__,
                    )

            # --- Replay-effectiveness watchdog -------------------------------
            if _should_warn_replay_ineffective(
                replay_enabled=replay_enabled,
                patch_active=_REASONING_REPLAY_PATCHED,
                patch_newly_installed=patch_newly_installed,
                forced=forced,
                history_has_tool_calls=_history_has_tool_calls(messages),
                thinking_disabled=_thinking_disabled(body),
                assistants_with_reasoning_field=replay_snapshot[2],
            ):
                _rate_limited_warning(
                    "replay_effectiveness_watchdog",
                    "warning",
                    "deepseek-reasoning-replay: REPLAY_REASONING_TEXT is on and "
                    "the patch is installed, but no assistant in this "
                    "tool-call history carried a reasoning_content field before "
                    "forcing (forced=%d, tool_call_assistants=%d, "
                    "real_reasoning=%d) — Open WebUI may not be replaying "
                    "reasoning on this request (internals changed, or the "
                    "history was rebuilt before the patch was installed). "
                    "Enable DEBUG_LOG to inspect. Degrading to placeholder "
                    "forcing.",
                    forced,
                    replay_snapshot[1],
                    replay_snapshot[3],
                )
        except Exception as exc:
            _rate_limited_warning(
                "deepseek_reasoning_replay_fail_open",
                "warning",
                "deepseek-reasoning-replay: request transform failed "
                "(fail-open): %s",
                exc,
            )
        return body
