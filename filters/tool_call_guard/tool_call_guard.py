"""
title: Tool Call Guard
id: tool_call_guard
author: A. Martin
author_url: https://github.com/amartinr
git_url: https://github.com/amartinr/open-webui-extensions.git
description: Request filter that detects tool-calling loops and runaway tool budgets on every provider call, replaces the offending tool result with a guard message, emits notifications/status, applies TOOL_BLOCKLIST, resolves per-user limit overrides, and substitutes effective budget tokens into the system prompt. Global always-on, fail-open with a critical rate-limited warning (guard degrades to open on error); runs before the pipe (priority 30).
required_open_webui_version: 0.13.5
version: 1.0.0
licence: MIT
"""

import json
import logging
import re
import time
from typing import Optional

from pydantic import BaseModel, Field, model_validator

log = logging.getLogger(__name__)

GUARD_MARKER = "[Tool call budget exhausted]"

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


# --------------------------------------------------------------------------
# Message templates (single source of truth)
# --------------------------------------------------------------------------

MSG_TOOL_LOOP = (
    "{marker} - loop detected\n"
    "{tool}: {total} identical calls exceed the limit.\n"
    "Stop repeating. Try a different tool or summarise what you have."
)

MSG_TOOL_RUNAWAY = (
    "{marker} - turn limit reached\n"
    "You've used all {max_calls} allowed calls this turn (attempted {total}).\n"
    "No more tools available. Summarise what you have."
)

MSG_NOTIFY_LOOP = "\U0001f527 {tool} budget exhausted after too many identical calls."
MSG_NOTIFY_RUNAWAY = "\U0001f527 Tool call budget exhausted ({total}/{max_calls})."
MSG_COUNTER = "\U0001f527 Remaining tool calls: {remaining}/{max_calls}"


def _build_guard_message(
    status: str, tool: str | None, total: int, max_calls: int
) -> str:
    """Build the text that replaces the tool result when budget is exhausted."""
    if status == "loop":
        return MSG_TOOL_LOOP.format(marker=GUARD_MARKER, tool=tool, total=total)
    elif status == "runaway":
        return MSG_TOOL_RUNAWAY.format(
            marker=GUARD_MARKER, total=total, max_calls=max_calls
        )
    return ""


# --------------------------------------------------------------------------
# System-prompt budget templating (effective valves -> system prompt)
# --------------------------------------------------------------------------
#
# Open WebUI resolves only its OWN variables in a model's system prompt
# ({{CURRENT_DATE}}, {{USER_NAME}}, {{chat.variables.*}}, {{user.variables.*}},
# {{prompt}}...) — verified in backend/open_webui/utils/payload.py
# resolve_system_prompt(): render_chat_variables / render_user_variables /
# prompt_variables_template / prompt_template are all scoped to their own
# token families, none is a catch-all, so ANY other {{...}} token survives
# byte-identical and arrives in body["messages"] as a role:"system" message
# with string content.
#
# The filter substitutes the EFFECTIVE guard limits here, on every provider
# call, so the model sees the same numbers the guard enforces (both derive
# from the same valves via Filter._effective_limits). Deterministic per valve
# state → the provider prefix cache is not churned between requests (only an
# admin or per-user valve change alters the output — exactly when the model
# SHOULD see a new budget). Fail-open: no system message or no token → payload
# untouched.

_SYSTEM_TOKEN_MAX_CALLS = "{{MAX_TOOL_CALLS_PER_TURN}}"
_SYSTEM_TOKEN_MAX_CONSECUTIVE = "{{MAX_CONSECUTIVE_TOOL_CALLS}}"


def _resolve_budget_tokens_in_system_prompt(
    messages: list,
    max_calls: int,
    max_consecutive: int,
) -> int:
    """Replace budget tokens in the system prompt with effective values.

    `max_calls` / `max_consecutive` are the EFFECTIVE limits (user override
    already applied by the caller via _effective_limits). A limit of 0
    (disabled) renders as the word "unlimited" so the model is never told to
    make zero calls. Only role:"system" messages with string content are
    touched (multimodal list content is skipped defensively); user/assistant/
    tool messages are never modified. Runs on every provider call; because
    Open WebUI rebuilds messages per iteration, the token reappears and
    substitution is idempotent.

    Returns the number of (message, token) pairs replaced (diagnostics).
    """
    replacements = {
        _SYSTEM_TOKEN_MAX_CALLS: "unlimited" if max_calls <= 0 else str(max_calls),
        _SYSTEM_TOKEN_MAX_CONSECUTIVE: (
            "unlimited" if max_consecutive <= 0 else str(max_consecutive)
        ),
    }
    replaced = 0
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "system":
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            continue  # defensive: list/multimodal content is never touched
        for token, value in replacements.items():
            if token in content:
                content = content.replace(token, value)
                replaced += 1
        msg["content"] = content
    return replaced


