"""
title: Smart Fetch URL
author: A. Martin
author_url: https://github.com/amartinr
git_url: https://github.com/amartinr/open-webui-extensions.git
description: Fetches URLs with TLS fingerprinting to avoid blocks, returns clean content with metadata. Repeated fetches of the same URL are served from an ephemeral on-disk cache, failures are cached briefly, and duplicate URLs in a batch are fetched once.
required_open_webui_version: 0.9.0
requirements: curl_cffi>=0.7.0, selectolax~=0.4.13, justext~=3.0.2, trafilatura~=2.2.0, htmldate~=1.10.0, courlan~=1.4.0
version: 0.12.1
licence: MIT
"""

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import os
import re
import time
import weakref
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import urljoin, urlparse, urlunsplit

from typing import NamedTuple

from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────
#  Browser profiles & formats
# ──────────────────────────────────────────────

VALID_FORMATS = frozenset({"skimmd", "markdown", "html", "txt", "json", "raw"})
VALID_BROWSERS = frozenset({"firefox", "chrome", "edge", "safari"})
DEFAULT_BROWSER = "firefox"
DEFAULT_MAX_CHARS = 16_384
DEFAULT_TIMEOUT_MS = 15_000
DEFAULT_BATCH_CONCURRENCY = 8
DEFAULT_BATCH_REQUESTS_PER_SEC = 10

# ── Fetch cache (ephemeral on-disk; design in CACHE.md) ────────
DEFAULT_CACHE_ENABLED = True
DEFAULT_CACHE_FRESHNESS_SEC = 300
DEFAULT_CACHE_RETENTION_SEC = 3600
DEFAULT_CACHE_MAX_ENTRIES = 100
DEFAULT_DEBUG_LOGGING = False
# Negative cache (4xx/5xx) — short TTL, see CACHE.md §D9.
DEFAULT_NEGATIVE_CACHE_SEC = 60

# ── Citation sources (Open WebUI native fetch parity) ──────────
# Core's get_citation_source_from_tool_result() truncates the native
# fetch_url citation document to 500 chars; mirror that so citation
# modals / source-context injection carry readable content instead of
# an empty string (the "sources have ids but no content" failure).
SOURCE_DOCUMENT_SNIPPET_CHARS = 500

# ── Hard output ceiling (context safety) ───────────────────────
# The public ``max_chars`` argument / valve can lower this ceiling but never
# raise it. Without a hard limit the model can follow the truncation marker's
# ``re-call with max_chars=<total>`` hint and pull a multi-hundred-kilobyte
# page into the context window. ``raw`` used to bypass ``max_chars`` entirely
# (and could return the full server response), so it is bounded too.
MAX_OUTPUT_CHARS = 65_535
# Metadata comes from the fetched page (``<title>``, ``<meta>``, trafilatura
# Document fields) and is not worth flooding the header with.
MAX_METADATA_FIELD_CHARS = 500
# The URL is emitted verbatim in the header and it is the resource's identity:
# a clipped URL is not "less text", it is a *wrong* URL — the agent can no
# longer re-fetch or cite it, and signed URLs (S3/GCS presigned, Azure SAS)
# put the signature in the query string. Realistic URLs — signed ones
# included — are a few kB, so the bound is set where it only catches garbage:
# the header's other fields are clipped to 500 each (~2,8 kB worst case), so
# this keeps the worst-case header under ~19 kB and leaves the body >= 46 kB
# of the 65.535-character ceiling. A request target past 16 kB is already
# rejected by essentially every server (HTTP 414).
#
# A bound is required for the ceiling to be enforceable at all: ``_fit`` can
# only cut the *body*, so a header that alone exceeded the cap would leave
# nothing to cut (a 70 kB redirect target returned 70.055 characters).
MAX_URL_CHARS = 16_384

# ── Valve descriptions (defined once for consistency) ─────────────────
_DESC_BROWSER = "Browser fingerprint profile"
_DESC_PROXY = "Proxy URL (http://user:pass@host:port or socks5://host:port)."
_DESC_MAX_CHARS = f"Maximum characters to return (default: {DEFAULT_MAX_CHARS}; hard-capped at {MAX_OUTPUT_CHARS})"
_DESC_TIMEOUT = f"Request timeout in milliseconds (default: {DEFAULT_TIMEOUT_MS})"
_DESC_BATCH_CONCURRENCY = f"Concurrency for batch fetches (default: {DEFAULT_BATCH_CONCURRENCY})"
_DESC_REQS_PER_SEC = f"Max requests per second in batch fetches (default: {DEFAULT_BATCH_REQUESTS_PER_SEC})"
_DESC_BLOCKED_DOMAINS = "Domains to block, comma or newline separated. Blocks the domain and all its subdomains."
_DESC_BLOCKED_DOMAINS_USER = "Additional domains to block, comma or newline separated (added to admin list)."
_DESC_VERBOSE = "Emit detailed status events during fetch"
_DESC_CACHE_ENABLED = "Master switch: serve repeated fetches of the same URL from the on-disk cache."
_DESC_CACHE_ENABLED_USER = "Use the fetch cache for my requests (system default unless the admin disabled it)."
_DESC_CACHE_FRESHNESS = f"How long cached content is trusted before refetching, in seconds (default: {DEFAULT_CACHE_FRESHNESS_SEC}). 0 or less = cache disabled."
_DESC_CACHE_RETENTION = f"Delete cache entries unused for this many seconds (default: {DEFAULT_CACHE_RETENTION_SEC})."
_DESC_CACHE_MAX_ENTRIES = f"Maximum cache entries on disk; least-recently-used entries are evicted beyond this (default: {DEFAULT_CACHE_MAX_ENTRIES})."
_DESC_DEBUG_LOGGING = "Log detailed fetch-cache decisions (hit / stale / miss) at info level."
_DESC_NEGATIVE_CACHE = (
    "Cache failed responses (4xx/5xx) for this many seconds so the agent's "
    f"immediate retries do not hammer the origin (default: {DEFAULT_NEGATIVE_CACHE_SEC}). 0 = disabled."
)
# The character valves deliberately carry no ``input`` spec: Open WebUI's
# Valves.svelte renders any non-``string`` field without one as a plain text
# box, which is what we want. A ``{"input": {"type": "range"}}`` control
# (the v0.11.7 shape) could not express the bounds we ship — with
# ``minimum: 1`` the only reachable slider values are 1 + k*step, so neither
# the default (16,384) nor the ceiling (65,535) sits on the grid: the browser
# marked the number input ``stepMismatch`` and refused to submit the valves
# form at all. The bounds stay in the model (``ge``/``le``, below) and in the
# validators; the text box just forwards the digits.
MAX_BATCH_CHARS = MAX_OUTPUT_CHARS
_DESC_BATCH_CHARS = f"Maximum total characters for the entire batch output (default: {MAX_BATCH_CHARS}; hard-capped at {MAX_OUTPUT_CHARS})"
MAX_BATCH_LENGTH = 10


