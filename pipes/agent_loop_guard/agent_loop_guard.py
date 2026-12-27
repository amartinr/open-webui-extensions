"""
title: Agent Loop Guard
id: agent_loop_guard
author: A. Martin
author_url: https://github.com/amartinr
git_url: https://github.com/amartinr/open-webui-extensions.git
description: Manifold pipe and gateway transport for protected models. Discovers gateway models, builds templated gateway headers/auth, proxies requests and filters SSE streams. Tool-call guard, DeepSeek reasoning replay and attached-files cleanup are provided by global request filters (tool_call_guard, deepseek_reasoning_replay, attached_files_cleanup) that run before the pipe on every provider call.
required_open_webui_version: 0.13.5
requirements: httpx, pydantic
version: 3.0.0
licence: MIT
"""

from pydantic import BaseModel, Field
from typing import AsyncGenerator, Awaitable, Callable, Optional
import httpx
import json
import logging

log = logging.getLogger(__name__)


class Pipe:
    class Valves(BaseModel):
        GATEWAY_BASE_URL: str = Field(
            default="",
            description="Base URL for the OpenAI-compatible gateway (e.g. LiteLLM).",
        )
        GATEWAY_AUTH_HEADER: str = Field(
            default="Authorization",
            description="HTTP header name for the API key (e.g. 'Authorization', 'x-api-key').",
        )
        GATEWAY_AUTH_VALUE: str = Field(
            default="",
            description="Credential value sent in the configured auth header (e.g. 'Bearer sk-...').",
            json_schema_extra={"input": {"type": "password"}},
        )
        GATEWAY_CUSTOM_HEADERS: str = Field(
            default="",
            description="JSON object of extra HTTP headers to send with every gateway request. "
            'Example: {"x-tenant-id": "myhost", "x-trace-id": "abc"}. '
            "Leave empty if not needed.",
        )
        DEBUG_LOG: bool = Field(
            default=False,
            description="Transport diagnostics: full outbound request (url/headers/payload) "
            "and response stream event counters. Off by default — verbose, only needed "
            "when debugging transport behavior.",
        )

    def __init__(self):
        # `self.valves` starts from the class defaults, but on EVERY request
        # Open WebUI overwrites it with the function's stored ADMIN valve
        # configuration (open_webui/functions.py — get_function_module_by_id).
        self.valves = self.Valves()
        self._models_cache: list[dict] = []
        # Shared connection pool: reused across requests and tool-call
        # iterations (no fresh DNS+TLS handshake per call). httpx reuses
        # keep-alive connections and detects stale ones. Timeouts are set per
        # request; the client default is the non-stream budget.
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(300.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )

    # ------------------------------------------------------------------
    # Model discovery (manifold)
    # ------------------------------------------------------------------

    async def pipes(self) -> list[dict]:
        if not self.valves.GATEWAY_BASE_URL:
            return [{"id": "config", "name": "⚠️ Configure gateway URL"}]

        headers = self._build_gateway_headers()
        url = f"{self.valves.GATEWAY_BASE_URL.rstrip('/')}/models"

        try:
            r = await self._client.get(url, headers=headers, timeout=10)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            log.warning("Gateway unreachable during model discovery: %s", e)
            return self._models_cache or [
                {"id": "error", "name": "⚠️ Gateway unreachable"}
            ]

        self._models_cache = [
            {"id": m["id"], "name": f"🔧 {m.get('name', m['id'])}"}
            for m in data.get("data", [])
        ]
        log.info("Model discovery: %d models cached", len(self._models_cache))
        return self._models_cache

    # ------------------------------------------------------------------
    # Gateway helpers
    # ------------------------------------------------------------------

    def _build_gateway_headers(
        self,
        user: Optional[dict] = None,
        metadata: Optional[dict] = None,
    ) -> dict:
        headers = {}
        if self.valves.GATEWAY_AUTH_VALUE:
            headers[self.valves.GATEWAY_AUTH_HEADER] = self.valves.GATEWAY_AUTH_VALUE
        else:
            log.warning("GATEWAY_AUTH_VALUE is empty.")

        if self.valves.GATEWAY_CUSTOM_HEADERS:
            try:
                raw_headers = json.loads(self.valves.GATEWAY_CUSTOM_HEADERS)
                if isinstance(raw_headers, dict):
                    user = user or {}
                    meta = metadata or {}
                    template_vars = {
                        "{{USER_ID}}": str(user.get("id", "") or ""),
                        "{{USER_NAME}}": str(user.get("name", "") or ""),
                        "{{USER_EMAIL}}": str(user.get("email", "") or ""),
                        "{{USER_ROLE}}": str(user.get("role", "") or ""),
                        "{{CHAT_ID}}": str(meta.get("chat_id", "") or ""),
                        "{{MESSAGE_ID}}": str(meta.get("message_id", "") or ""),
                    }
                    for k, v in raw_headers.items():
                        if not k:
                            continue
                        val = str(v) if v is not None else ""
                        for token, resolved in template_vars.items():
                            val = val.replace(token, resolved)
                        headers[k] = val
                else:
                    log.warning("GATEWAY_CUSTOM_HEADERS is not a JSON object")
            except json.JSONDecodeError as e:
                log.warning("GATEWAY_CUSTOM_HEADERS is not valid JSON: %s", e)

        return headers

    # ------------------------------------------------------------------
    # Gateway proxy
    # ------------------------------------------------------------------

    async def _stream(
        self, payload: dict, headers: dict, url: str
    ) -> AsyncGenerator[str, None]:
        # Red safety net: no data for 5 minutes ends the stream instead of
        # hanging forever (a stuck gateway would otherwise hold the request
        # open indefinitely). Long legitimate streams (thousands of events)
        # take seconds, so read=300 does not clip them.
        stream_timeout = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)
        async with self._client.stream(
            "POST", url, json=payload, headers=headers, timeout=stream_timeout
        ) as r:
            r.raise_for_status()
            stats = {
                "events": 0,
                "reasoning": 0,
                "content": 0,
                "tool_calls": 0,
                "done": False,
            }
            async for line in r.aiter_lines():
                # Only forward well-formed OpenAI SSE data events. The rest is
                # discarded so it can never reach the OpenAI-compatible
                # consumer (Open WebUI's pipe handler turns any non-"data:"
                # line into chat CONTENT, and it emits its own closing
                # [DONE]/finish chunk). Concretely we keep:
                #   - "data: {...}" chunk events
                # and skip:
                #   - blank lines
                #   - SSE comments / keep-alives (": ..."), which a proxy or
                #     long-thinking gateway may inject; passing them through
                #     would corrupt the reasoning delta stream
                #   - "data: [DONE]" and any other noise
                if not isinstance(line, str):
                    continue
                stripped = line.strip()
                if not stripped.startswith("data:") or stripped == "data: [DONE]":
                    continue
                body = stripped.removeprefix("data:").strip()
                if not body.startswith("{"):
                    continue
                stats["events"] += 1
                try:
                    ev = json.loads(body)
                    delta = (ev.get("choices") or [{}])[0].get("delta") or {}
                    if isinstance(delta, dict):
                        if delta.get("reasoning_content"):
                            stats["reasoning"] += 1
                        if delta.get("content"):
                            stats["content"] += 1
                        if delta.get("tool_calls"):
                            stats["tool_calls"] += 1
                    fr = (ev.get("choices") or [{}])[0].get("finish_reason")
                    if fr:
                        stats["done"] = True
                except Exception:
                    pass
                yield line
            if getattr(self.valves, "DEBUG_LOG", False):
                log.info(
                    "agent-loop-guard: response events=%d reasoning_deltas=%d content_deltas=%d tool_call_deltas=%d finish=%s",
                    stats["events"],
                    stats["reasoning"],
                    stats["content"],
                    stats["tool_calls"],
                    "yes" if stats["done"] else "no",
                )

    async def _call(self, payload: dict, headers: dict, url: str) -> dict:
        r = await self._client.post(
            url, json=payload, headers=headers
        )  # client default 300s
        r.raise_for_status()
        return r.json()

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    async def pipe(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __metadata__: Optional[dict] = None,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
        __request__=None,
    ):
        messages = body.get("messages", [])
        if not messages:
            return ""

        # NOTE: we intentionally do NOT rewrite the "model" field in the
        # upstream response. Open WebUI's frontend persists the assistant
        # message under the Workspace ID the user actually selected
        # (message.model is set client-side at message creation and is never
        # overwritten from the SSE/dict "model"), so rewriting it here did
        # not help Analytics attribution — it only added noise to the stream.
        real_model = body["model"].split(".", 1)[-1]
        headers = {
            "Content-Type": "application/json",
            **self._build_gateway_headers(user=__user__, metadata=__metadata__),
        }
        url = f"{self.valves.GATEWAY_BASE_URL.rstrip('/')}/chat/completions"

        payload = {**body, "model": real_model, "messages": messages}

        if getattr(self.valves, "DEBUG_LOG", False):
            try:
                import json as _json

                log.info(
                    "agent-loop-guard: OUTBOUND url=%s headers=%s payload=%s",
                    url,
                    _json.dumps(headers, default=str),
                    _json.dumps(payload, default=str, ensure_ascii=False)[:4000],
                )
            except Exception as exc:
                log.warning(
                    "agent-loop-guard: could not log outbound request: %s", exc
                )

        try:
            if body.get("stream", False):
                return self._stream(payload, headers, url)
            else:
                return await self._call(payload, headers, url)
        except httpx.HTTPStatusError as e:
            body_preview = ""
            try:
                body_preview = (e.response.text or "")[:2000]
            except Exception:
                pass
            log.error(
                "Gateway returned HTTP %d: %s | body: %s",
                e.response.status_code,
                e,
                body_preview,
            )
            return f"Gateway error: HTTP {e.response.status_code}."
        except httpx.RequestError as e:
            log.error("Gateway unreachable: %s", e)
            return "Gateway unreachable."
        except Exception as e:
            log.error("Unexpected error: %s", e)
            return f"Error: {e}"