class Filter:
    class Valves(BaseModel):
        priority: int = Field(
            default=30,
            description=(
                "Request-hook execution order (lower runs first). Default 30 "
                "runs after attached files cleanup (10) and reasoning replay "
                "(20)."
            ),
        )
        model_pattern: str = Field(
            default="agent_loop_guard",
            description=(
                "Secondary case-insensitive substring matched against the "
                "resolved pipe model id. The filter only runs for pipe models "
                "whose resolved id contains this pattern. Empty matches every "
                "pipe model. Default: 'agent_loop_guard'."
            ),
        )
        MAX_TOOL_CALLS_PER_TURN: int = Field(
            default=15,
            description="Max tool calls ALLOWED in a turn; the guard fires on "
            "the first call beyond the limit. Set to 0 to disable.",
        )
        MAX_CONSECUTIVE_TOOL_CALLS: int = Field(
            default=4,
            ge=3,
            description="Max consecutive identical tool calls before budget is exhausted (min 3).",
        )
        TOOL_BLOCKLIST: str = Field(
            default="",
            description="Comma-separated (or newline-separated) tool names to REMOVE from the agent's tool list. "
            'Example: "delete_file, terminal_execute".',
        )
        DEBUG_LOG: bool = Field(
            default=False,
            description="Per-request guard diagnostics: system-prompt budget "
            "templating counts and effective limits. Off by default.",
        )

        @model_validator(mode="after")
        def _check_runaway_gt_loop(self):
            """Ensure MAX_TOOL_CALLS_PER_TURN > MAX_CONSECUTIVE_TOOL_CALLS
            when both are enabled."""
            runaway = self.MAX_TOOL_CALLS_PER_TURN
            loop = self.MAX_CONSECUTIVE_TOOL_CALLS
            if runaway > 0 and loop >= runaway:
                raise ValueError(
                    f"MAX_TOOL_CALLS_PER_TURN ({runaway}) must be greater than "
                    f"MAX_CONSECUTIVE_TOOL_CALLS ({loop})."
                )
            return self

    class UserValves(BaseModel):
        MAX_TOOL_CALLS_PER_TURN: int = Field(
            default=0,
            ge=0,
            description="Max tool calls in a turn. 0 = use admin default.",
        )
        MAX_CONSECUTIVE_TOOL_CALLS: int = Field(
            default=0,
            ge=0,
            description="Max consecutive identical tool calls. 0 = use admin default.",
        )

    def __init__(self):
        self.valves = self.Valves()

    # ------------------------------------------------------------------
    # Tool blocklist helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_tool_list(raw: str) -> set[str]:
        if not raw or not raw.strip():
            return set()
        return {t.strip() for t in re.split(r"[,\n\r]+", raw) if t.strip()}

    def _apply_tool_blocklist(self, body: dict) -> None:
        raw = getattr(self.valves, "TOOL_BLOCKLIST", "")
        if not raw or not raw.strip():
            return
        tools = body.get("tools", [])
        if not tools:
            return
        blocked = self._parse_tool_list(raw)
        actual_names = {
            t.get("function", {}).get("name") for t in tools if t.get("function", {})
        }
        unknown = blocked - actual_names
        if unknown:
            log.warning("TOOL_BLOCKLIST contains unknown names: %s", sorted(unknown))
        body["tools"][:] = [
            t for t in tools if t.get("function", {}).get("name") not in blocked
        ]
        tool_choice = body.get("tool_choice")
        if isinstance(tool_choice, str) and tool_choice in blocked:
            body.pop("tool_choice", None)

    # ------------------------------------------------------------------
    # Valve resolution
    # ------------------------------------------------------------------
    #
    # Two valve scopes feed the guard limits:
    #   - ADMIN: self.valves (Filter.Valves) — the function's stored admin
    #     configuration, which Open WebUI overwrites on every request. A
    #     MAX_TOOL_CALLS_PER_TURN of 0 means "runaway guard disabled".
    #   - USER:  Filter.UserValves — per-user overrides delivered by Open
    #     WebUI inside `__user__["valves"]` on every request. A value of
    #     0 means "no override: use the admin value".
    # Effective limit = user override when non-zero, else the admin value.

    def _extract_user_valves(self, __user__: Optional[dict]):
        """Return the request's UserValves override, or None.

        Open WebUI passes per-user filter valves as an instance of this
        filter's `UserValves` under `__user__["valves"]`. Requests that
        bypass the normal path carry no such key — None means "no user
        override", so the admin values in self.valves apply as-is.

        Defensive about shape (UserValves instance, plain dict, or any
        BaseModel with model_dump()) and fail-open: unknown keys are dropped
        and validation errors degrade to None — a malformed user valve must
        never break the request.
        """
        if not isinstance(__user__, dict):
            return None
        raw = __user__.get("valves")
        if raw is None:
            return None
        if isinstance(raw, self.UserValves):
            return raw
        if isinstance(raw, dict):
            payload = {k: v for k, v in raw.items() if v is not None}
        else:
            dump = getattr(raw, "model_dump", None)
            if not callable(dump):
                return None
            payload = {k: v for k, v in dump().items() if v is not None}
        try:
            return self.UserValves(**payload)
        except Exception:
            return None

    def _resolve_limit(self, user_val: int, admin_val: int) -> int:
        """Effective limit: the user's non-zero override, else the admin value.

        `user_val` comes from the per-user UserValves (0 = defer);
        `admin_val` from the function's admin valves in self.valves. An admin
        MAX_TOOL_CALLS_PER_TURN of 0 (runaway disabled) is preserved when the
        user defers, and replaced when the user sets a non-zero value.
        """
        return user_val if user_val > 0 else admin_val

    def _effective_limits(self, user_valves=None) -> tuple[int, int]:
        """(max_calls, max_consecutive) EFFECTIVE limits — single source of truth.

        Admin values come from self.valves (the function's stored admin
        config); a non-zero per-user override (UserValves, 0 = defer)
        replaces the admin value. Used by BOTH _analyse() (the thresholds the
        guard enforces) and the system-prompt budget templating, so the
        numbers substituted into the prompt can never disagree with the
        guard.
        """
        user_max = (
            user_valves.MAX_TOOL_CALLS_PER_TURN if user_valves is not None else 0
        )
        user_loop = (
            user_valves.MAX_CONSECUTIVE_TOOL_CALLS
            if user_valves is not None
            else 0
        )
        return (
            self._resolve_limit(user_max, self.valves.MAX_TOOL_CALLS_PER_TURN),
            self._resolve_limit(user_loop, self.valves.MAX_CONSECUTIVE_TOOL_CALLS),
        )

    # ------------------------------------------------------------------
    # Tool-call analysis
    # ------------------------------------------------------------------

    def _analyse(
        self,
        body: dict,
        user_valves=None,
        user_id: Optional[str] = None,
    ) -> tuple[bool, str | None, str, int, int]:
        """Analyse tool calls and decide if the guard should fire.

        `user_valves` is the per-user UserValves override (None when the
        request carries none): non-zero fields replace the admin values,
        0 defers to the admin valves in self.valves. `user_id` is only used
        to tag the rate-limited constraint warning.

        Returns (should_block, tool_to_blame, block_kind, total, max_calls).

        block_kind is 'loop' or 'runaway'.  When should_block is False
        the other return values are meaningless.
        """
        messages = body.get("messages", [])
        max_calls, max_consecutive = self._effective_limits(user_valves)

        # Extract real tool calls (skip those whose result was replaced by the guard)
        history: list[dict] = []

        # First pass: identify guard-replaced results
        guarded_ids: set[str] = set()
        for msg in reversed(messages):
            if msg.get("role") == "user":
                break
            if msg.get("role") == "tool":
                content = msg.get("content", "")
                if isinstance(content, str) and GUARD_MARKER in content:
                    guarded_ids.add(msg.get("tool_call_id", ""))

        # Second pass: collect real calls, skipping guarded ones
        for msg in reversed(messages):
            if msg.get("role") == "user":
                break
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    if tc.get("id", "") in guarded_ids:
                        continue
                    try:
                        args = json.loads(tc["function"]["arguments"])
                    except (json.JSONDecodeError, KeyError):
                        args = {}
                    history.append({"name": tc["function"]["name"], "args": args})
        history.reverse()

        total = len(history)

        # --- Constraint watchdog (rate-limited) -------------------------------
        # Effective limits are resolved PER FIELD (user override > 0 else the
        # admin value), so the pair can violate the admin-side rule
        # "runaway > loop": UserValves has no validator of its own, and the
        # admin model_validator only ever sees the admin scope. With
        # loop >= runaway the loop threshold is effectively unreachable — the
        # runaway cap fires first (a loop can only trip on an all-identical
        # history exactly at the cap boundary) — so blocks are reported as
        # 'runaway'. Warn (once per 5 min per user slot, keyed by user id)
        # and continue: requests keep working and the guard still caps the
        # turn. Gated on actual tool traffic so plain chats from a
        # misconfigured user stay silent.
        has_tool_traffic = bool(history) or (
            isinstance(body.get("tools"), list) and len(body["tools"]) > 0
        )
        if (
            has_tool_traffic
            and max_calls > 0
            and max_consecutive >= max_calls
        ):
            _rate_limited_warning(
                f"limits_constraint:{user_id or '-'}",
                "warning",
                "tool-call-guard: effective limits violate the "
                "runaway > loop constraint (user=%s, runaway=%d, loop=%d) — "
                "with loop >= runaway the loop threshold is effectively "
                "unreachable (the runaway cap fires first unless every call "
                "is identical); requests will usually block as 'runaway'. "
                "Fix the admin or per-user valves.",
                user_id or "-",
                max_calls,
                max_consecutive,
            )

        # Count consecutive identical calls
        consecutive = 0
        bad_tool = None
        if history:
            last_call = history[-1]
            for tc in reversed(history):
                if tc["name"] == last_call["name"] and tc["args"] == last_call["args"]:
                    consecutive += 1
                else:
                    break
            if consecutive >= 2:
                bad_tool = last_call["name"]

        # Loop detection: consecutive >= max_consecutive
        if max_consecutive > 0 and consecutive >= max_consecutive and bad_tool:
            return True, bad_tool, "loop", total, max_calls

        # Runaway: total > max_calls — the budget itself is ALLOWED: calls
        # 1..max_calls return their real results and the model may finish
        # cleanly within budget. The guard fires on the first call BEYOND the
        # limit, replacing that extra call's result. Only checked if no loop
        # fired first.
        if max_calls > 0 and total > max_calls:
            return True, None, "runaway", total, max_calls

        return False, None, "", total, max_calls

    async def request(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __event_emitter__=None,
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

            user_valves = self._extract_user_valves(__user__)
            user_id = (
                str(__user__.get("id", ""))
                if isinstance(__user__, dict) and __user__.get("id")
                else None
            )
            should_block, bad_tool, kind, total, max_calls = self._analyse(
                body, user_valves, user_id=user_id
            )

            log.info(
                "Tool Call Guard → model=%s (block=%s, kind=%s, tool=%s, "
                "total=%s, max=%s)",
                resolved_model_id,
                should_block,
                kind,
                bad_tool,
                total,
                max_calls,
            )

            # --- Block: replace last tool result ----------------------------
            if should_block:
                guard_msg = _build_guard_message(kind, bad_tool, total, max_calls)
                if guard_msg:
                    for i in range(len(messages) - 1, -1, -1):
                        msg = messages[i]
                        if isinstance(msg, dict) and msg.get("role") == "tool":
                            msg["content"] = guard_msg
                            log.info(
                                "Tool result replaced with guard (kind=%s, tool=%s)",
                                kind,
                                bad_tool,
                            )
                            break

                if __event_emitter__:
                    try:
                        if kind == "loop":
                            await __event_emitter__(
                                {
                                    "type": "notification",
                                    "data": {
                                        "type": "error",
                                        "content": MSG_NOTIFY_LOOP.format(
                                            tool=bad_tool
                                        ),
                                    },
                                }
                            )
                        elif kind == "runaway":
                            await __event_emitter__(
                                {
                                    "type": "notification",
                                    "data": {
                                        "type": "error",
                                        "content": MSG_NOTIFY_RUNAWAY.format(
                                            total=total, max_calls=max_calls
                                        ),
                                    },
                                }
                            )
                    except Exception:
                        log.warning("Failed to emit event (non-fatal)", exc_info=True)

            # --- Always show counter pill if there are tool calls -----------
            if __event_emitter__ and max_calls > 0 and total > 0:
                remaining = max(0, max_calls - total)
                try:
                    await __event_emitter__(
                        {
                            "type": "status",
                            "data": {
                                "description": MSG_COUNTER.format(
                                    remaining=remaining, max_calls=max_calls
                                ),
                                "done": True,
                                "hidden": False,
                            },
                        }
                    )
                except Exception:
                    pass

            # --- Apply blocklist ---------------------------------------------
            self._apply_tool_blocklist(body)

            # --- System-prompt budget templating -----------------------------
            max_calls_eff, max_consecutive_eff = self._effective_limits(
                user_valves
            )
            replaced = _resolve_budget_tokens_in_system_prompt(
                messages, max_calls_eff, max_consecutive_eff
            )
            if getattr(self.valves, "DEBUG_LOG", False):
                log.info(
                    "tool-call-guard: system-prompt budget tokens replaced=%d "
                    "(max_calls=%s, max_consecutive=%s)",
                    replaced,
                    max_calls_eff,
                    max_consecutive_eff,
                )
        except Exception as exc:
            # Fail-open is a semantic change from the old pipe guard: the
            # safety net silently degrades to open, so make it loud (critical,
            # rate-limited) and return the body untouched.
            _rate_limited_warning(
                "tool_call_guard_fail_open",
                "critical",
                "tool-call-guard: request guard failed — degrading to OPEN "
                "(no loop/runaway protection for matching requests) (fail-open): %s",
                exc,
            )
        return body