def _requested_max_chars(value: Any) -> Optional[int]:
    """Normalize a caller-supplied cap: ``0``/negative = "as much as possible".

    A non-positive request keeps the meaning it had before the hard ceiling
    existed ("do not cut") by resolving to the ceiling itself,
    ``MAX_OUTPUT_CHARS`` — it is not a magic value that lifts the ceiling,
    and it is not "use the configured cap" either: asking for no limit and
    getting 16,384 is the surprise this resolves.

    The distinction the layers rely on:

    * ``0`` / negative -> the ceiling (you asked for everything);
    * ``None`` / blank / non-numeric -> "not specified" -> the next layer
      in the chain decides (a stray string from the model must not fail the
      fetch, and must not turn into a 1-character cap either).

    ``bool`` is rejected (``True`` would otherwise become a 1-char cap).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return MAX_OUTPUT_CHARS if number <= 0 else number


def _requested_offset(value: Any) -> int:
    """Normalize a caller-supplied pagination offset.

    Offsets are absolute character indices into the extracted content. A
    missing, blank, non-numeric or negative value means "start at the
    beginning" rather than an error: model-generated arguments are not
    always well formed, and a bad offset must not fail the fetch. ``bool``
    is rejected (``True`` would otherwise mean offset 1).
    """
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, number)


def _clamp_max_chars(value: Any, default: int = DEFAULT_MAX_CHARS) -> int:
    """Clamp a requested character cap into ``[1, MAX_OUTPUT_CHARS]``.

    ``None`` / non-numeric values fall back to *default*. ``0`` and negatives
    mean "do not cut" and resolve to the ceiling, the same way
    :func:`_requested_max_chars` resolves them at the entry point — one
    meaning for ``0`` everywhere. The upper bound is deliberately enforced
    here (not only at the public entry point) so internal callers — alternate
    fallbacks, documents, ``raw`` — cannot bypass the context ceiling.
    """
    try:
        cap = int(value)
    except (TypeError, ValueError):
        return default
    return MAX_OUTPUT_CHARS if cap <= 0 else min(cap, MAX_OUTPUT_CHARS)


def _clamp_valve_chars(value: Any, field_name: str, *, optional: bool = False) -> Any:
    """Clamp a persisted/API-supplied character valve before validation.

    Rejecting an out-of-range stored value would make an existing tool
    unloadable after this version is installed (the very configurations that
    caused the context flood are > ``MAX_OUTPUT_CHARS``). Clamp instead;
    non-numeric values are returned untouched so Pydantic still reports the
    type error.

    The valve UI is a free-text box, so values arrive as strings. A blank box
    means "unset": ``None`` for an optional user valve (inherit the admin
    value) and the field default for an admin valve. ``0`` and negative
    values are different: they mean "as much as the tool can return" and
    resolve to the ceiling (``MAX_OUTPUT_CHARS``), which is also how a
    pre-v0.11.7 ``max_chars = 0`` ("do not cut") is preserved.
    """
    default = MAX_BATCH_CHARS if field_name == "max_batch_chars" else DEFAULT_MAX_CHARS
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None if optional else default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return value
    if number <= 0:
        return MAX_BATCH_CHARS if field_name == "max_batch_chars" else MAX_OUTPUT_CHARS
    return min(number, MAX_OUTPUT_CHARS)


CPU_COUNT = os.cpu_count() or 2
THREAD_POOL_WORKERS = max(4, CPU_COUNT * 2)
THREAD_TIMEOUT_SEC = 5
# Upper bound for the curl session cache. 2 sessions per browser x 4
# browsers is the realistic max; the cap keeps the cache bounded even if
# the admin rotates proxies at runtime.
MAX_CACHED_SESSIONS = 8
MIN_EXTRACTED_WORDS_BEFORE_ALTERNATE_FALLBACK = 30
GLOBAL_OPERATION_TIMEOUT_SEC = 30
# On-disk fetch cache bounds (see CACHE.md)
CACHE_MAX_RAW_HTML_BYTES = 2_000_000
CACHE_TOUCH_INTERVAL_SEC = 60
SWEEP_INTERVAL_SEC = 300
SWEEP_ORPHAN_AGE_SEC = 60
DEFAULT_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
DEFAULT_ACCEPT_LANGUAGE = "en-US,en;q=0.9"
DEFAULT_RAW_ACCEPT = "text/html,application/xhtml+xml,application/json,application/xml;q=0.9,text/markdown;q=0.8,text/plain;q=0.8,*/*;q=0.7"
DEFAULT_JSON_ACCEPT = "application/json,text/json,application/ld+json;q=0.9,text/plain;q=0.8,*/*;q=0.7"


class FetchResult(NamedTuple):
    """Structured result from a fetch operation.

    Fields can be accessed by name (``result.raw_html``) or unpacked
    positionally (``raw_html, final_url, … = result``) since NamedTuple
    inherits from ``tuple``.
    """
    raw_html: str
    final_url: str
    status_code: int
    content_type: str
    resp_headers: dict
    raw_bytes: Optional[bytes]


class _CacheConfig(NamedTuple):
    """Per-request fetch-cache settings (resolved in ``smart_fetch_url``).

    ``None`` — not a ``_CacheConfig`` — means the cache is off for this
    request: either the direct-call path (no config passed down) or the
    resolution layer disabled it (admin master switch off, user toggle off,
    or ``cache_freshness_seconds <= 0``; CACHE.md §6).
    """
    freshness_seconds: float
    root: Path
    # Gates the per-decision info logs (admin valve debug_logging): off by
    # default — the cache itself only logs at warning and above (CACHE.md §7).
    debug: bool = False
    # How long a *negative* entry (4xx/5xx, ``negative: true``) is trusted.
    # Deliberately much shorter than ``freshness_seconds``: it exists to
    # absorb the agent's immediate retry loop, not to remember a failure
    # (CACHE.md §D9). ``<= 0`` disables negative caching entirely.
    negative_freshness_seconds: float = 0.0


class _RateLimiter:
    """Sliding-window rate limiter for batch fetches."""
    def __init__(self, rate: float):
        self.rate = rate
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self):
        async with self._lock:
            now = time.monotonic()
            wait = max(0.0, (1.0 / self.rate) - (now - self._last))
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()


def _close_sync(wr):
    """Shut down a Tools instance's lazily-created thread pool.

    Registered with ``weakref.finalize`` so it runs when the instance is
    collected (or at interpreter exit if it is still alive). It receives a
    weakref to the instance -- never captures ``self`` or the pool, which
    would keep them alive. The pool is created lazily on first use, so it is
    resolved here (at fire time), not at registration time.
    """
    inst = wr()
    if inst is not None and inst._thread_pool is not None:
        inst._thread_pool.shutdown(wait=False, cancel_futures=True)
        inst._thread_pool = None


class Tools:

    class Valves(BaseModel):
        """Configuration settings for this tool (admin-set, server-side)."""

        default_browser: str = Field(
            DEFAULT_BROWSER,
            description=_DESC_BROWSER,
            json_schema_extra={
                "input": {
                    "type": "select",
                    "options": [
                        {"value": "firefox", "label": "Firefox"},
                        {"value": "chrome", "label": "Chrome"},
                        {"value": "edge", "label": "Edge"},
                        {"value": "safari", "label": "Safari"},
                    ],
                }
            },
        )
        proxy: Optional[str] = Field(
            None,
            description=_DESC_PROXY,
        )
        timeout_ms: int = Field(
            DEFAULT_TIMEOUT_MS,
            description=_DESC_TIMEOUT,
        )
        max_chars: int = Field(
            DEFAULT_MAX_CHARS,
            description=_DESC_MAX_CHARS,
            ge=1,
            le=MAX_OUTPUT_CHARS,
        )
        max_batch_chars: int = Field(
            MAX_BATCH_CHARS,
            description=_DESC_BATCH_CHARS,
            ge=1,
            le=MAX_BATCH_CHARS,
        )
        batch_concurrency: int = Field(
            DEFAULT_BATCH_CONCURRENCY,
            description=_DESC_BATCH_CONCURRENCY,
        )
        requests_per_second: int = Field(
            DEFAULT_BATCH_REQUESTS_PER_SEC,
            description=_DESC_REQS_PER_SEC,
        )
        blocked_domains: str = Field(
            "",
            description=_DESC_BLOCKED_DOMAINS,
        )
        verbose: bool = Field(
            True,
            description=_DESC_VERBOSE,
        )
        cache_enabled: bool = Field(
            DEFAULT_CACHE_ENABLED,
            description=_DESC_CACHE_ENABLED,
        )
        cache_freshness_seconds: int = Field(
            DEFAULT_CACHE_FRESHNESS_SEC,
            description=_DESC_CACHE_FRESHNESS,
            ge=0,
        )
        cache_retention_seconds: int = Field(
            DEFAULT_CACHE_RETENTION_SEC,
            description=_DESC_CACHE_RETENTION,
            ge=1,
        )
        cache_max_entries: int = Field(
            DEFAULT_CACHE_MAX_ENTRIES,
            description=_DESC_CACHE_MAX_ENTRIES,
            ge=1,
        )
        debug_logging: bool = Field(
            DEFAULT_DEBUG_LOGGING,
            description=_DESC_DEBUG_LOGGING,
        )
        negative_cache_seconds: int = Field(
            DEFAULT_NEGATIVE_CACHE_SEC,
            description=_DESC_NEGATIVE_CACHE,
            ge=0,
        )

        @field_validator("max_chars", mode="before")
        @classmethod
        def _clamp_max_chars_valve(cls, value):
            return _clamp_valve_chars(value, "max_chars")

        @field_validator("max_batch_chars", mode="before")
        @classmethod
        def _clamp_max_batch_chars_valve(cls, value):
            return _clamp_valve_chars(value, "max_batch_chars")

    class UserValves(BaseModel):
        """Per-user overrides for fetch settings. Configured from the chat session."""

        default_browser: str = Field(
            "inherit",
            description=_DESC_BROWSER,
            json_schema_extra={
                "input": {
                    "type": "select",
                    "options": [
                        {"value": "inherit", "label": "System default"},
                        {"value": "firefox", "label": "Firefox"},
                        {"value": "chrome", "label": "Chrome"},
                        {"value": "edge", "label": "Edge"},
                        {"value": "safari", "label": "Safari"},
                    ],
                }
            },
        )
        timeout_ms: Optional[int] = Field(
            None,
            description=_DESC_TIMEOUT,
        )
        max_chars: Optional[int] = Field(
            None,
            description=_DESC_MAX_CHARS,
            ge=1,
            le=MAX_OUTPUT_CHARS,
            # Only here to pre-fill the "Custom" box: without it the empty
            # text input would trip the UI's ``required`` and Save would be
            # blocked. ``None`` (the model default) still means "inherit the
            # admin valve"; a blank box is normalized to ``None`` below.
            json_schema_extra={"default": DEFAULT_MAX_CHARS},
        )
        batch_concurrency: Optional[int] = Field(
            None,
            description=_DESC_BATCH_CONCURRENCY,
        )
        blocked_domains: Optional[str] = Field(
            None,
            description=_DESC_BLOCKED_DOMAINS_USER,
        )
        verbose: bool = Field(
            True,
            description=_DESC_VERBOSE,
        )
        cache_enabled: bool = Field(
            DEFAULT_CACHE_ENABLED,
            description=_DESC_CACHE_ENABLED_USER,
        )

        @field_validator("max_chars", mode="before")
        @classmethod
        def _clamp_max_chars_valve(cls, value):
            return _clamp_valve_chars(value, "max_chars", optional=True)

    def __init__(self):
        self.valves = self.Valves()
        self._cffi_available = None  # lazy check
        self._thread_pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._fallback_note: Optional[str] = None
        self._pool_pending_ops = 0
        self._thread_semaphore: Optional[asyncio.Semaphore] = None  # B: lazy-init in _run_in_thread
        self._curl_sessions: dict[str, Any] = {}  # C: shared AsyncSession pool keyed by browser
        # GC-friendly cleanup: the finalizer runs when the instance is
        # collected or at interpreter exit. It holds only a weakref to self,
        # so it never pins the instance the way ``atexit.register(self._close)``
        # did (which kept every instantiated Tools alive for the process
        # lifetime and defeated ``__del__``).
        self._finalizer = weakref.finalize(self, _close_sync, weakref.ref(self))

    def _close(self):
        """Shut down the thread pool explicitly. Idempotent.

        Call this when the Tools instance is no longer needed
        (e.g. from the harness lifecycle hooks) to ensure no
        threads outlive their owner.

        curl_cffi sessions are NOT closed here: closing them requires
        ``await`` (``AsyncSession.close()``), which ``__del__`` cannot do.
        Use :meth:`_aclose` for full cleanup including sessions.
        """
        if self._thread_pool is not None:
            self._thread_pool.shutdown(wait=False, cancel_futures=True)
            self._thread_pool = None
        # httpx client is closed asynchronously in _fetch_with_httpx.

    def _get_thread_pool(self) -> concurrent.futures.ThreadPoolExecutor:
        if self._thread_pool is None:
            self._thread_pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=THREAD_POOL_WORKERS, thread_name_prefix="smart_fetch"
            )
        return self._thread_pool

    def _pool_stats(self) -> str:
        """Return a human-readable summary of the thread pool state."""
        pool = self._thread_pool
        if pool is None:
            return "pool not yet created"
        try:
            # Best-effort introspection — ThreadPoolExecutor internals vary
            # across Python versions.
            busy = 0
            maxw = pool._max_workers
            if hasattr(pool, '_threads'):
                threads = len(pool._threads)
                # _idle_semaphore doesn't expose its value directly on all
                # Python versions, so we approximate.
                idle = 0
                if hasattr(pool, '_idle_semaphore'):
                    # semaphore value = available permits = idle workers
                    idle = pool._idle_semaphore._value
                busy = threads - idle
            elif hasattr(pool, '_work_queue'):
                qsize = pool._work_queue.qsize()
                return f"workers={maxw}, queued={qsize}, pending_ops={self._pool_pending_ops}"
            return f"workers={maxw}, busy={max(0, busy)}, pending_ops={self._pool_pending_ops}"
        except Exception:
            return f"pending_ops={self._pool_pending_ops}"

    async def _run_in_thread(self, func, timeout: float = THREAD_TIMEOUT_SEC):
        # B: limit concurrent thread-pool tasks across all coroutines
        if self._thread_semaphore is None:
            self._thread_semaphore = asyncio.Semaphore(4)
        async with self._thread_semaphore:
            loop = asyncio.get_running_loop()
            pool = self._get_thread_pool()
            self._pool_pending_ops += 1
            fut = loop.run_in_executor(pool, func)
            try:
                return await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.CancelledError:
                # NOTE: fut.cancel() is a no-op once the thread is running —
                # concurrent.futures cannot kill threads mid-execution.
                # The thread continues in the pool until it completes,
                # then the worker slot is freed naturally.
                logger.info(
                    "Threaded operation cancelled — thread continues in pool until "
                    "current work completes (concurrent.futures cannot kill running threads; "
                    "pool: %s)",
                    self._pool_stats(),
                )
                raise
            except asyncio.TimeoutError:
                # NOTE: same limitation as CancelledError — the thread keeps
                # running to completion, tying up the worker slot until it
                # finishes. Pool is bounded so this is a fixed overhead.
                logger.warning(
                    "Threaded operation timed out after %.1fs — thread continues "
                    "in pool until current work completes (pool: %s)",
                    timeout,
                    self._pool_stats(),
                )
                raise
            finally:
                self._pool_pending_ops -= 1

    def __del__(self):
        # Best-effort cleanup — ``_close()`` is the reliable path. The
        # weakref.finalize registered in __init__ covers the GC and
        # interpreter-exit paths as well. Idempotent via the None check.
        if self._thread_pool is not None:
            self._thread_pool.shutdown(wait=False, cancel_futures=True)
            self._thread_pool = None

    async def _close_session(self, session) -> None:
        """Best-effort close of a single curl session. Never raises.

        curl_cffi 0.15.0 ``AsyncSession`` exposes ``close()`` (async); fall
        back to ``aclose()`` in case a future version renames it.
        """
        try:
            close = getattr(session, "aclose", None) or getattr(session, "close", None)
            if close is not None:
                res = close()
                if hasattr(res, "__await__"):
                    await res
        except Exception as exc:
            # Never let teardown mask the real error.
            logger.warning("failed to close curl session: %s", exc)

    async def _aclose(self) -> None:
        """Close all cached curl sessions and the thread pool. Idempotent.

        This is the complete async teardown for a Tools instance. The Open
        WebUI harness has no async tool-teardown hook, so call it from your
        own lifecycle code (``_close()`` covers the pool only). Sessions are
        closed explicitly because curl_cffi ``AsyncSession`` has no
        destructor (verified against 0.15.0 source) -- an open session keeps
        its keep-alive connection pool, cookies and multi-handle alive.
        """
        sessions = list(self._curl_sessions.values())
        self._curl_sessions.clear()
        for session in sessions:
            await self._close_session(session)
        self._close()

    # ──────────────────────────────────────────────
    #  Core tool method
    # ──────────────────────────────────────────────

    async def smart_fetch_url(
        self,
        urls: list[str],
        format: Literal["skimmd", "markdown", "html", "txt", "json", "raw"] = "skimmd",
        max_chars: Optional[int] = None,
        include_replies: bool = False,
        offset: Optional[int] = 0,
        __event_emitter__: Optional[Any] = None,
        __user__: Optional[Any] = None,
        __id__: Optional[Any] = None,
    ) -> str:
        """
        Fetch one or more URLs with browser-grade TLS fingerprinting and clean content extraction.

        Handles single URLs and batches with the same interface: pass a list
        with one element for a single fetch, or multiple URLs for concurrent
        batch fetching.

        :param urls: URL(s) to fetch (http/https only). One URL = full pipeline. Multiple = batch with bounded concurrency.
        :param format: "skimmd" (default) Skimmed MD for feeds, listings, Reddit and forums. "markdown" for articles and blogs (trafilatura). "html" for cleaned HTML when structure matters. "txt" for plain text with minimal tokens. "json" for structured output. "raw" for the full server response.
        :param max_chars: Max response chars, 1-65535 (defaults to the tool's configured cap, usually 16384). 0 or negative means "as much as possible" and returns at most 65535 characters; leaving it out uses the configured cap.
        :param include_replies: Include replies/comments from feed/forum sites
        :param offset: Absolute character offset into the extracted content (default 0). Only supported for a single URL and for formats skimmd, markdown, txt and json; not for html or raw. A non-zero offset makes the result report `Offset` and, at the end of the document, `EOF`.
        :param __event_emitter__: Internal. For UI progress updates.
        :param __user__: Internal. For per-user valve overrides.
        :param __id__: Internal. The Open WebUI tool id (injected when
            declared), used to resolve the per-tool cache directory
        :returns: Extracted content with metadata header (single URL) or labeled results separated by --- lines (batch)
        """

        uv = self._get_user_valves(__user__)

        # ── Fetch cache resolution (CACHE.md §6): user > admin > default,   ──
        #    admin master switch wins; freshness <= 0 means "don't trust the  ──
        #    cache" ⇒ disabled (no reads, no writes).                       ──
        cache_cfg = None
        if (
            self.valves.cache_enabled
            and (uv is None or uv.cache_enabled)
            and self.valves.cache_freshness_seconds > 0
        ):
            cache_cfg = _CacheConfig(
                freshness_seconds=float(self.valves.cache_freshness_seconds),
                root=_cache_root(__id__),
                debug=bool(self.valves.debug_logging),
                negative_freshness_seconds=float(self.valves.negative_cache_seconds),
            )
        # The periodic sweep runs regardless of the enabled state so leftovers
        # from a previously-enabled configuration are reaped (CACHE.md §D8).
        _cache_sweep_start(
            _cache_root(__id__),
            retention_seconds=self.valves.cache_retention_seconds,
            max_entries=self.valves.cache_max_entries,
        )

        # ── Character cap: argument > UserValve > admin Valve ─────────
        # Each layer is only consulted when the one above it did **not** ask
        # for a size (``None``/blank/junk). ``0`` and negative are an
        # explicit request for everything, so they resolve to the ceiling
        # (``_requested_max_chars``) and stop the chain — there is no cap
        # above ``MAX_OUTPUT_CHARS`` to reach.
        max_chars = _clamp_max_chars(
            _requested_max_chars(max_chars)
            or _requested_max_chars(uv.max_chars if uv else None)
            or self.valves.max_chars
        )
        offset = _requested_offset(offset)
        timeout_ms = (uv.timeout_ms if uv else None) or self.valves.timeout_ms
        uv_browser = uv.default_browser if uv else "inherit"
        browser = self.valves.default_browser if uv_browser == "inherit" else uv_browser

        # Validate browser (safety net — json_schema_extra should prevent invalid values)
        if browser not in VALID_BROWSERS:
            return f"Error: Invalid browser '{browser}'. Must be one of: {', '.join(sorted(VALID_BROWSERS))}."

        concurrency = (uv.batch_concurrency if uv else None) or self.valves.batch_concurrency
        verbose = uv.verbose if uv else self.valves.verbose
        max_batch_chars = _clamp_max_chars(
            self.valves.max_batch_chars, default=MAX_BATCH_CHARS
        )

        # Validate
        if format not in VALID_FORMATS:
            return f"Error: Invalid format '{format}'. Must be one of: {', '.join(sorted(VALID_FORMATS))}."
        if offset and format in ("html", "raw"):
            return (
                f"Error: offset pagination is not supported for format '{format}'. "
                "Use skimmd, markdown, txt or json."
            )
        if not urls or not isinstance(urls, list):
            return "Error: A list of URLs is required."

        # Validate and clean each URL
        cleaned: list[str] = []
        for u in urls:
            if not u or not isinstance(u, str) or not u.strip():
                return "Error: Each URL must be a non-empty string."
            u = u.strip()
            if not u.startswith(("http://", "https://")):
                return f"Error: Invalid URL protocol. Only http/https are supported: {u}"
            cleaned.append(u)

        # Truncate to max batch length (gracefully, no error)
        _truncation_note = ""
        if len(cleaned) > MAX_BATCH_LENGTH:
            original_count = len(cleaned)
            cleaned = cleaned[:MAX_BATCH_LENGTH]
            _truncation_note = f"> Warning: Batch truncated from {original_count} to {MAX_BATCH_LENGTH} URLs (max batch length).\n\n"
            await self._emit_status(__event_emitter__, f"⚠️ Batch truncated from {original_count} to {MAX_BATCH_LENGTH} URLs", done=False)
        urls = cleaned

        if offset and len(urls) > 1:
            return "Error: offset pagination is only supported for a single URL."

        # ── Resolve blocked domains (additive: admin + user) ──────────
        blocked_raw = self.valves.blocked_domains
        if uv and uv.blocked_domains:
            if blocked_raw:
                blocked_raw += "\n" + uv.blocked_domains
            else:
                blocked_raw = uv.blocked_domains
        blocked_patterns = [
            p.strip() for p in re.split(r"[\n,]+", blocked_raw) if p.strip()
        ] if blocked_raw else []

        # ── Single URL: check upfront ────────────────────────────────
        if len(urls) == 1 and blocked_patterns:
            from urllib.parse import urlparse
            hostname = urlparse(urls[0]).hostname or ""
            if self._is_domain_blocked(hostname, blocked_patterns):
                await self._emit_status(__event_emitter__, f"🚫 {urls[0]} (blocked by policy)", done=True)
                return self._format_output(
                    url=urls[0], final_url=urls[0], title="", author="",
                    site="", language="", published="", content="",
                    format=format, status_code=0,
                    error={"error_type": "forbidden", "message": f"Domain blocked by policy: {hostname}"},
                )

        # ── Batch path ──────────────────────────────────────────────
        if len(urls) > 1:
            concurrency = max(1, min(concurrency, MAX_BATCH_LENGTH))
            requests_per_second = max(1, self.valves.requests_per_second)

            semaphore = asyncio.Semaphore(concurrency)
            rate_limiter = _RateLimiter(requests_per_second)

            # Dedupe identical URLs inside one batch: each distinct URL is
            # fetched once and every later occurrence becomes a stub that
            # points at the first one. Without this, ``[a, a, a]`` is three
            # upstream requests — the cache write is fire-and-forget, so the
            # second copy always misses (CACHE.md §D9).
            first_occurrence: dict[str, int] = {}
            for _i, _u in enumerate(urls):
                first_occurrence.setdefault(_normalize_url(_u), _i)

            async def fetch_one(index: int, single_url: str) -> tuple[str, bool]:
                """Fetch one batch slot → ``(formatted block, citeable)``.

                ``citeable`` is False for stubs (duplicate URLs, blocked
                domains, errors) so the caller does not emit a citation
                chip for content that was never fetched.
                """
                first = first_occurrence[_normalize_url(single_url)]
                if first != index:
                    await self._emit_status(
                        __event_emitter__,
                        f"[{index + 1}/{len(urls)}] ⏭️ {single_url} (duplicate of #{first + 1})",
                        done=False,
                    )
                    stub_status = (
                        f"Duplicate of [{first + 1}/{len(urls)}] "
                        "(same URL in this batch): not fetched again"
                    )
                    if format == "json":
                        stub = json.dumps(
                            {"Status": stub_status, "URL": single_url},
                            indent=2,
                            ensure_ascii=False,
                        )
                    else:
                        stub = self._build_metadata_block({
                            "Status": stub_status,
                            "URL": single_url,
                        }).rstrip()
                    return (
                        f"## [{index + 1}/{len(urls)}] {single_url}\n\n{stub}\n\n---\n",
                        False,
                    )

                # Check blocked domains before acquiring semaphore
                if blocked_patterns:
                    from urllib.parse import urlparse
                    hostname = urlparse(single_url).hostname or ""
                    if self._is_domain_blocked(hostname, blocked_patterns):
                        await self._emit_status(__event_emitter__, f"[{index + 1}/{len(urls)}] 🚫 {single_url} (blocked)", done=False)
                        err_result = self._format_output(                            url=single_url, final_url=single_url, title="", author="",
                            site="", language="", published="", content="",
                            format=format, status_code=0,
                            error={"error_type": "forbidden", "message": f"Domain blocked by policy: {hostname}"},
                        )
                        return f"## [{index + 1}/{len(urls)}] {single_url}\n\n{err_result}\n\n---\n", False
                async with semaphore:
                    await rate_limiter.acquire()
                    try:
                        _start = time.monotonic()
                        await self._emit_status(__event_emitter__, f"[{index + 1}/{len(urls)}] 🌐 {single_url}", done=False)
                        result = await asyncio.wait_for(
                            self._execute_fetch(
                                url=single_url,
                                browser=browser,
                                timeout_ms=timeout_ms,
                                format=format,
                                max_chars=max_chars,
                                offset=offset,
                                pagination=False,
                                include_replies=include_replies,
                                verbose=verbose,
                                __event_emitter__=None,  # suppress per-item events
                                _start_time=_start,
                                cache_cfg=cache_cfg,
                            ),
                            timeout=GLOBAL_OPERATION_TIMEOUT_SEC,
                        )
                        await self._emit_status(__event_emitter__, f"[{index + 1}/{len(urls)}] ✅ {single_url}", done=False)
                        return f"## [{index + 1}/{len(urls)}] {single_url}\n\n{result}\n\n---\n", True
                    except asyncio.CancelledError:
                        await self._emit_status(__event_emitter__, f"[{index + 1}/{len(urls)}] ❌ {single_url}", done=True)
                        err_result = self._format_output(
                            url=single_url, final_url=single_url, title="", author="",
                            site="", language="", published="", content="",
                            format=format, status_code=0,
                            error={"error_type": "cancelled", "message": "Operation cancelled by user"},
                        )
                        return f"## [{index + 1}/{len(urls)}] {single_url}\n\n{err_result}\n\n---\n", False
                    except asyncio.TimeoutError:
                        await self._emit_status(__event_emitter__, f"[{index + 1}/{len(urls)}] ❌ {single_url}", done=False)
                        err_result = self._format_output(
                            url=single_url, final_url=single_url, title="", author="",
                            site="", language="", published="", content="",
                            format=format, status_code=0,
                            error={"error_type": "timeout", "message": "The operation timed out"},
                        )
                        return f"## [{index + 1}/{len(urls)}] {single_url}\n\n{err_result}\n\n---\n", False
                    except Exception as e:
                        await self._emit_status(__event_emitter__, f"[{index + 1}/{len(urls)}] ❌ {single_url}", done=False)
                        error_data = self._format_error(e, single_url)
                        err_result = self._format_output(
                            url=single_url, final_url=single_url, title="", author="",
                            site="", language="", published="", content="",
                            format=format, status_code=0,
                            error=error_data,
                        )
                        return f"## [{index + 1}/{len(urls)}] {single_url}\n\n{err_result}\n\n---\n", False

            await self._emit_status(__event_emitter__, f"[0/{len(urls)}] Fetching {len(urls)} URLs…", done=False)

            tasks = [fetch_one(i, u) for i, u in enumerate(urls)]
            try:
                results = await asyncio.gather(*tasks)
            except asyncio.CancelledError:
                logger.info(
                    "Batch fetch cancelled by user (Stop button) — %d task(s) cancelled. "
                    "Any threads already executing in the pool continue to completion "
                    "(pool: %s)",
                    len(tasks),
                    self._pool_stats(),
                )
                # asyncio.gather already cancels all pending (non-running) tasks
                # when CancelledError is raised. Threads that were already
                # executing inside _run_in_thread continue in the pool — this
                # is an unavoidable limitation of concurrent.futures.
                await self._emit_status(__event_emitter__, f"❌ Batch cancelled", done=True)
                return _truncation_note + "> Batch cancelled by user.\n"

            # Truncate batch output by dropping entire results beyond limit
            joined_parts: list[str] = []
            citation_items: list[tuple[str, str]] = []  # (url, content) kept & citeable
            dropped_urls: list[str] = []
            total = 0
            dropped = 0
            for i, (r, citeable) in enumerate(results):
                # Each result starts with "## [N/M] url\n\n" — extract header
                header_end = r.find("\n\n")
                if header_end == -1:
                    header = ""
                    body = r
                else:
                    header = r[:header_end]
                    body = r[header_end:]

                if total + len(body) > max_batch_chars:
                    dropped += 1
                    dropped_urls.append(urls[i])
                    # Don't append anything — result is fully omitted
                else:
                    total += len(body)
                    joined_parts.append(r)
                    if citeable:
                        content = self._batch_result_content(body)
                        if content:
                            citation_items.append((urls[i], content))

            if dropped:
                # Name the omitted URLs: "3 results omitted" without saying
                # which forces the agent to re-ask for everything to find out
                # (ISSUES.md #3, batch side).
                trunc_msg = (
                    f"> Warning: {dropped} result(s) omitted: total batch output "
                    f"exceeded {max_batch_chars:,} characters. Omitted: "
                    f"{', '.join(dropped_urls)}. Re-call for those URLs alone "
                    f"(or with a lower max_chars) to see them.\n\n"
                )
                _truncation_note = _truncation_note + trunc_msg if _truncation_note else trunc_msg
            joined = "".join(joined_parts)

            # Emit one citation per KEPT result carrying its real content
            # (native fetch_url parity). Results omitted by truncation, and
            # error/empty results, get no citation — a chip without
            # content is the "sources have ids but no content" failure mode.
            if citation_items:
                await self._emit_sources(
                    __event_emitter__,
                    [u for u, _ in citation_items],
                    [c for _, c in citation_items],
                )
            await self._emit_status(__event_emitter__, f"✅ Fetched {len(urls)} URLs", done=True)
            return _truncation_note + joined

        # ── Single URL path ─────────────────────────────────────────
        url = urls[0]

        try:
            _start_time = time.monotonic()
            await self._emit_status(__event_emitter__, f"🌐 {url}", done=False)

            result = await asyncio.wait_for(
                self._execute_fetch(
                    url=url,
                    browser=browser,
                    timeout_ms=timeout_ms,
                    format=format,
                    max_chars=max_chars,
                    offset=offset,
                    include_replies=include_replies,
                    verbose=verbose,
                    __event_emitter__=__event_emitter__,
                    _start_time=_start_time,
                    cache_cfg=cache_cfg,
                ),
                timeout=GLOBAL_OPERATION_TIMEOUT_SEC,
            )
            return result

        except asyncio.TimeoutError:
            await self._emit_status(__event_emitter__, f"❌ {url}", done=True)
            return self._format_output(
                url=url, final_url=url, title="", author="", site="",
                language="", published="", content="", format=format,
                status_code=0,
                error={"error_type": "timeout", "message": "The operation timed out"},
            )

        except asyncio.CancelledError:
            await self._emit_status(__event_emitter__, f"❌ {url}", done=True)
            return self._format_output(
                url=url, final_url=url, title="", author="", site="",
                language="", published="", content="", format=format,
                status_code=0,
                error={"error_type": "cancelled", "message": "Operation cancelled by user"},
            )

        except Exception as e:
            error_data = self._format_error(e, url)
            await self._emit_status(__event_emitter__, f"❌ {url}", done=True)
            logger.exception(f"smart_fetch_url failed for {url}")
            return self._format_output(
                url=url, final_url=url, title="", author="", site="",
                language="", published="", content="", format=format,
                status_code=0,
                error=error_data,
            )

    # ──────────────────────────────────────────────
    #  Internal: full fetch+extract pipeline (runs under global timeout)
    # ──────────────────────────────────────────────

    async def _execute_fetch(
        self,
        url: str,
        browser: str,
        timeout_ms: int,
        format: str,
        max_chars: int,
        include_replies: bool,
        verbose: bool,
        __event_emitter__: Optional[Any],
        _start_time: float,
        cache_cfg: Optional[_CacheConfig] = None,
        offset: int = 0,
        pagination: bool = True,
    ) -> str:
        """Execute the full fetch, extract, and format pipeline.

        ``offset`` starts the returned window; ``pagination=False`` suppresses
        the cursor fields for batch results, where a single offset cannot
        address each result independently.

        Called from :meth:`smart_fetch_url` wrapped in
        ``asyncio.wait_for(timeout=GLOBAL_OPERATION_TIMEOUT_SEC)``.
        """
        _defense_timeout = timeout_ms / 1000
        result = await asyncio.wait_for(
            self._fetch_with_fingerprint(
                url=url,
                browser=browser,
                timeout_ms=timeout_ms,
                proxy=self.valves.proxy,
                format=format,
                cache_cfg=cache_cfg,
            ),
            timeout=_defense_timeout,
        )
        raw_html = result.raw_html
        final_url = result.final_url
        status_code = result.status_code
        content_type = result.content_type
        resp_headers = result.resp_headers
        raw_bytes = result.raw_bytes
        del result  # E: free the FetchResult tuple after unpacking
        del resp_headers  # E: not used further; free dict
        fallback_note = self._fallback_note
        self._fallback_note = None

        # Step 2: Route by Content-Type
        #
        # 2a — extractable documents (PDF, DOCX, …).  Download bytes
        #      and extract text with a format-specific parser.
        # 2b — true binary (images, video, fonts, …).  Show metadata
        #      only — binary data in the LLM context is harmful.
        # 2c — text / HTML / JSON / unknown.  Continue to the
        #      normal trafilatura / raw pipeline below.

        if self._is_extractable_document(content_type):
            extracted = await self._extract_document_content(
                url=final_url,
                content_type=content_type,
                raw_bytes=raw_bytes,
            )
            del raw_bytes  # free immediately — large docs (50MB+ PDF) must
            # not persist through formatting and event emission.

            content, total_chars = self._prepare_content(
                extracted.get("content", ""), max_chars, offset
            )
            word_count = extracted.get("word_count", 0)

            result = self._format_output(
                url=url,
                final_url=final_url,
                title=extracted.get("title", ""),
                author=extracted.get("author", ""),
                site=urlparse(final_url).hostname or "",
                language=extracted.get("language", ""),
                published=extracted.get("published", ""),
                content=content,
                format=format,
                status_code=status_code,
                note=fallback_note,
                total_chars=total_chars,
                offset=offset,
                pagination=pagination,
            )
            _elapsed = time.monotonic() - _start_time
            _desc = f"✅ {url}" if not verbose else f"✅ {url} ({_elapsed:.1f}s)"
            await self._emit_sources(__event_emitter__, [final_url], [content])
            await self._emit_status(__event_emitter__, _desc, done=True)
            return result

        if not self._is_text_content(content_type):
            # Keep the explainer text for the citation document too — a source
            # must not carry an empty document, but binary responses have no
            # extractable content to cite.
            non_text_note = (
                f"[Non-text content ({content_type}). "
                "Content not displayed to avoid context pollution.]"
            )
            result = self._format_output(
                url=url,
                final_url=final_url,
                title="",
                author="",
                site=urlparse(final_url).hostname or "",
                language="",
                published="",
                content=non_text_note,
                format=format,
                status_code=status_code,
                note=fallback_note,
            )
            _elapsed = time.monotonic() - _start_time
            await self._emit_sources(__event_emitter__, [final_url], [non_text_note])
            await self._emit_status(__event_emitter__, f"✅ {url}", done=True)
            return result

        # Text path: raw bytes no longer needed — drop the binding
        # so the GC can reclaim the body before extraction runs.
        del raw_bytes

        # Step 3: Handle raw format early — return the full server response
        if format == "raw":
            result = self._build_raw_response(
                url=url,
                final_url=final_url,
                raw_html=raw_html,
                status_code=status_code,
                content_type=content_type,
                max_chars=max_chars,
            )
            _elapsed = time.monotonic() - _start_time
            await self._emit_sources(__event_emitter__, [final_url], [raw_html])
            del raw_html  # E: free raw HTML after building response
            await self._emit_status(__event_emitter__, f"✅ {url}", done=True)
            return result

        # Step 3b: skimmd format — skimmed Markdown preserving links and media
        if format == "skimmd":
            content = _skimmd_parse(
                raw_html,
                base_url=final_url,
                strip_external=True,
            )
            word_count = len(content.split()) if content else 0
            content, total_chars = self._prepare_content(content, max_chars, offset)

            result = self._format_output(
                url=url,
                final_url=final_url,
                title=self._extract_title(raw_html),
                author=self._extract_meta(raw_html, "author"),
                site=urlparse(final_url).hostname or "",
                language=self._extract_language(raw_html),
                published=(
                    self._extract_meta(raw_html, "article:published_time")
                    or self._extract_meta(raw_html, "date")
                    or ""
                ),
                content=content,
                format=format,
                status_code=status_code,
                note=fallback_note,
                total_chars=total_chars,
                offset=offset,
                pagination=pagination,
            )
            del raw_html  # E: free raw HTML after skimmd parse + metadata extraction
            _elapsed = time.monotonic() - _start_time
            _desc = f"✅ {url}" if not verbose else f"✅ {url} ({_elapsed:.1f}s)"
            await self._emit_sources(__event_emitter__, [final_url], [content])
            await self._emit_status(__event_emitter__, _desc, done=True)
            return result

        # Step 4: Extract content
        extracted = await self._extract_content(
            raw_html=raw_html,
            url=final_url,
            format=format,
            include_replies=include_replies,
        )

        # Step 5: Alternate content fallback for thin/no content. The
        # fallback reports "nothing better found" with an empty dict — only
        # take its result when it actually improved on the extraction
        # (ISSUES.md #1).
        alternate_urls = []
        if (
            format != "json"
            and extracted.get("word_count", 0)
            < MIN_EXTRACTED_WORDS_BEFORE_ALTERNATE_FALLBACK
        ):
            alt_extracted, alternates_used = await self._try_alternate_fallback(
                raw_html=raw_html,
                url=final_url,
                browser=browser,
                timeout_ms=timeout_ms,
                proxy=self.valves.proxy,
                format=format,
                cache_cfg=cache_cfg,
            )
            if alt_extracted.get("word_count", 0) > extracted.get("word_count", 0):
                extracted = alt_extracted
                alternate_urls = alternates_used or []

        # E: raw_html no longer needed after extraction + fallback
        del raw_html

        # Step 6: Strip data URIs, then truncate. ``total_chars`` is the
        # length before the cut — the truncation marker (ISSUES.md #3).
        content, total_chars = self._prepare_content(
            extracted.get("content", ""), max_chars, offset
        )

        # Step 7: Build result
        result = self._format_output(
            url=url,
            final_url=final_url,
            title=extracted.get("title", ""),
            author=extracted.get("author", ""),
            site=extracted.get("site", ""),
            language=extracted.get("language", ""),
            published=extracted.get("published", ""),
            content=content,
            format=format,
            status_code=status_code,
            note=fallback_note,
            total_chars=total_chars,
            offset=offset,
            pagination=pagination,
        )

        # Step 8: Emit source events for Open WebUI's Citations component (bottom of message)
        visited_urls = self._collect_visited_urls(url, final_url, alternate_urls)
        _elapsed = time.monotonic() - _start_time
        _desc = f"✅ {url}" if not verbose else f"✅ {url} ({_elapsed:.1f}s)"
        await self._emit_sources(
            __event_emitter__, visited_urls, [content] * len(visited_urls)
        )
        await self._emit_status(__event_emitter__, _desc, done=True)

        return result

    # ──────────────────────────────────────────────
    #  Internal: TLS-fingerprinted fetch
    # ──────────────────────────────────────────────

    async def _fetch_with_fingerprint(
        self,
        url: str,
        browser: str,
        timeout_ms: int,
        proxy: Optional[str] = None,
        format: str = "markdown",
        cache_cfg: Optional[_CacheConfig] = None,
    ) -> FetchResult:
        """
        Perform the actual HTTP request with TLS fingerprinting.

        Returns a :class:`FetchResult` with ``raw_html``, ``final_url``,
        ``status_code``, ``content_type``, ``resp_headers`` and
        ``raw_bytes`` fields.

        ``raw_bytes`` is the undecoded response body — present only for
        non-text bodies (document/binary extraction, PDF, DOCX, …) and
        ``None`` for text responses.
        """
        resolved_browser = browser

        # Build headers
        request_headers = {}

        # Set default Accept based on format
        accept_key = "Accept"
        if accept_key not in request_headers:
            if format == "json":
                request_headers[accept_key] = DEFAULT_JSON_ACCEPT
            elif format == "raw":
                request_headers[accept_key] = DEFAULT_RAW_ACCEPT
            else:
                request_headers[accept_key] = DEFAULT_ACCEPT

        if "Accept-Language" not in request_headers:
            request_headers["Accept-Language"] = DEFAULT_ACCEPT_LANGUAGE

        # curl_cffi sets its own User-Agent matching the impersonate profile.
        # Only override if the caller explicitly provided one.

        # ── Fetch cache: a fresh hit is served without touching the network ──
        if cache_cfg is not None:
            key = _cache_key(url, resolved_browser, format)
            entry, existed = await _cache_lookup(
                key,
                cache_cfg.root,
                cache_cfg.freshness_seconds,
                cache_cfg.negative_freshness_seconds,
            )
            if entry is not None:
                await _cache_touch(key, cache_cfg.root)
                _cache_log(
                    cache_cfg,
                    "%s %s",
                    "hit-negative" if entry.get("negative") else "hit",
                    _cache_safe_url(url),
                )
                return FetchResult(
                    raw_html=entry.get("raw_html", ""),
                    final_url=entry.get("final_url", url),
                    status_code=int(entry.get("status_code", 0) or 0),
                    content_type=entry.get("content_type", "") or "",
                    resp_headers=dict(entry.get("resp_headers") or {}),
                    raw_bytes=None,
                )
            _cache_log(
                cache_cfg,
                "stale-refetch %s" if existed else "miss %s",
                _cache_safe_url(url),
            )

        # Try curl_cffi first (async), fall back to httpx
        try:
            result = await self._fetch_with_curl_cffi(
                url=url,
                browser=resolved_browser,
                headers=request_headers,
                timeout_ms=timeout_ms,
                proxy=proxy,
            )
        except ImportError:
            logger.warning(
                "curl_cffi not installed — falling back to httpx (no TLS fingerprinting)"
            )
            self._fallback_note = "⚠️ Fetched via httpx fallback (curl_cffi not installed, no TLS fingerprinting)"
            result = await self._fetch_with_httpx(
                url=url,
                headers=request_headers,
                timeout_ms=timeout_ms,
                proxy=proxy,
            )

        # ── Fetch cache: persist the fresh result in the background when the
        #    write rule passes (2xx with a text body, or 4xx/5xx as a
        #    short-TTL negative entry; size cap — CACHE.md §D6/§D9).       ──
        if cache_cfg is not None:
            _cache_store_result(cache_cfg, url, resolved_browser, format, result)
        return result

    async def _fetch_with_curl_cffi(
        self,
        url: str,
        browser: str,
        headers: dict,
        timeout_ms: int,
        proxy: Optional[str] = None,
    ) -> FetchResult:
        """Fetch using curl_cffi's async API with TLS fingerprinting.

        C: Reuses shared AsyncSession per (browser, proxy) pair for
        connection pooling (keep-alive, cookie reuse).  Sessions are cached
        in ``self._curl_sessions`` keyed by ``f"{browser}::{proxy}"``; the
        proxy is part of the key so a valve change yields a fresh session
        instead of silently reusing the old proxy's connection pool.
        """
        from curl_cffi.requests import AsyncSession

        timeout_sec = timeout_ms / 1000

        proxies_dict = {"http": proxy, "https": proxy} if proxy else None

        # C: get or create a reusable session for this (browser, proxy) pair.
        cache_key = f"{browser}::{proxy or 'direct'}"
        session = self._curl_sessions.pop(cache_key, None)
        if session is not None:
            # Refresh LRU position (dict preserves insertion order).
            self._curl_sessions[cache_key] = session
        else:
            if len(self._curl_sessions) >= MAX_CACHED_SESSIONS:
                # Evict the least-recently-used session and close it so its
                # connection pool does not linger.
                evicted_key, evicted = next(iter(self._curl_sessions.items()))
                del self._curl_sessions[evicted_key]
                await self._close_session(evicted)
            session = AsyncSession(
                impersonate=browser,
                proxies=proxies_dict,
            )
            self._curl_sessions[cache_key] = session

        try:
            resp = await session.get(
                url,
                headers=headers,
                timeout=timeout_sec,
                allow_redirects=True,
                http_version="v1",
            )
        except asyncio.CancelledError:
            logger.info("Request cancelled: %s", url)
            raise

        content_type = resp.headers.get("content-type", "") or ""
        resp_headers = dict(resp.headers)
        final_url = str(resp.url)
        status_code = resp.status_code

        # Keep raw bytes only for non-text bodies.  Text responses carry
        # the decoded string alone, so the raw body is not held twice
        # (bytes + str) through the result and pipeline.
        ct_mime = content_type.split(";", 1)[0].strip().lower()
        raw_bytes: Optional[bytes] = None
        if ct_mime.startswith("text/") or ct_mime in Tools._TEXT_LIKE_APPLICATION_TYPES:
            raw_html = resp.text
        elif ct_mime in Tools._EXTRACTABLE_DOCUMENT_TYPES:
            # Full raw body needed for format-specific parsers (PDF, …).
            raw_html = ""
            raw_bytes = resp.content
        else:
            # True binary (image, video, …): keep the body available but
            # never decode it to text (``resp.text`` on binary data is
            # garbage that doubles memory for zero value).
            raw_html = ""
            raw_bytes = resp.content

        return FetchResult(
            raw_html=raw_html,
            final_url=final_url,
            status_code=status_code,
            content_type=content_type,
            resp_headers=resp_headers,
            raw_bytes=raw_bytes,
        )

    async def _fetch_with_httpx(
        self,
        url: str,
        headers: dict,
        timeout_ms: int,
        proxy: Optional[str] = None,
    ) -> FetchResult:
        """Fallback fetch using httpx (no TLS fingerprinting)."""

        import httpx

        request_kwargs = {
            "headers": headers,
            "follow_redirects": True,
            "timeout": timeout_ms / 1000,
        }

        async with httpx.AsyncClient(proxy=proxy) as client:
            try:
                resp = await client.get(url, **request_kwargs)
            except asyncio.CancelledError:
                logger.info("Request cancelled: %s", url)
                raise
            resp.raise_for_status()

            content_type = resp.headers.get("content-type", "") or ""
            resp_headers = dict(resp.headers)
            final_url = str(resp.url)
            status_code = resp.status_code

            # Keep raw bytes only for non-text bodies (see curl_cffi path).
            ct_mime = content_type.split(";", 1)[0].strip().lower()
            raw_bytes: Optional[bytes] = None
            if ct_mime.startswith("text/") or ct_mime in Tools._TEXT_LIKE_APPLICATION_TYPES:
                raw_html = resp.text
            elif ct_mime in Tools._EXTRACTABLE_DOCUMENT_TYPES:
                # Full raw body needed for format-specific parsers (PDF, …).
                raw_html = ""
                raw_bytes = resp.content
            else:
                # True binary (image, video, …): never decode to text.
                raw_html = ""
                raw_bytes = resp.content

            return FetchResult(
                raw_html=raw_html,
                final_url=final_url,
                status_code=status_code,
                content_type=content_type,
                resp_headers=resp_headers,
                raw_bytes=raw_bytes,
            )

    # ──────────────────────────────────────────────
    #  Internal: Content extraction
    # ──────────────────────────────────────────────

    async def _extract_content(
        self,
        raw_html: str,
        url: str,
        format: str,
        include_replies: bool = True,
    ) -> dict:
        """
        Extract clean content from raw HTML.

        Uses trafilatura for primary extraction (similar to Defuddle/Readability).
        Falls back to basic extraction if trafilatura is not available or fails.

        Heavy CPU-bound work (trafilatura, selectolax) is run in a thread
        so the event loop stays responsive and CancelledError can be delivered.
        """
        content = None
        doc = None

        # Guard: trafilatura expects str or bytes — normalise anything else
        if not isinstance(raw_html, (str, bytes)):
            logger.warning(
                "unexpected raw_html type=%s repr=%.200s, coercing to empty string",
                type(raw_html).__name__, repr(raw_html),
            )
            raw_html = ""  # don't str() a list — produces garbage

        # Nothing to extract (a 4xx with an empty body, or a negative cache
        # hit reproducing one — CACHE.md §D9). Both selectolax/lxml and
        # trafilatura log ERROR lines on an empty document, and the result is
        # empty either way, so short-circuit before the parsers.
        if not raw_html.strip():
            return {
                "content": "",
                "title": "",
                "author": "",
                "site": urlparse(url).hostname or "",
                "language": "",
                "published": "",
                "word_count": 0,
            }

        # ── Detect content type for routing ─────────────────
        content_category, content_tree = await self._detect_content_type(raw_html)
        logger.info("Content type detected: %s for %s", content_category, url)

        if content_category == "feed":
            # Feed/forum/listing: use selectolax for full content.
            # Trafilatura would only extract the first post.
            content = await self._basic_extract(raw_html, format, tree=content_tree)
            word_count = len(content.split()) if content else 0
            return {
                "content": content or "",
                "title": self._extract_title(raw_html),
                "author": self._extract_meta(raw_html, "author"),
                "site": urlparse(url).hostname or "",
                "language": self._extract_language(raw_html),
                "published": (
                    self._extract_meta(raw_html, "article:published_time")
                    or self._extract_meta(raw_html, "date")
                    or ""
                ),
                "word_count": word_count,
            }

        # ── Article / Unknown path: existing trafilatura logic ───
        # Belt-and-suspenders guard: ensure raw_html is str/bytes before
        # passing to trafilatura. The top-of-method guard should have caught
        # this already, but certain code paths (e.g. alternate fallback
        # recursion) could land here with a non-string value.
        if not isinstance(raw_html, (str, bytes)):
            logger.warning(
                "raw_html is %s (repr=%.200s) before trafilatura — coercing to empty string",
                type(raw_html).__name__, repr(raw_html),
            )
            raw_html = ""

        # Try trafilatura first (best extraction quality)
        try:
            import trafilatura
            from trafilatura.core import extract_with_metadata

            # Extract with metadata in one pass — run in thread to avoid blocking
            def _do_extract():
                return extract_with_metadata(
                    raw_html,
                    url=url,
                    output_format=format if format in ("markdown", "html", "txt") else "markdown",
                    include_links=True,
                    include_tables=True,
                    include_comments=include_replies,
                )

            doc = await self._run_in_thread(_do_extract)

            if doc is not None and doc.text:
                content = doc.text

        except ImportError:
            logger.warning("trafilatura not available, using basic extraction")
        except Exception as e:
            logger.warning("trafilatura extraction failed: %s — using fallback", e)

        # Fallback: basic extraction
        if not content and format != "json":
            if not isinstance(raw_html, (str, bytes)):
                logger.warning(
                    "raw_html is %s before _basic_extract — coercing to empty string",
                    type(raw_html).__name__,
                )
                raw_html = ""
            content = await self._basic_extract(raw_html, format)

        # Fallback: just return raw text
        if not content:
            if not isinstance(raw_html, (str, bytes)):
                logger.warning(
                    "raw_html is %s before _strip_html — coercing to empty string",
                    type(raw_html).__name__,
                )
                raw_html = ""
            content = await self._run_in_thread(lambda: self._strip_html(raw_html))

        # Build metadata dict from Document if available
        meta = {}
        if doc is not None:
            meta["title"] = doc.title or ""
            meta["author"] = doc.author or ""
            meta["site"] = doc.sitename or ""
            meta["language"] = doc.language or ""
            meta["published"] = doc.date or ""
        else:
            # Try to extract from HTML directly
            meta["title"] = self._extract_title(raw_html)
            meta["author"] = self._extract_meta(raw_html, "author")
            meta["site"] = urlparse(url).hostname or ""
            meta["language"] = self._extract_language(raw_html)
            meta["published"] = (
                self._extract_meta(raw_html, "article:published_time")
                or self._extract_meta(raw_html, "date")
                or ""
            )

        word_count = len(content.split()) if content else 0

        return {
            "content": content or "",
            "title": meta.get("title", ""),
            "author": meta.get("author", ""),
            "site": meta.get("site", ""),
            "language": meta.get("language", ""),
            "published": meta.get("published", ""),
            "word_count": word_count,
        }

    # ── Content-type detection constants ────────────────────────
    # Weights: points contributed when a signal is triggered
    _DT_WEIGHT_FEED_HIGH = 2
    _DT_WEIGHT_FEED_LOW = 1
    _DT_WEIGHT_ARTICLE_OG_TYPE = 3
    _DT_WEIGHT_ARTICLE_META = 1
    _DT_WEIGHT_ARTICLE_SCHEMA = 2
    _DT_WEIGHT_ARTICLE_SINGLE = 2

    # Thresholds: minimum counts to activate each signal
    _DT_S1_HIGH_THRESHOLD = 5  # post-like elements for +2
    _DT_S1_LOW_THRESHOLD = 3   # post-like elements for +1
    _DT_S2_THRESHOLD = 3       # <article> tags
    _DT_S5_THRESHOLD = 2       # pagination links
    _DT_S6_REPEAT_COUNT = 3    # occurrences of same ID base to consider "repeated"
    _DT_S6_HIGH_THRESHOLD = 2  # repeated bases for +2
    _DT_S6_LOW_THRESHOLD = 1   # repeated bases for +1
    _DT_S10_ARTICLE_EQ = 1     # exactly N <article> tags
    _DT_S10_POST_LE = 2        # at most N post-like elements

    # Decision thresholds
    _DT_FEED_MIN_SCORE = 4
    _DT_ARTICLE_MIN_SCORE = 3

    # Blacklist: ID bases that are common single-use containers, not feed items
    _DT_ID_BASE_BLACKLIST: frozenset = frozenset({
        "header", "footer", "nav", "sidebar", "main", "content",
        "wrapper", "container", "section", "page", "article",
        "body", "root", "app", "site", "menu", "modal",
    })

    @staticmethod
    def _detect_content_type_sync(raw_html: str) -> tuple[str, Any]:
        """Synchronous detection logic (runs in a thread).

        Returns:
            (category, tree) where tree is the parsed HTMLParser or None.
        """
        from selectolax.parser import HTMLParser

        tree = HTMLParser(raw_html)

        feed_score = 0
        article_score = 0

        # ── Feed signals ──────────────────────────────────────────────────────────

        # S1: Multiple post-like elements (.post, .entry, .item, .thread, .topic)
        post_elements = len(tree.css(
            ".post, .entry, .item, .thread, .topic"
        ))
        if post_elements >= Tools._DT_S1_HIGH_THRESHOLD:
            feed_score += Tools._DT_WEIGHT_FEED_HIGH
        elif post_elements >= Tools._DT_S1_LOW_THRESHOLD:
            feed_score += Tools._DT_WEIGHT_FEED_LOW

        # S2: Multiple <article> tags
        article_tags = len(tree.css("article"))
        if article_tags >= Tools._DT_S2_THRESHOLD:
            feed_score += Tools._DT_WEIGHT_FEED_LOW

        # S3: Explicit feed container (#posts, #feed, .feed, #threads, etc.)
        feed_containers = len(tree.css(
            "#posts, #feed, .feed, #threads, "
            ".listing, .thread-list, .post-list"
        ))
        if feed_containers >= 1:
            feed_score += Tools._DT_WEIGHT_FEED_HIGH

        # S4: Dual pagination (rel="next" AND rel="prev")
        has_next = bool(tree.css('link[rel="next"], a[rel="next"]'))
        has_prev = bool(tree.css('link[rel="prev"], a[rel="prev"]'))
        if has_next and has_prev:
            feed_score += Tools._DT_WEIGHT_FEED_HIGH

        # S5: Pagination URL params in <a href> (?page=, ?after=, ?offset=)
        page_links = len(tree.css(
            'a[href*="?page="], a[href*="&page="], '
            'a[href*="?after="], a[href*="&after="], '
            'a[href*="?offset="], a[href*="&offset="]'
        ))
        if page_links >= Tools._DT_S5_THRESHOLD:
            feed_score += Tools._DT_WEIGHT_FEED_LOW

        # S6: Repeated ID base patterns (e.g. comment-1, comment-2, comment-3)
        id_counts: dict[str, int] = {}
        for el in tree.css("[id]"):
            raw_id = el.attributes.get("id", "")
            if not raw_id:
                continue
            base = re.sub(r"\d+$", "", raw_id).rstrip("- _")
            if base and base.lower() not in Tools._DT_ID_BASE_BLACKLIST:
                id_counts[base] = id_counts.get(base, 0) + 1
        repeated = sum(1 for c in id_counts.values() if c >= Tools._DT_S6_REPEAT_COUNT)
        if repeated >= Tools._DT_S6_HIGH_THRESHOLD:
            feed_score += Tools._DT_WEIGHT_FEED_HIGH
        elif repeated >= Tools._DT_S6_LOW_THRESHOLD:
            feed_score += Tools._DT_WEIGHT_FEED_LOW

        # ── Article signals ───────────────────────────────────────────────────────

        # S7: Open Graph og:type="article"
        for meta in tree.css('meta[property="og:type"]'):
            if (meta.attributes.get("content") or "").lower() == "article":
                article_score += Tools._DT_WEIGHT_ARTICLE_OG_TYPE
                break

        # S8: Open Graph article:* meta tags (article:published_time, etc.)
        article_meta_count = len(tree.css('meta[property^="article:"]'))
        if article_meta_count >= 1:
            article_score += Tools._DT_WEIGHT_ARTICLE_META

        # S9: Schema.org Article type
        for el in tree.css("[itemtype]"):
            it = (el.attributes.get("itemtype") or "").lower()
            if "schema.org/article" in it:
                article_score += Tools._DT_WEIGHT_ARTICLE_SCHEMA
                break

        # S10: Exactly one <article> AND few post-like elements
        if (
            article_tags == Tools._DT_S10_ARTICLE_EQ
            and post_elements <= Tools._DT_S10_POST_LE
        ):
            article_score += Tools._DT_WEIGHT_ARTICLE_SINGLE

        # ── Decision ──────────────────────────────────────────────────────────────
        if feed_score >= Tools._DT_FEED_MIN_SCORE and feed_score >= article_score:
            return "feed", tree
        if article_score >= Tools._DT_ARTICLE_MIN_SCORE and article_score >= feed_score:
            return "article", tree
        return "unknown", tree

    async def _detect_content_type(self, raw_html: str) -> tuple[str, Any]:
        """
        Classify a page as 'feed', 'article', or 'unknown'.

        Uses selectolax to parse and a heuristic scoring system.
        Runs in a thread to avoid blocking the event loop.

        Returns:
            (category, tree) where tree is the parsed HTMLParser (for feed reuse)
            or None if detection failed.

            category is:
                "feed"    -> page is a feed/forum/listing - use selectolax full extraction
                "article" -> page is a single article - use trafilatura
                "unknown" -> no clear signals - defer to default trafilatura behavior
        """
        try:
            return await self._run_in_thread(lambda: Tools._detect_content_type_sync(raw_html))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Content type detection failed, falling back to 'unknown'"
            )
            return "unknown", None

    async def _basic_extract(self, html: str, format: str, tree=None) -> str:
        """Basic HTML extraction fallback using selectolax or regex.

        If *tree* is provided (a pre-parsed selectolax HTMLParser), it is used
        directly instead of re-parsing the HTML — avoids duplicate work when
        content-type detection already parsed the page.

        Runs in a thread to avoid blocking the event loop.
        """
        try:
            from selectolax.parser import HTMLParser

            def _do_extract():
                nonlocal tree
                if tree is None:
                    tree = HTMLParser(html)

                # Remove unwanted elements
                for tag in ("script", "style", "nav", "header", "footer", "aside"):
                    for node in tree.css(tag):
                        node.decompose()

                if format == "html":
                    return tree.body.html or tree.html or ""

                text = tree.body.text(separator="\n") if tree.body else tree.text()

                if format == "markdown":
                    # Simple conversion: wrap paragraphs
                    lines = []
                    for line in text.split("\n"):
                        stripped = line.strip()
                        if stripped:
                            lines.append(stripped)
                        elif lines and lines[-1]:
                            lines.append("")
                    text = "\n".join(lines)

                return text.strip()

            return await self._run_in_thread(_do_extract)

        except ImportError:
            pass

        # Ultimate fallback: regex strip
        text = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<nav[^>]*>.*?</nav>", "", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text

    # ──────────────────────────────────────────────
    #  Internal: Alternate content fallback
    # ──────────────────────────────────────────────

    async def _try_alternate_fallback(
        self,
        raw_html: str,
        url: str,
        browser: str,
        timeout_ms: int,
        proxy: Optional[str],
        format: str,
        cache_cfg: Optional[_CacheConfig] = None,
    ) -> tuple[dict, list[str]]:
        """
        When the extracted content is too thin, look for <link rel="alternate">
        entries in the HTML <head> and try fetching them.

        Returns: (extracted_dict, list_of_alternate_urls_used)
        """
        alternates_used = []
        try:
            from selectolax.parser import HTMLParser

            def _find_alternates():
                tree = HTMLParser(raw_html)
                return tree.css('link[rel="alternate"]')

            alternates = await self._run_in_thread(_find_alternates)

            candidates = []
            for link in alternates:
                alt_type = link.attributes.get("type", "")
                alt_href = link.attributes.get("href", "")

                if not alt_href or alt_href.startswith("#"):
                    continue

                # Match type to requested format
                if format == "json" and "json" in alt_type.lower():
                    candidates.append(alt_href)
                elif format == "raw" or format == "html":
                    if alt_type in ("text/html", "application/xhtml+xml"):
                        candidates.append(alt_href)
                elif format in ("markdown", "txt"):
                    if alt_type in ("text/markdown", "text/plain"):
                        candidates.append(alt_href)

            if not candidates:
                return {"content": "", "word_count": 0}, alternates_used

            # Resolve relative URLs
            from urllib.parse import urljoin

            # Only try the best candidate — trying 3 alternates per URL
            # in a batch of 50 would mean up to 200 extra fetches, pressuring
            # connection pools and memory. One fallback covers the common case.
            for alt_url in candidates[:1]:
                resolved = urljoin(url, alt_url)
                try:
                    alt_result = await self._fetch_with_fingerprint(
                        url=resolved,
                        browser=browser,
                        timeout_ms=timeout_ms,
                        proxy=proxy,
                        format=format,
                        cache_cfg=cache_cfg,
                    )
                    alt_extracted = await self._extract_content(
                        raw_html=alt_result.raw_html,
                        url=alt_result.final_url,
                        format=format,
                    )
                    # E: free alt_fetch resources immediately
                    if hasattr(alt_result, 'raw_bytes') and alt_result.raw_bytes is not None:
                        del alt_result.raw_bytes
                    if alt_extracted.get("word_count", 0) > MIN_EXTRACTED_WORDS_BEFORE_ALTERNATE_FALLBACK:
                        alternates_used.append(alt_result.final_url)
                        return alt_extracted, alternates_used
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue

        except ImportError:
            pass

        return {"content": "", "word_count": 0}, alternates_used

    # ──────────────────────────────────────────────
    #  Internal: Content-type guard
    # ──────────────────────────────────────────────

    # Application types that carry human-readable text.
    _TEXT_LIKE_APPLICATION_TYPES: frozenset = frozenset({
        "application/json",
        "application/ld+json",
        "application/xml",
        "application/xhtml+xml",
        "application/rss+xml",
        "application/atom+xml",
        "application/javascript",
        "application/ecmascript",
    })

    @staticmethod
    def _is_text_content(content_type: str) -> bool:
        """Return True when *content_type* indicates human-readable text.

        Empty/missing content-type is treated as text (optimistic fallback).
        """
        ct = (content_type or "").strip()
        if not ct:
            return True

        # Strip parameters (e.g. ``text/html; charset=utf-8``)
        mime = ct.split(";", 1)[0].strip().lower()

        if mime.startswith("text/"):
            return True

        return mime in Tools._TEXT_LIKE_APPLICATION_TYPES

    # ── document extraction ──────────────────────

    # Content-types whose body can be parsed into text.
    _EXTRACTABLE_DOCUMENT_TYPES: frozenset = frozenset({
        # PDF
        "application/pdf",
        # Microsoft Office (modern)
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        # Microsoft Office (legacy)
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
        # OpenDocument
        "application/vnd.oasis.opendocument.text",
        "application/vnd.oasis.opendocument.spreadsheet",
        "application/vnd.oasis.opendocument.presentation",
        # Other text-carrying formats
        "application/epub+zip",
        "application/rtf",
        "text/rtf",
    })

    @staticmethod
    def _is_extractable_document(content_type: str) -> bool:
        """Return True when *content_type* is a document format whose text
        we know how to extract (PDF, DOCX, etc.)."""
        ct = (content_type or "").strip()
        if not ct:
            return False
        mime = ct.split(";", 1)[0].strip().lower()
        return mime in Tools._EXTRACTABLE_DOCUMENT_TYPES

    async def _extract_document_content(
        self,
        url: str,
        content_type: str,
        raw_bytes: Optional[bytes],
    ) -> dict:
        """Extract text from a binary document body (PDF, DOCX, …).

        Returns a dict compatible with ``_extract_content``:
        ``{content, title, author, language, published, word_count}``.
        """
        empty = {
            "content": "",
            "title": "",
            "author": "",
            "language": "",
            "published": "",
            "word_count": 0,
        }

        if raw_bytes is None:
            empty["content"] = (
                f"[Document ({content_type}) could not be extracted: "
                "no response body available. Try fetching again.]"
            )
            return empty

        mime = content_type.split(";", 1)[0].strip().lower()

        try:
            if mime == "application/pdf":
                return await self._extract_pdf(url, raw_bytes)

            if mime in (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ):
                return await self._extract_docx(url, raw_bytes)

            # Formats we recognise but don't have a dedicated parser for yet.
            # Return a helpful message rather than binary garbage.
            fmt_name = {
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "Excel (.xlsx)",
                "application/vnd.openxmlformats-officedocument.presentationml.presentation": "PowerPoint (.pptx)",
                "application/msword": "Word (.doc)",
                "application/vnd.ms-excel": "Excel (.xls)",
                "application/vnd.ms-powerpoint": "PowerPoint (.ppt)",
                "application/vnd.oasis.opendocument.text": "OpenDocument Text (.odt)",
                "application/vnd.oasis.opendocument.spreadsheet": "OpenDocument Spreadsheet (.ods)",
                "application/vnd.oasis.opendocument.presentation": "OpenDocument Presentation (.odp)",
                "application/epub+zip": "EPUB",
                "application/rtf": "Rich Text Format",
                "text/rtf": "Rich Text Format",
            }.get(mime, mime)

            empty["content"] = (
                f"[Document format detected: {fmt_name}. "
                f"Text extraction for this format is not yet supported by smart_fetch_url. "
                f"Consider uploading the file directly to Open WebUI's knowledge base for full extraction.]"
            )
            return empty

        except Exception as e:
            logger.error(f"Document extraction failed for {url} ({content_type}): {e}")
            empty["content"] = (
                f"[Document ({content_type}) text extraction failed: {e}]"
            )
            return empty

    async def _extract_pdf(self, url: str, raw_bytes: bytes) -> dict:
        """Extract text and metadata from a PDF using pypdf."""
        import io

        from pypdf import PdfReader

        def _do_extract():
            reader = PdfReader(io.BytesIO(raw_bytes))

            # Metadata
            meta = reader.metadata or {}
            title = str(meta.get("/Title", "") or "").strip()
            author = str(meta.get("/Author", "") or "").strip()

            # Content
            parts: list[str] = []
            for i, page in enumerate(reader.pages):
                text = page.extract_text()
                if text:
                    parts.append(text.strip())

            content = "\n\n".join(parts)
            return {
                "content": content,
                "title": title,
                "author": author,
                "language": "",
                "published": "",
                "word_count": len(content.split()) if content else 0,
            }

        return await self._run_in_thread(_do_extract)

    async def _extract_docx(self, url: str, raw_bytes: bytes) -> dict:
        """Extract text from a modern Word document (.docx).

        A .docx file is a ZIP archive of XML files.  We extract the
        document body from ``word/document.xml`` without pulling in
        ``python-docx`` as an extra dependency.
        """
        import io
        import xml.etree.ElementTree as ET
        import zipfile

        def _do_extract():
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                names = set(zf.namelist())

                if "word/document.xml" not in names:
                    return {
                        "content": "",
                        "title": "",
                        "author": "",
                        "language": "",
                        "published": "",
                        "word_count": 0,
                    }

                doc_xml = zf.read("word/document.xml")

                # Metadata (best-effort, same zip session — no double-open)
                title = ""
                author = ""
                if "docProps/core.xml" in names:
                    try:
                        core_xml = zf.read("docProps/core.xml")
                        core_ns = {
                            "dc": "http://purl.org/dc/elements/1.1/",
                            "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
                            "dcterms": "http://purl.org/dc/terms/",
                        }
                        core_root = ET.fromstring(core_xml)
                        title_el = core_root.find("dc:title", core_ns) or core_root.find("dcterms:title", core_ns)
                        if title_el is not None and title_el.text:
                            title = title_el.text.strip()
                        author_el = core_root.find("dc:creator", core_ns)
                        if author_el is not None and author_el.text:
                            author = author_el.text.strip()
                    except Exception:
                        pass

            # Namespace map for OOXML (outside the with-block — xml is already in memory)
            ns = {
                "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
            }

            root = ET.fromstring(doc_xml)

            # Extract all paragraph texts
            paragraphs: list[str] = []
            for p in root.iter("{%s}p" % ns["w"]):
                texts: list[str] = []
                for t in p.iter("{%s}t" % ns["w"]):
                    if t.text:
                        texts.append(t.text)
                if texts:
                    paragraphs.append("".join(texts))

            content = "\n\n".join(paragraphs)

            return {
                "content": content,
                "title": title,
                "author": author,
                "language": "",
                "published": "",
                "word_count": len(content.split()) if content else 0,
            }

        return await self._run_in_thread(_do_extract)

    # ──────────────────────────────────────────────
    #  Internal: Format helpers
    # ──────────────────────────────────────────────

    def _status_line(
        self,
        error: Optional[dict[str, str]],
        status_code: int,
    ) -> str:
        """Build a single Status line describing the fetch outcome.

        - If there was an operational error (DNS, timeout, block): returns
          the error message directly, e.g. ``"DNS resolution failed"``.
        - If a response was received: returns ``"HTTP {code} {reason}"``,
          e.g. ``"HTTP 200 OK"`` or ``"HTTP 404 Not Found"``.
        """
        if error:
            return error["message"]
        import http
        try:
            reason = http.HTTPStatus(status_code).phrase
            return f"HTTP {status_code} {reason}"
        except ValueError:
            return f"HTTP {status_code}"

    @staticmethod
    def _prepare_content(
        content: str, max_chars: int, offset: int = 0
    ) -> tuple[str, int]:
        """Strip data URIs, then cut the ``offset`` window to ``max_chars``.

        Returns ``(returned_content, total_chars)`` where ``total_chars`` is
        the length **after** base64 stripping and **before** the cut — the
        number the output's truncation marker reports (ISSUES.md #3).

        ``offset`` is an absolute character index into that cleaned content,
        so the returned window is ``cleaned[offset:offset + max_chars]``.
        The total is always the full document length, not the remaining tail,
        so the cursor and ``Size`` share one offset space.

        Stripping first is what keeps ``Size: X of Y`` honest: ``data:``
        URIs are removed from both sides of the comparison, so the delivered
        count never includes base64 bytes the model cannot use.

        ``max_chars`` is always passed through :func:`_clamp_max_chars`, so
        neither a model-supplied value nor an enlarged valve can push the
        result above :data:`MAX_OUTPUT_CHARS` (ISSUES.md #4).
        """
        cap = _clamp_max_chars(max_chars)
        cleaned = _strip_base64(content or "")
        total = len(cleaned)
        start = _requested_offset(offset)
        if start >= total:
            return "", total
        return cleaned[start : start + cap], total

    def _format_output(
        self,
        url: str,
        final_url: str,
        title: str,
        author: str,
        site: str,
        language: str,
        published: str,
        content: str,
        format: str,
        status_code: int,
        note: Optional[str] = None,
        error: Optional[dict[str, str]] = None,
        total_chars: Optional[int] = None,
        offset: int = 0,
        pagination: bool = True,
    ) -> str:
        """Build the final output string.

        ``Status`` is a single line summarising the outcome:
        ``"HTTP 200 OK"`` on success, or the error message on failure.

        ``total_chars`` is the length of the content *before* ``max_chars``
        truncated it. When it exceeds what is being returned, ``Size``
        carries the total and a ``truncated`` marker, so the agent knows the
        response was cut — and, by its absence, that it was not
        (ISSUES.md #3).

        ``offset`` is the absolute start of the window in that same content.
        With ``offset > 0``, the header carries ``Offset`` and, at the end of
        the document, ``EOF: true``. There is deliberately no ``Next`` field:
        a cursor in the response is an invitation to keep fetching, which is
        exactly what the truncation cap exists to prevent. To continue, the
        caller adds the delivered count from ``Size`` to the current
        ``Offset``; the delivered count is the rendered body length after
        :meth:`_fit`, so it never skips characters the header or JSON
        escaping displaced. With ``offset == 0`` no pagination fields are
        emitted at all. ``pagination=False`` (the batch path) suppresses
        them too.

        The returned string is passed through :meth:`_fit`, so the *rendered*
        result — not the content — is what obeys :data:`MAX_OUTPUT_CHARS`
        (ISSUES.md #4: JSON escaping and the header can add 50 % or more).
        """
        status = self._status_line(error, status_code)
        offset = _requested_offset(offset)

        # ── Content: strip base64, then apply the defensive hard cap ────
        # Base64-encoded images/videos are pure token waste — the LLM
        # cannot render them. Then measure: ``Size`` is what the model
        # actually receives, so it must be computed after the strip (it used
        # to overstate pages with inline data URIs).
        #
        # Every ``_execute_fetch`` path already calls ``_prepare_content``,
        # but ``_format_output`` is also used by error/blocked paths and
        # tests. A result must never exceed the hard limit, even if a future
        # caller forgets to prepare it.
        if content and not error:
            content = _strip_base64(content)
            if len(content) > MAX_OUTPUT_CHARS:
                total_chars = max(total_chars or 0, len(content))
                content = content[:MAX_OUTPUT_CHARS]
            body = content
        else:
            body = ""
        if body and total_chars is None:
            # Direct callers (error/blocked paths, tests) may not have gone
            # through ``_prepare_content``; the marker still needs a total.
            total_chars = len(body)

        # ── Build metadata dict (ordered, for consistent text output) ──
        # ``Note`` is added by the renderer *after* ``Size`` so the header
        # keeps its documented order without mutating shared state.
        headers: dict[str, str] = {"Status": status}

        resolved_url = final_url or url
        headers["URL"] = self._clip_metadata(resolved_url, MAX_URL_CHARS)
        if title:
            headers["Title"] = self._clip_metadata(title)
        if author:
            headers["Author"] = self._clip_metadata(author)
        if site and site != urlparse(resolved_url).hostname:
            headers["Site"] = self._clip_metadata(site)
        if language:
            headers["Language"] = self._clip_metadata(language)
        if published:
            headers["Published"] = self._clip_metadata(published)

        def render(rendered_body: str) -> str:
            fields = dict(headers)
            if rendered_body:
                fields["Size"] = self._size_field(len(rendered_body), total_chars)
            if pagination and format in ("skimmd", "markdown", "txt", "json"):
                pagination_fields, no_progress_note = self._offset_fields(
                    offset, len(rendered_body), total_chars
                )
            else:
                # ``html`` and ``raw`` reject offset at the entry point; do
                # not advertise a cursor the caller cannot use.
                pagination_fields, no_progress_note = {}, None
            fields.update(pagination_fields)
            notes = [n for n in (note, no_progress_note) if n]
            if notes:
                fields["Note"] = " ".join(notes)
            if format == "json":
                return json.dumps(
                    {**fields, "content": rendered_body},
                    indent=2,
                    ensure_ascii=False,
                )
            return self._build_metadata_block(fields, rendered_body)

        return self._fit(render, body)

    @staticmethod
    def _clip_metadata(value: str, limit: int = MAX_METADATA_FIELD_CHARS) -> str:
        """Bound a page-derived metadata field (title/author/site/…).

        These strings come from the fetched document and can be arbitrarily
        long (a giant ``<title>`` or ``<meta>`` value). They are not the
        article, so they must not become a context-flooding side channel.
        """
        value = value or ""
        if len(value) <= limit:
            return value
        # Reserve one character for the ellipsis: the clipped field must obey
        # ``limit``, not ``limit + 1``.
        return value[: limit - 1].rstrip() + "…"

    @staticmethod
    def _fit(render: Any, body: str, limit: int = MAX_OUTPUT_CHARS) -> str:
        """Render ``body`` so the returned *string* stays inside ``limit``.

        ``render(body) -> str`` renders one candidate. The cap must be
        enforced here, on the rendered result: JSON escaping turns
        ``\\t`` into two characters and a control character into six, so a
        content-only cut can still return 50 % (or 6x) more than the ceiling
        — and text formats add the header on top (ISSUES.md #4).

        Passes (bounded):

        1. render → measure the real expansion of this body;
        2. proportional cut (``len(body) * limit / len(out)``) → render;
        3. exact cut of the remaining excess → render. Cutting ``N`` content
           characters removes at least ``N`` output characters, so this pass
           is guaranteed for both renderers; the loop is bounded anyway.

        Cost at the ceiling: ~0,4 ms per render (``json.dumps`` of 65 kB).
        The extra passes run on *smaller* content, so they do not raise the
        memory peak, which is set by pass 1 — the same allocation a
        single-pass cut would make.
        """
        out = render(body)
        for attempt in range(3):
            if len(out) <= limit:
                break
            over = len(out) - limit
            if attempt == 0:
                keep = int(len(body) * limit / len(out))
            else:
                keep = len(body) - over
            # Strictly decreasing: a pass that keeps everything cannot help.
            keep = max(0, min(keep, len(body) - 1))
            body = body[:keep]
            out = render(body)
        return out

    @staticmethod
    def _size_field(returned: int, total_chars: Optional[int]) -> str:
        """Render the ``Size`` header value.

        ``Size`` is **informational**: characters delivered, plus the pre-cut
        total when something was cut, so the absence of ``(truncated)`` means
        "this is all there is". It deliberately does not suggest a
        ``max_chars`` to retry with, nor name the ceiling: steering how much
        context the agent spends is not the marker's job (ISSUES.md #3/#4).
        """
        if total_chars is None or total_chars <= returned:
            return str(returned)
        return f"{returned} of {total_chars} (truncated)"

    @staticmethod
    def _offset_fields(
        offset: int, returned: int, total_chars: Optional[int]
    ) -> tuple[dict[str, str], Optional[str]]:
        """Build the pagination header fields for one rendered window.

        Pagination is opt-in: ``offset == 0`` emits no fields at all, so a
        normal truncated result is not an invitation to fetch more. With a
        non-zero offset the only fields are ``Offset`` and, at the end,
        ``EOF`` (plus ``Total`` when the body is empty). There is no
        ``Next``: the caller continues by adding ``returned`` to ``offset``.

        Returns ``(fields, note)``. ``note`` is set only when the window is
        empty although content remains, which means the requested
        ``max_chars`` cannot pay for the header.
        """
        if offset <= 0:
            return {}, None

        fields: dict[str, str] = {"Offset": str(offset)}
        if total_chars is None:
            return fields, None

        next_offset = offset + returned
        if returned == 0 and offset > 0:
            fields["Total"] = str(total_chars)
        if returned == 0 and offset < total_chars:
            fields["EOF"] = "false"
            return fields, (
                "content could not be returned at this offset; "
                "increase max_chars"
            )
        if next_offset >= total_chars:
            fields["EOF"] = "true"
        return fields, None

    @staticmethod
    def _build_metadata_block(fields: dict[str, str], content: str = "") -> str:
        """Render a metadata dict + optional content as ``> key: value`` text."""
        parts: list[str] = [f"> {k}: {v}" for k, v in fields.items()]
        parts.append("")
        if content:
            parts.append(content)
        return "\n".join(parts)

    def _build_raw_response(
        self,
        url: str,
        final_url: str,
        raw_html: str,
        status_code: int,
        content_type: str,
        max_chars: int,
    ) -> str:
        """Build raw format response with metadata prefix.

        ``raw`` still skips extraction, but it honours the same output cap as
        every other format: returning the unprocessed body unbounded let a
        single large page put hundreds of kilobytes into the model context
        (ISSUES.md #4). Base64 data URIs are replaced before measuring.
        """
        raw_html = _strip_base64_raw(raw_html)
        content, total_chars = self._prepare_content(raw_html, max_chars)
        status = self._status_line(None, status_code)

        headers = {
            "Status": status,
            "URL": self._clip_metadata(final_url, MAX_URL_CHARS),
            "Content-Type": self._clip_metadata(content_type),
        }

        def render(body: str) -> str:
            fields = dict(headers)
            if body:
                fields["Size"] = self._size_field(len(body), total_chars)
            return self._build_metadata_block(fields, body)

        return self._fit(render, content)

    # ──────────────────────────────────────────────
    #  Internal: HTML metadata helpers
    # ──────────────────────────────────────────────

    def _extract_title(self, html: str) -> str:
        match = re.search(
            r"<title[^>]*>(.*?)</title>", html, re.DOTALL | re.IGNORECASE
        )
        return match.group(1).strip() if match else ""

    def _extract_meta(self, html: str, name: str) -> str:
        # property variant (og:, article:)
        patterns = [
            rf'<meta\s+(?:property|name)=["\']{name}["\']\s+content=["\'](.*?)["\']',
            rf'<meta\s+content=["\'](.*?)["\']\s+(?:property|name)=["\']{name}["\']',
        ]
        for pattern in patterns:
            match = re.search(pattern, html, re.IGNORECASE)
            if match:
                return match.group(1).strip()
        return ""

    def _extract_language(self, html: str) -> str:
        match = re.search(
            r'<html[^>]*\slang=["\']([a-zA-Z-]+)["\']', html, re.IGNORECASE
        )
        return match.group(1).strip() if match else ""

    def _strip_html(self, html: str) -> str:
        text = re.sub(r"<[^>]+>", " ", html)
        return re.sub(r"\s+", " ", text).strip()

    # ──────────────────────────────────────────────
    #  Internal: UserValves helper
    # ──────────────────────────────────────────────

    @staticmethod
    def _get_user_valves(__user__: Optional[Any]) -> Optional[Any]:
        """Extract the UserValves object from the __user__ dict if available."""
        if __user__ is None:
            return None
        try:
            if isinstance(__user__, dict):
                return __user__.get("valves")
        except Exception:
            pass
        return None

    # ──────────────────────────────────────────────
    #  Internal: Sources / visited URLs helpers
    # ──────────────────────────────────────────────

    @staticmethod
    def _collect_visited_urls(
        original_url: str, final_url: str, alternate_urls: list[str]
    ) -> list[str]:
        """Build a de-duplicated list of all URLs visited during the fetch."""
        seen = set()
        result = []
        for u in (original_url, final_url, *alternate_urls):
            if u and u not in seen:
                seen.add(u)
                result.append(u)
        return result

    @staticmethod
    def _source_document(content: str) -> list[str]:
        """Build the ``document`` array of a citation source (native parity).

        Open WebUI core truncates native ``fetch_url`` citations to the
        first ``SOURCE_DOCUMENT_SNIPPET_CHARS`` characters
        (``content[:500] + '...'``, ``get_citation_source_from_tool_result``).
        Mirror that so citation modals and any source-context injection see
        readable content instead of an empty document. Empty content yields
        ``[""]`` so the event stays well-formed (callers skip it anyway).
        """
        content = content or ""
        snippet = content[:SOURCE_DOCUMENT_SNIPPET_CHARS]
        if len(content) > SOURCE_DOCUMENT_SNIPPET_CHARS:
            snippet += "..."
        return [snippet]

    @staticmethod
    def _batch_result_content(body: str) -> str:
        """Extract citeable content from one batch result body (no header).

        Text-format results open with a ``> key: value`` metadata block
        followed by a blank line; the content starts after it. JSON results
        (no ``>`` prefix) are returned whole. Error/empty results yield
        ``""`` — they must not produce a citation chip without content.
        """
        if body.startswith(">"):
            idx = body.find("\n\n")
            return body[idx + 2 :] if idx != -1 else ""
        return body

    async def _emit_sources(
        self,
        emitter: Optional[Any],
        urls: list[str],
        documents: Optional[list[str]] = None,
    ):
        """
        Emit source events that Open WebUI appends to message.sources.

        The frontend Citations.svelte renders these at the bottom of the message
        with favicons (fetched from google's favicon service).

        Each source carries its fetched content in ``document`` — the same
        convention Open WebUI core uses for the native ``fetch_url`` tool
        (see :meth:`_source_document`). URLs whose content is empty or
        whitespace (errors, empty extractions, dropped batch results) emit
        NO source: a citation chip without content is exactly the broken
        state reported as "sources have ids but no content".

        ``documents`` is parallel to ``urls``; missing entries are treated
        as empty content. Emits all sources concurrently via
        ``asyncio.gather`` instead of sequentially, so N URLs cost one
        ``await`` cycle (the slowest) instead of N sequential
        ``await emitter()`` calls that could delay LLM streaming.
        """
        if emitter is None or not urls:
            return

        items: list[tuple[str, str]] = []
        for i, u in enumerate(urls):
            doc = (
                documents[i] if documents is not None and i < len(documents) else ""
            ) or ""
            if doc.strip():
                items.append((u, doc))

        if not items:
            return

        async def _emit_one(u: str, doc: str):
            await emitter(
                {
                    "type": "source",
                    "data": {
                        "source": {"name": u, "id": u},
                        "document": self._source_document(doc),
                        "metadata": [{"source": u, "name": u, "url": u}],
                    },
                }
            )

        try:
            await asyncio.gather(*(_emit_one(u, doc) for u, doc in items))
        except asyncio.CancelledError:
            raise  # never swallow cancellation
        except Exception:
            pass  # Event emission is best-effort

    async def _emit_status(
        self,
        emitter: Optional[Any],
        description: str,
        done: bool = False,
    ):
        """
        Emit a real-time status event for the Open WebUI progress indicator.

        Uses ``"type": "status"`` which is the only real-time feedback type
        that works in Native Mode.  Always emit a final ``done=True`` to
        stop the shimmer animation.

        Payload format (works identically in Default and Native modes):

        .. code-block:: python

            {
                "type": "status",
                "data": {
                    "description": "Human-readable text",
                    "done": False,      # False = shimmer animation active
                    "hidden": False,     # True = saved to history, not shown
                },
            }
        """
        if emitter is None:
            return
        try:
            await emitter(
                {
                    "type": "status",
                    "data": {
                        "description": description,
                        "done": done,
                        "hidden": False,
                    },
                }
            )
        except asyncio.CancelledError:
            raise  # never swallow cancellation
        except Exception:
            pass  # Event emission is best-effort

    # ──────────────────────────────────────────────
    #  Internal: Error formatting
    # ──────────────────────────────────────────────

    @staticmethod
    def _is_domain_blocked(hostname: str, blocked_patterns: list[str]) -> bool:
        """Check if a hostname matches any blocked domain pattern (suffix match).

        Blocks the domain and all its subdomains.
        E.g. ``youtube.com`` matches ``youtube.com``, ``www.youtube.com``,
        ``m.youtube.com``, but not ``fakyoutube.com``.
        """
        hostname = hostname.lower()
        for pattern in blocked_patterns:
            pattern = pattern.strip().lower()
            if not pattern:
                continue
            if hostname == pattern or hostname.endswith("." + pattern):
                return True
        return False

    def _format_error(self, error: Exception, _url: str = "") -> dict[str, str]:
        """Classify an exception into a structured error dict.

        Uses a hybrid approach:
        1. Classify by exception type first (curl_cffi, httpx, stdlib).
        2. Fall back to string matching for anything that slips through.

        Returns ``{"error_type": "...", "message": "..."}`` so callers
        can use it for both JSON output and text-based metadata without
        duplicating logic.
        """
        # ── stdlib / asyncio errors (no imports needed) ───────────────
        import asyncio

        if isinstance(error, asyncio.TimeoutError):
            return {"error_type": "timeout", "message": "Connection timed out"}

        try:
            if isinstance(error, ConnectionRefusedError):
                return {"error_type": "connection_refused", "message": "Connection refused"}
        except NameError:
            pass

        try:
            import socket
            if isinstance(error, socket.gaierror):
                return {"error_type": "dns", "message": "DNS resolution failed"}
        except (ImportError, NameError):
            pass

        try:
            import ssl
            if isinstance(error, ssl.SSLError):
                return {"error_type": "tls", "message": "SSL connection error"}
        except (ImportError, NameError):
            pass

        # ── curl_cffi errors ──────────────────────────────────────────
        try:
            import curl_cffi.requests.exceptions as curl_exc
            # Order matters: check most specific subclasses *before*
            # more general ones (ConnectTimeout → ConnectionError,
            # CertificateVerifyError → SSLError → ConnectionError).
            if isinstance(error, curl_exc.DNSError):
                return {"error_type": "dns", "message": "DNS resolution failed"}
            if isinstance(error, curl_exc.CertificateVerifyError):
                return {"error_type": "tls", "message": "SSL certificate verification failed"}
            if isinstance(error, curl_exc.ConnectTimeout):
                return {"error_type": "timeout", "message": "Connection timed out"}
            if isinstance(error, curl_exc.ReadTimeout):
                return {"error_type": "timeout", "message": "Connection timed out"}
            if isinstance(error, curl_exc.ProxyError):
                return {"error_type": "proxy", "message": "Proxy connection failed"}
            if isinstance(error, curl_exc.ConnectionError):
                return {"error_type": "connection_refused", "message": "Connection refused"}
            if isinstance(error, curl_exc.HTTPError):
                # Try to extract status code from the error
                msg = str(error)
                for code in ("403", "404", "429", "500", "502", "503"):
                    if code in msg:
                        return {"error_type": f"http_{code}", "message": f"HTTP {code}"}
                return {"error_type": "http_error", "message": msg or "HTTP error"}
        except (ImportError, NameError):
            pass

        # ── httpx errors ──────────────────────────────────────────────
        try:
            import httpx
            if isinstance(error, httpx.ConnectError):
                return {"error_type": "connection_refused", "message": "Connection refused"}
            if isinstance(error, httpx.TimeoutException):
                return {"error_type": "timeout", "message": "Connection timed out"}
            if isinstance(error, httpx.RemoteProtocolError):
                return {"error_type": "tls", "message": "SSL connection error"}
            if isinstance(error, httpx.ProxyError):
                return {"error_type": "proxy", "message": "Proxy connection failed"}
            if isinstance(error, httpx.HTTPStatusError):
                code = error.response.status_code
                return {"error_type": f"http_{code}", "message": f"HTTP {code}"}
            if isinstance(error, httpx.LocalProtocolError):
                return {"error_type": "protocol", "message": "Local protocol error"}
            if isinstance(error, httpx.NetworkError):
                return {"error_type": "network", "message": "Network error"}
        except (ImportError, NameError):
            pass

        # ── Fallback: string matching for anything not caught above ───
        msg = str(error)
        if "Name or service not known" in msg or "nodename nor servname" in msg:
            return {"error_type": "dns", "message": "DNS resolution failed"}
        if "Connection refused" in msg:
            return {"error_type": "connection_refused", "message": "Connection refused"}
        if "timeout" in msg.lower() or "timed out" in msg.lower():
            return {"error_type": "timeout", "message": "Connection timed out"}
        if "403" in msg:
            return {"error_type": "http_403", "message": "403 Forbidden"}
        if "404" in msg:
            return {"error_type": "http_404", "message": "404 Not Found"}
        # Avoid false positives from short patterns — require SSL in context
        if re.search(r"SSL certificate|SSL connect|certificate verify failed", msg, re.IGNORECASE):
            return {"error_type": "tls", "message": "SSL connection error"}
        if "proxy" in msg.lower():
            return {"error_type": "proxy", "message": "Proxy connection failed"}
        return {"error_type": "internal", "message": msg or "Internal error"}


# ═════════════════════════════════════════════════════════════════════════════
#  skimmd — Skimmed Markdown (inline, zero external dependencies)
# ═════════════════════════════════════════════════════════════════════════════
#
# Whitelist-based HTML-to-Markdown converter used by the ``"skimmd"`` output
# format.  Canonical source (with CLI) lives at ``test/skimmd.py``.

from html.parser import HTMLParser

_SKIMMD_WHITELIST = frozenset({
    "a", "img", "video", "source", "picture",
    "p", "br", "hr", "pre", "code",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "dl", "dt", "dd",
    "table", "tr", "td", "th", "thead", "tbody", "caption",
    "strong", "em", "b", "i", "u", "span", "mark", "small",
    "div", "section", "article", "figure", "figcaption",
    "blockquote", "cite", "q",
})

_SKIMMD_NOISY = frozenset({
    "script", "style", "nav", "footer", "header",
    "noscript", "iframe", "meta", "link", "svg", "form",
})

_SKIMMD_VOID = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

_SKIMMD_BLOCK = frozenset({
    "p", "div", "section", "article", "figure", "figcaption",
    "li", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "td", "th",
})

_SKIMMD_LIST = frozenset({"ul", "ol"})

_SKIMMD_ENTITIES = {
    "amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'",
    "nbsp": "\u00a0", "bull": "\u2022", "hellip": "\u2026",
    "mdash": "\u2014", "ndash": "\u2013",
    "laquo": "\u00ab", "raquo": "\u00bb",
    "lsquo": "\u2018", "rsquo": "\u2019",
    "ldquo": "\u201c", "rdquo": "\u201d",
}


class _SkimmdParser(HTMLParser):
    """Whitelist-based HTML-to-Markdown converter (inline for Open WebUI)."""

    def __init__(self, base_url: str | None = None, *, strip_external: bool = True):
        super().__init__(convert_charrefs=False)
        self._output: list[str] = []
        self._buf: list[str] = []
        self._buf_has_internal = False
        self._buf_has_external = False
        self._skip_depth = 0
        self._in_pre = False
        self._list_stack: list[str] = []
        self._list_counters: list[int] = []
        self._in_a = False
        self._a_href = ""
        self._a_is_external = False
        self._base_url = base_url
        self._strip_external = strip_external
        self._origin: str | None = None
        if strip_external and base_url:
            self._origin = urlparse(base_url).hostname

    def _is_external(self, href: str) -> bool:
        if not href or not self._origin:
            return False
        parsed = urlparse(href)
        if not parsed.hostname:
            return False
        return parsed.hostname != self._origin

    def _resolve(self, url: str) -> str:
        # Fragments stay local, and absolute URLs (scheme:...) are already
        # resolved. Everything else — root-relative ("/r/x"), path-relative
        # ("r/x"), protocol-relative ("//host/x"), "?page=2" — is joined
        # against the page URL so its own path and query never leak into the
        # result. Concatenating the page URL with the href duplicated the page
        # path inside every link (e.g. /r/singularity + /r/singularity).
        if not self._base_url or not url or url.startswith("#"):
            return url
        if urlparse(url).scheme:
            return url
        return urljoin(self._base_url, url)

    def _emit(self, text: str) -> None:
        if text:
            self._buf.append(text)

    def _flush_buf(self) -> None:
        if not self._buf:
            return
        if self._strip_external and self._buf_has_external and not self._buf_has_internal:
            self._reset_buf()
            return
        text = "".join(self._buf)
        self._output.append(text)
        self._reset_buf()

    def _reset_buf(self) -> None:
        self._buf = []
        self._buf_has_internal = False
        self._buf_has_external = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _SKIMMD_NOISY:
            if tag not in _SKIMMD_VOID:
                self._skip_depth += 1
            return
        if self._skip_depth:
            return
        attr_dict = {k: v for k, v in attrs if v is not None}
        for key in ("href", "src", "poster"):
            if key in attr_dict:
                attr_dict[key] = self._resolve(attr_dict[key])
        if tag in _SKIMMD_BLOCK:
            self._flush_buf()
        self._handle_prefix(tag, attr_dict)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIMMD_NOISY:
            if tag not in _SKIMMD_VOID:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        self._handle_suffix(tag)
        if tag in _SKIMMD_BLOCK:
            self._flush_buf()

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._strip_external and self._a_is_external:
            return
        text = re.sub(r"\s+", " ", data)
        if text.strip():
            self._emit(text)
            if not self._a_is_external:
                self._buf_has_internal = True

    def handle_entityref(self, name: str) -> None:
        if self._skip_depth:
            return
        if self._strip_external and self._a_is_external:
            return
        self._emit(_SKIMMD_ENTITIES.get(name, f"&{name};"))

    def handle_charref(self, name: str) -> None:
        if self._skip_depth:
            return
        if self._strip_external and self._a_is_external:
            return
        try:
            self._emit(chr(int(name)))
        except (ValueError, OverflowError):
            self._emit(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        pass

    def _handle_prefix(self, tag: str, attrs: dict[str, str]) -> None:
        if tag not in _SKIMMD_WHITELIST:
            return
        # a — links
        if tag == "a":
            href = attrs.get("href", "")
            is_ext = self._is_external(href)
            self._a_href = href
            self._a_is_external = is_ext
            if self._strip_external and is_ext:
                self._buf_has_external = True
                return
            self._emit("[")
            if href:
                self._buf_has_internal = True
            return
        # img
        if tag == "img":
            src = attrs.get("src", "")
            alt = attrs.get("alt", "")
            if src.startswith("data:"):
                self._emit(f"![{alt}]()")
            else:
                self._emit(f"![{alt}]({src})")
            self._buf_has_internal = True
            return
        # video
        if tag == "video":
            src = attrs.get("src", "")
            poster = attrs.get("poster", "")
            parts: list[str] = []
            if poster:
                poster_md = f"![Poster]()" if poster.startswith("data:") else f"![Poster]({poster})"
                parts.append(poster_md)
            if src:
                if src.startswith("data:"):
                    parts.append("[Video]")
                else:
                    parts.append(f"[Video]({src})")
            if parts:
                self._emit(" ".join(parts))
                self._buf_has_internal = True
            return
        # source
        if tag == "source":
            src = attrs.get("src", "")
            if src:
                self._emit(f" [Stream]({src})")
                self._buf_has_internal = True
            return
        if tag == "picture":
            return
        # headings
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit(f"\n{'#' * int(tag[1])} ")
            return
        # lists
        if tag in ("ul", "ol"):
            if not self._list_stack:
                self._emit("\n")
            self._list_stack.append(tag)
            self._list_counters.append(0)
            return
        if tag == "li":
            indent = "  " * len(self._list_stack)
            prefix = "-"
            if self._list_stack and self._list_stack[-1] == "ol":
                self._list_counters[-1] += 1
                prefix = f"{self._list_counters[-1]}."
            self._emit(f"\n{indent}{prefix} ")
            return
        # blockquote
        if tag == "blockquote":
            self._emit("\n> ")
            return
        # code
        if tag == "pre":
            self._in_pre = True
            self._emit("\n```\n")
            return
        if tag == "code" and not self._in_pre:
            self._emit("`")
            return
        # inline formatting
        if tag in ("strong", "b"):
            self._emit("**")
            return
        if tag in ("em", "i"):
            self._emit("*")
            return
        # hr / br
        if tag == "hr":
            self._emit("\n---\n")
            return
        if tag == "br":
            self._emit("\n")
            return

    def _handle_suffix(self, tag: str) -> None:
        if tag not in _SKIMMD_WHITELIST:
            return
        if tag == "a":
            if self._strip_external and self._a_is_external:
                self._a_href = ""
                self._a_is_external = False
                return
            if self._a_href:
                self._emit(f"]({self._a_href})")
            self._a_href = ""
            self._a_is_external = False
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit("\n")
            return
        if tag in ("ul", "ol"):
            if self._list_stack:
                self._list_stack.pop()
                self._list_counters.pop()
            self._emit("\n")
            return
        if tag == "blockquote":
            self._emit("\n")
            return
        if tag == "pre":
            self._in_pre = False
            self._emit("\n```\n")
            return
        if tag == "code" and not self._in_pre:
            self._emit("`")
            return
        if tag in ("strong", "b"):
            self._emit("**")
            return
        if tag in ("em", "i"):
            self._emit("*")
            return

    def get_result(self) -> str:
        self._flush_buf()
        text = "".join(self._output)
        text = re.sub(r" +\n", "\n", text)
        text = re.sub(r"\n +", "\n", text)
        text = re.sub(r"\n{4,}", "\n\n", text)
        text = re.sub(r"  +", " ", text)
        text = re.sub(r"\n\s*\n", "\n\n", text)
        return text.strip()


# 1×1 white transparent GIF in base64 — used as a tiny placeholder for
# stripped base64 images in ``raw`` format output.
_BASE64_PLACEHOLDER_GIF = (
    "data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAAAAAAALAAAAAABAAEAAAICRAEAOw=="
)


def _strip_base64(text: str) -> str:
    """Strip base64-encoded image/video URLs from Markdown content.

    Base64 blobs are pure token waste — the LLM cannot render them.
    This replaces ``![alt](data:...)`` with ``![alt]()`` in all text-based
    output formats, regardless of any ``remove_images``-style flag.
    """
    # Markdown image: ![alt](data:image/...base64,...)  →  ![alt]()
    text = re.sub(
        r'!\[([^\]]*)\]\(data:(?:image|video)[^\)]+\)',
        r'![\1]()',
        text,
    )
    # Markdown video: [Video](data:...)  →  [Video]
    text = re.sub(
        r'\[Video\]\(data:[^\)]+\)',
        '[Video]',
        text,
    )
    return text


def _strip_base64_raw(html: str) -> str:
    """Replace base64 data URIs in raw HTML with a tiny 1×1 white pixel.

    Used in ``raw`` format output — preserves HTML structure (valid image
    references) while eliminating multi-kilobyte base64 blobs.
    """
    # <img src="data:image/...base64,..."  →  <img src="pixel.gif"
    html = re.sub(
        r'src=[\'"]data:(?:image|video)[^\'"]+[\'"]',
        f'src="{_BASE64_PLACEHOLDER_GIF}"',
        html,
    )
    # <source src="data:..."  →  <source src="pixel.gif"
    html = re.sub(
        r'src=[\'"]data:[^\'"]+[\'"]',
        f'src="{_BASE64_PLACEHOLDER_GIF}"',
        html,
    )
    # poster="data:..."  →  poster="pixel.gif"
    html = re.sub(
        r'poster=[\'"]data:[^\'"]+[\'"]',
        f'poster="{_BASE64_PLACEHOLDER_GIF}"',
        html,
    )
    return html


def _skimmd_parse(html: str, base_url: str | None = None, *, strip_external: bool = True) -> str:
    """Convert HTML to Skimmed Markdown (inline for Open WebUI)."""
    parser = _SkimmdParser(base_url=base_url, strip_external=strip_external)
    parser.feed(html)
    return parser.get_result()


# ═════════════════════════════════════════════════════════════════════════════
#  Fetch cache — pure key derivation (design in CACHE.md, §D4)
# ═════════════════════════════════════════════════════════════════════════════
#
# The cache key is a SHA-256 hash of whatever shapes the upstream request:
# accept group (format family), browser fingerprint profile, and the
# normalized URL. The proxy is deliberately NOT in the key (admin-only valve,
# effectively constant; see CACHE.md §D4). Formatting/truncation knobs
# (format family aside), max_chars, include_replies and the fetcher identity
# are also out — see CACHE.md §D4.


def _accept_group(format: str) -> str:
    """Map an output format to its upstream Accept-header group.

    ``json`` and ``raw`` send distinct Accept headers; everything else
    (``skimmd``, ``markdown``, ``html``, ``txt``) shares one — so those
    formats share cache entries.
    """
    if format == "json":
        return "json"
    if format == "raw":
        return "raw"
    return "html"


def _normalize_url(url: str) -> str:
    """Normalize a URL for cache-key purposes.

    - scheme and host lowercased;
    - default port (80 for http, 443 for https) dropped;
    - fragment removed (never sent upstream);
    - query string preserved as-is;
    - userinfo preserved if present (it may affect the response).
    """
    p = urlparse(url)
    scheme = (p.scheme or "http").lower()
    host = (p.hostname or "").lower()
    if not host:
        return url  # not a parseable URL — leave untouched
    try:
        port = p.port
    except ValueError:
        port = None
    if port is not None and (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        port = None
    netloc = host
    if p.username:
        user = p.username
        if p.password:
            user = f"{user}:{p.password}"
        netloc = f"{user}@{host}"
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit((scheme, netloc, p.path or "/", p.query, ""))


def _cache_key(url: str, browser: str, format: str = "markdown") -> str:
    """Derive the on-disk cache filename (sha256 hex) for a fetch.

    Proxy is deliberately not part of the key: it is an admin-only valve
    that is effectively constant, and a runtime change of it is assumed not
    to change the content within the freshness window (see CACHE.md §D4).
    """
    material = "\n".join(
        (_accept_group(format), browser, _normalize_url(url))
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


# ═════════════════════════════════════════════════════════════════════════════
#  Fetch cache — directory resolution, file primitives, async wrappers
#  (design in CACHE.md §D2–D7). Not wired to the fetch path yet.
# ═════════════════════════════════════════════════════════════════════════════

_CACHE_ENTRY_SUFFIX = ".json"


def _cache_now() -> float:
    """Wall-clock seconds — the single clock for freshness/retention."""
    return time.time()


def _cache_root(tool_id: Optional[str] = None) -> Path:
    """Resolve the cache directory for this tool instance.

    Auto-calculated from Open WebUI's own per-tool cache directory — never
    hardcoded, no tool-specific env override. In-process this imports the
    same ``CACHE_DIR`` Open WebUI computes (``DATA_DIR / 'cache'``,
    config.py:181) and appends the per-tool layout Open WebUI already
    creates on save (``cache/tools/<tool_id>``, routers/tools.py:402):

        <DATA_DIR>/cache/tools/<tool_id>/fetch_cache

    ``fetch_cache`` is a dedicated subdirectory so we never collide with
    anything else Open WebUI may put in the per-tool dir.

    Standalone execution (tests, scripts) cannot import ``open_webui``; the
    fallback below is only reached there — the path-based primitives let
    tests inject their own directory anyway.
    """
    tid = tool_id or "smart_fetch_url"
    try:
        from open_webui.config import CACHE_DIR
    except ImportError:
        base = Path(os.environ.get("TMPDIR", "/tmp"))
        return base / "smart_fetch_url_cache" / tid
    return CACHE_DIR / "tools" / tid / "fetch_cache"


def _entry_path(root: Path, key: str) -> Path:
    """Path of the entry file for a cache key."""
    return root / (key + _CACHE_ENTRY_SUFFIX)


def _read_entry(path: Path) -> Optional[dict]:
    """Load an entry file.

    Corrupt JSON is deleted (so it is not re-parsed on every request) and
    reported as a miss. I/O errors return None and leave the file alone.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except ValueError as exc:  # JSONDecodeError / UnicodeDecodeError
        logger.warning("fetch_cache: corrupt entry %s (%s) — deleting", path.name, exc)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    except OSError:
        return None


def _write_entry(path: Path, entry: dict) -> None:
    """Write an entry atomically (unique tmp file + ``os.replace``).

    The tmp name carries the pid so concurrent writers of the same key from
    different processes never share a tmp file; ``os.replace`` is atomic, so
    readers never see a half-written entry and the last writer wins.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    data = json.dumps(entry, ensure_ascii=False).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _touch_entry(path: Path) -> None:
    """Refresh ``lastAccessed`` (the file mtime) when it is old enough.

    Throttled to one update per entry per ``CACHE_TOUCH_INTERVAL_SEC`` — a
    hit is a read, not a rewrite.
    """
    try:
        st = path.stat()
    except OSError:
        return
    if _cache_now() - st.st_mtime >= CACHE_TOUCH_INTERVAL_SEC:
        try:
            os.utime(path, None)
        except OSError:
            pass


def _delete_entry(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _list_entries(root: Path) -> list:
    """Entry files (not tmp files) in the cache directory."""
    try:
        return [
            p for p in root.iterdir()
            if p.is_file() and p.suffix == _CACHE_ENTRY_SUFFIX
        ]
    except OSError:
        return []


def _entry_is_fresh(entry: dict, freshness: float, now: float) -> bool:
    """True when the entry is within the freshness window.

    An entry without ``createdAt`` is treated as stale (it will be
    refetched and rewritten).
    """
    created = entry.get("createdAt")
    return isinstance(created, (int, float)) and (now - created) <= freshness


async def _cache_store(key: str, root: Path, entry: dict) -> None:
    """Persist an entry (awaited form; I/O off the event loop)."""
    await asyncio.to_thread(_write_entry, _entry_path(root, key), entry)


def _cache_safe_url(url: str) -> str:
    """Host + path only for log lines — never query strings or credentials."""
    try:
        p = urlparse(url)
    except ValueError:
        return ""
    host = p.hostname or ""
    return f"{host}{p.path}" if host else ""


def _cache_log(cfg: Optional[_CacheConfig], msg: str, *args) -> None:
    """Per-decision log line, emitted only when ``debug_logging`` is on.

    Off by default: the cache only logs at warning and above unless the
    admin valve is enabled (CACHE.md §7 — deployment runs
    ``GLOBAL_LOG_LEVEL=INFO``, so these go through ``logger.info`` gated by
    the valve, not ``logger.debug`` which the root level would filter).
    """
    if cfg is not None and cfg.debug:
        logger.info("fetch_cache: " + msg, *args)


async def _cache_lookup(
    key: str,
    root: Path,
    freshness: float,
    negative_freshness: float = 0.0,
) -> tuple:
    """Read an entry and classify it.

    Returns ``(entry, existed)``:
    - fresh entry → ``(entry, True)``;
    - stale entry → ``(None, True)`` (caller refetches and overwrites);
    - missing or corrupt → ``(None, False)``.

    Positive entries live for ``freshness`` seconds; negative ones
    (``negative: true`` — CACHE.md §D9) for ``negative_freshness``.
    ``negative_freshness=0`` therefore means "never serve a cached failure"
    (negative entries are always stale, so the caller refetches).
    """
    path = _entry_path(root, key)
    entry = await asyncio.to_thread(_read_entry, path)
    if entry is None:
        return None, False
    ttl = negative_freshness if entry.get("negative") else freshness
    if not _entry_is_fresh(entry, ttl, _cache_now()):
        return None, True
    return entry, True


async def _cache_touch(key: str, root: Path) -> None:
    """Refresh ``lastAccessed`` of an entry that was just served."""
    await asyncio.to_thread(_touch_entry, _entry_path(root, key))


def _cache_store_result(
    cache_cfg: _CacheConfig,
    url: str,
    browser: str,
    format: str,
    result: FetchResult,
) -> None:
    """Fire-and-forget persist when the write rule passes (CACHE.md §D6).

    **Positive** responses (2xx) are stored with their full text body and
    live for ``freshness_seconds``.

    **Negative** responses (4xx/5xx) are stored too — the *negative cache*
    (CACHE.md §D9): the agent's reflex "it came back short/empty, ask
    again" must not turn a 403/429 into a request storm. Negative entries
    live for ``negative_freshness_seconds`` only (default 60 s, ``0``
    disables), reusing the same file/key so a later successful fetch simply
    overwrites them.

    Never written: 3xx (redirects are followed; a surviving 3xx says
    nothing about the resource), extractable documents on the negative path
    (their error page would be parsed as a PDF/DOCX on a cache hit, where
    ``raw_bytes`` is unavailable), and anything over the size cap.
    """
    safe = _cache_safe_url(url)
    status = result.status_code
    negative = not (200 <= status <= 299)

    if negative and not (400 <= status < 600):
        _cache_log(cache_cfg, "write-skip reason=http_%s %s", status, safe)
        return
    if negative and cache_cfg.negative_freshness_seconds <= 0:
        _cache_log(cache_cfg, "write-skip reason=negative-disabled %s", safe)
        return
    if negative and Tools._is_extractable_document(result.content_type):
        _cache_log(cache_cfg, "write-skip reason=negative-document %s", safe)
        return

    raw = result.raw_html
    if not negative and not raw:
        _cache_log(cache_cfg, "write-skip reason=empty-body %s", safe)
        return
    if len(raw) > CACHE_MAX_RAW_HTML_BYTES:
        _cache_log(cache_cfg, "write-skip reason=oversize %s", safe)
        return
    entry = {
        "createdAt": _cache_now(),
        "raw_html": raw,
        "final_url": result.final_url,
        "status_code": result.status_code,
        "content_type": result.content_type,
        "resp_headers": dict(result.resp_headers),
    }
    if negative:
        # Selects the short TTL at read time (``_cache_lookup``). Kept as a
        # flag rather than a baked-in expiry so an admin valve change takes
        # effect on existing entries too.
        entry["negative"] = True
        _cache_log(cache_cfg, "write-negative http_%s %s", status, safe)
    _spawn_cache_write(_cache_key(url, browser, format), cache_cfg.root, entry)


# Fire-and-forget writes: kept referenced so the GC does not reap the task
# mid-write; dropped on completion. A lost write at process exit is
# acceptable for a best-effort cache (CACHE.md §D7).
_PENDING_WRITES: set = set()


async def _drain_pending_writes() -> None:
    """Wait for all fire-and-forget writes (tests / teardown)."""
    while _PENDING_WRITES:
        await asyncio.gather(*list(_PENDING_WRITES), return_exceptions=True)


def _spawn_cache_write(key: str, root: Path, entry: dict) -> None:
    """Persist in the background; the caller returns its result immediately."""
    async def _bg():
        try:
            await _cache_store(key, root, entry)
        except Exception:
            logger.warning(
                "fetch_cache: background write failed for key %s…", key[:12],
                exc_info=True,
            )
    task = asyncio.get_running_loop().create_task(_bg())
    _PENDING_WRITES.add(task)
    task.add_done_callback(_PENDING_WRITES.discard)


# ═════════════════════════════════════════════════════════════════════════════
#  Fetch cache — periodic sweep (design in CACHE.md §D8)
# ═════════════════════════════════════════════════════════════════════════════
#
# The sweep enforces retention only: entries unused (lastAccessed = mtime)
# for longer than cache_retention_seconds are deleted, and when the entry
# count exceeds cache_max_entries the least-recently-used entries are
# evicted. Freshness is NOT the sweep's job — a stale-but-accessed entry is
# kept (it is refetched on demand). Stat-only: never reads payloads.

_SWEEP_STATE: dict = {
    "root": None,
    "retention_seconds": DEFAULT_CACHE_RETENTION_SEC,
    "max_entries": DEFAULT_CACHE_MAX_ENTRIES,
    "interval_sec": SWEEP_INTERVAL_SEC,
}
_SWEEP_TASK = None  # module-level singleton (asyncio.Task or None)


def _sweep_once(
    root: Path,
    retention_seconds: float,
    max_entries: int,
    now: float,
) -> tuple:
    """One retention + LRU + orphan-cleanup pass. Stat-only; never raises.

    Returns ``(removed_orphans, removed_expired, evicted)``.
    """
    removed_orphans = removed_expired = evicted = 0
    try:
        entries: list = []  # (path, mtime) survivors
        for p in root.iterdir():
            try:
                st = p.stat()
            except OSError:
                continue
            if p.name.endswith(".tmp"):
                # Orphaned tmp from an interrupted atomic write. Never delete
                # a fresh one: a concurrent writer may be mid-write.
                if now - st.st_mtime > SWEEP_ORPHAN_AGE_SEC:
                    try:
                        p.unlink()
                        removed_orphans += 1
                    except OSError:
                        pass
            elif p.suffix == _CACHE_ENTRY_SUFFIX:
                if now - st.st_mtime > retention_seconds:
                    try:
                        p.unlink()
                        removed_expired += 1
                    except OSError:
                        pass
                else:
                    entries.append((p, st.st_mtime))
        if max_entries > 0 and len(entries) > max_entries:
            entries.sort(key=lambda t: t[1])  # oldest lastAccessed first
            for p, _ in entries[: len(entries) - max_entries]:
                try:
                    p.unlink()
                    evicted += 1
                except OSError:
                    pass
    except OSError:
        pass  # missing / unreadable directory → nothing to do
    except Exception as exc:
        logger.warning("fetch_cache: sweep pass failed: %s", exc)
    return removed_orphans, removed_expired, evicted


async def _cache_sweep_once_async() -> tuple:
    """Run one sweep pass off the event loop (chunk boundary: two yields)."""
    root = _SWEEP_STATE.get("root")
    if root is None:
        return 0, 0, 0
    retention = float(_SWEEP_STATE.get("retention_seconds", DEFAULT_CACHE_RETENTION_SEC))
    max_entries = int(_SWEEP_STATE.get("max_entries", DEFAULT_CACHE_MAX_ENTRIES))
    await asyncio.sleep(0)
    result = await asyncio.to_thread(
        _sweep_once, root, retention, max_entries, _cache_now()
    )
    await asyncio.sleep(0)
    return result


async def _cache_sweep_loop() -> None:
    """Periodic sweep singleton body. Runs even when the cache is disabled so
    leftovers from a previously-enabled configuration are reaped."""
    while True:
        await asyncio.sleep(float(_SWEEP_STATE.get("interval_sec", SWEEP_INTERVAL_SEC)))
        try:
            await _cache_sweep_once_async()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("fetch_cache: sweep iteration failed", exc_info=True)


def _cache_sweep_start(
    root: Path,
    *,
    retention_seconds: Optional[float] = None,
    max_entries: Optional[int] = None,
    interval_sec: Optional[float] = None,
) -> None:
    """Register the singleton sweep loop (idempotent, lazy).

    Must be called from a running event loop (e.g. the first cache
    operation). Content edits replace the module, which resets the
    singleton — an old task may overlap briefly; the pass is idempotent,
    so this is benign (CACHE.md §D8).
    """
    global _SWEEP_TASK
    _SWEEP_STATE["root"] = root
    if retention_seconds is not None:
        _SWEEP_STATE["retention_seconds"] = retention_seconds
    if max_entries is not None:
        _SWEEP_STATE["max_entries"] = max_entries
    if interval_sec is not None:
        _SWEEP_STATE["interval_sec"] = interval_sec
    if _SWEEP_TASK is None or _SWEEP_TASK.done():
        _SWEEP_TASK = asyncio.get_running_loop().create_task(_cache_sweep_loop())


async def _cache_sweep_stop() -> None:
    """Cancel the singleton sweep (tests / teardown)."""
    global _SWEEP_TASK
    task, _SWEEP_TASK = _SWEEP_TASK, None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
