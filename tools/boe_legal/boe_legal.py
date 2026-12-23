"""
title: BOE Legal
id: boe_legal
author: A. Martin
author_url: https://github.com/amartinr
git_url: https://github.com/amartinr/open-webui-extensions.git
description: Answers questions about Spanish basic legislation in force using the consolidated legislation published by the AEBOE. Returns the text of the relevant article (not the whole law) with its citation, and one call can resolve several queries at once.
required_open_webui_version: 0.9.0
requirements: httpx
version: 1.7.0
licence: MIT
"""

import asyncio
import io
import json
import logging
import math
import os
import re
import sqlite3
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections import OrderedDict
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple, Optional
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
#  Constants
# ──────────────────────────────────────────────

BOE_API_BASE = "https://www.boe.es/datosabiertos/api/legislacion-consolidada"

DEFAULT_MAX_CHARS = 8000
MAX_OUTPUT_CHARS = 32768
ARTICLE_MAX_CHARS = 2000   # per-article clip: one huge article cannot eat the budget
DEFAULT_LIMIT = 3
DEFAULT_TIMEOUT_MS = 15000
DEFAULT_REFRESH_TTL_HOURS = 0  # 0 = refresh only when explicitly asked
MAX_LIMIT = 10
MAX_QUERIES = 8

# Bounded concurrency for the BOE metadata checks (etiquette, DESIGN §2.3).
METADATA_CONCURRENCY = 4

INDEX_FILENAME = "boe_index.db"
SCHEMA_VERSION = "2"

# Memory-only cache for norms fetched on demand from the BOE API.
REMOTE_CACHE_MAX_ENTRIES = 8
REMOTE_CACHE_MAX_BYTES = 8 * 1024 * 1024
# Bound on unindexed BOE ids fetched by a single boe_search call.
MAX_REMOTE_SEARCH_NORMS = 4
# Bounded listing query for unindexed norm resolution (DESIGN §3.1).
LISTING_QUERY_LIMIT = 5
LISTING_IN_FORCE_FILTER = (
    "vigencia_agotada:N and estatus_derogacion:N and "
    "estatus_anulacion:N and estado_consolidacion@codigo:3"
)


# ──────────────────────────────────────────────
#  Valves
# ──────────────────────────────────────────────

_DESC_MAX_CHARS = "Maximum characters returned by a lookup (hard-capped at 32,768)."
_DESC_REFRESH_TTL = (
    "Hours before the index checks BOE metadata again on a call. "
    "0 = only check when boe_refresh_index() is called."
)
_DESC_VERBOSE = "Emit detailed progress status events."
_DESC_TIMEOUT = "HTTP timeout in milliseconds for BOE requests."


class Tools:
    """Open WebUI tool class."""

    class Valves(BaseModel):
        """Admin configuration for the tool."""

        max_chars: int = Field(
            DEFAULT_MAX_CHARS,
            description=_DESC_MAX_CHARS,
            ge=1,
            le=MAX_OUTPUT_CHARS,
        )
        refresh_ttl_hours: int = Field(
            DEFAULT_REFRESH_TTL_HOURS,
            description=_DESC_REFRESH_TTL,
            ge=0,
        )
        verbose: bool = Field(True, description=_DESC_VERBOSE)
        timeout_ms: int = Field(DEFAULT_TIMEOUT_MS, description=_DESC_TIMEOUT, ge=1000)

    class UserValves(BaseModel):
        """Per-user overrides, configurable from the chat session."""

        max_chars: Optional[int] = Field(
            None,
            description=_DESC_MAX_CHARS,
            ge=1,
            le=MAX_OUTPUT_CHARS,
        )

    def __init__(self):
        self.valves = self.Valves()
        # Serialises explicit refresh / cold start calls inside this process.
        self._index_lock = asyncio.Lock()
        # Single-flight: a call that waited for another refresh reuses its
        # result instead of doing a second metadata pass.
        self._last_refresh_at: Optional[float] = None
        self._last_refresh_line: Optional[str] = None
        # Bounded per-instance LRU cache of norms fetched on demand.
        self._remote_cache = OrderedDict()
        self._remote_cache_bytes = 0

    # ── index lifecycle ────────────────────────────────────────────────

    async def _require_index(self, tool_id: Optional[str] = None) -> Path:
        """Return the deployment-built index path.

        The database is built once at deployment time with ``build_index.py``;
        the tool presumes it exists and is consistent. Only a missing file is
        reported up front; any other database problem surfaces as the plain
        error text of the lookup.
        """
        db_path = _db_path(tool_id)
        if not db_path.exists():
            raise BOEError(
                f"BOE index not found at {db_path}; "
                "build it at deployment time with build_index.py"
            )
        if metadata_check_expired(db_path, self.valves.refresh_ttl_hours):
            async with _http_client(self.valves.timeout_ms) as client:
                await refresh_index_data(db_path, client)
        return db_path

    def _verbose_enabled(self) -> bool:
        """Admin-only flag: users cannot change the status events."""
        return bool(self.valves.verbose)

    async def _emit_status(
        self, emitter: Any, description: str, *, verbose: bool, done: bool = False
    ) -> None:
        if emitter is None or not verbose:
            return
        try:
            await emitter(
                {"type": "status", "data": {"description": description, "done": done}}
            )
        except Exception:  # never let an event failure break a lookup
            logger.debug("boe_legal status event failed", exc_info=True)

    def _budget(self, max_chars: Any, __user__: Any) -> int:
        return resolve_max_chars(
            max_chars, _user_valve(__user__, "max_chars"), self.valves.max_chars
        )

    def _remote_cache_get(self, boe_id: str):
        """Return a cached remote norm and mark it as most recently used."""
        entry = self._remote_cache.pop(boe_id, None)
        if entry is None:
            return None
        self._remote_cache[boe_id] = entry
        return entry[0], entry[1]

    def _remote_cache_put(self, boe_id: str, meta, blocks) -> None:
        old = self._remote_cache.pop(boe_id, None)
        if old is not None:
            self._remote_cache_bytes -= old[2]
        size = _estimate_remote_norm_bytes(meta, blocks)
        if size > REMOTE_CACHE_MAX_BYTES:
            return
        while self._remote_cache and (
            self._remote_cache_bytes + size > REMOTE_CACHE_MAX_BYTES
            or len(self._remote_cache) >= REMOTE_CACHE_MAX_ENTRIES
        ):
            _, evicted = self._remote_cache.popitem(last=False)
            self._remote_cache_bytes -= evicted[2]
        self._remote_cache[boe_id] = (meta, blocks, size)
        self._remote_cache_bytes += size

    async def _fetch_remote_norm(self, boe_id: str):
        """Fetch and cache one in-force norm by BOE id (memory only)."""
        cached = self._remote_cache_get(boe_id)
        if cached is not None:
            return cached
        try:
            async with _http_client(self.valves.timeout_ms) as client:
                meta, blocks = await fetch_norm_bundle(
                    client, boe_id, "", sem=asyncio.Semaphore(1)
                )
        except BOEError as exc:
            raise BOEError(f"could not fetch BOE id '{boe_id}': {exc}") from exc
        if not meta.in_force:
            raise BOEError(not_in_force_error_message(boe_id, meta))
        meta = meta._replace(
            abbr=meta.abbr or meta.boe_id,
            name=meta.name or meta.title or meta.boe_id,
        )
        self._remote_cache_put(boe_id, meta, blocks)
        return meta, blocks

    async def _listing_hits(self, term: str) -> "list[ListingNorm]":
        """One bounded listing title query with the in-force predicate."""
        raw = " ".join(str(term).split())
        if not raw:
            return []
        async with _http_client(self.valves.timeout_ms) as client:
            return await fetch_listing(client, raw, sem=asyncio.Semaphore(1))

    async def _resolve_listing_name(self, key: str) -> str:
        """Resolve an unindexed norm title/name to a validated BOE id."""
        raw = " ".join(str(key).split())
        if not raw:
            raise BOEError("no norm in force matches ''")
        try:
            hits = await self._listing_hits(raw)
        except BOEError as exc:
            raise BOEError(f"could not resolve norm '{raw}': {exc}") from exc
        match, candidates = choose_listing_match(raw, hits)
        if match is None:
            if candidates:
                shown = "; ".join(
                    f"{hit.boe_id} — {hit.title}"
                    for hit in candidates[:3]
                )
                raise BOEError(
                    f"ambiguous norm '{raw}'; candidates: {shown}"
                )
            raise BOEError(
                f"no norm in force matches '{raw}'. Use "
                "boe_search_norms to find indexed norms, or pass a BOE id "
                "(BOE-A-YYYY-NNNNN)."
            )
        async with _http_client(self.valves.timeout_ms) as client:
            try:
                meta = await fetch_metadatos(
                    client, match.boe_id, "", sem=asyncio.Semaphore(1)
                )
            except BOEError as exc:
                raise BOEError(
                    f"could not fetch BOE id '{match.boe_id}': {exc}"
                ) from exc
        if not meta.in_force:
            raise BOEError(not_in_force_error_message(match.boe_id, meta))
        return meta.boe_id

    async def _resolve_norms_filter(
        self, conn: sqlite3.Connection, norms: Any
    ) -> tuple[Optional[list[str]], list[str], Optional[str]]:
        """Split ``norms`` into indexed ids and resolved unindexed BOE ids."""
        if norms is None:
            return None, [], None
        if isinstance(norms, str):
            norms = [norms]
        ids: list[str] = []
        remote_ids: list[str] = []
        for item in norms:
            raw = str(item).strip()
            row = resolve_norm(conn, raw)
            if row is None:
                if _BOE_ID_RE.match(raw):
                    boe_id = raw.upper()
                else:
                    boe_id = await self._resolve_listing_name(raw)
                if boe_id not in remote_ids:
                    remote_ids.append(boe_id)
                continue
            if row["id"] not in ids:
                ids.append(row["id"])
        if len(remote_ids) > MAX_REMOTE_SEARCH_NORMS:
            return None, [], (
                f"Error: boe_search can fetch at most {MAX_REMOTE_SEARCH_NORMS} "
                "unindexed BOE ids per call; narrow the norms filter."
            )
        if not ids and not remote_ids:
            return None, [], None
        return ids, remote_ids, None

    def _render_remote_article(
        self, meta, blocks: "list[Block]", article: str, budget: int, offset: int
    ) -> str:
        info = norm_info_from_meta(meta)
        block = find_article_in_blocks(blocks, article)
        if block is None:
            samples = [
                b.title for b in blocks if b.tipo == "precepto" and b.title
            ][:3]
            return unknown_article_error_message(
                info.name, info.abbr, samples, article
            )
        return format_article_output(
            info,
            block.title,
            block.hierarchy,
            block.text,
            derogado=bool(block.derogado),
            upcoming=block.upcoming,
            max_chars=budget,
            offset=offset,
        )

    async def _fetch_remote_article_light(self, boe_id: str, article: str):
        """Fetch one article via metadatos + indice + bloque (no full bundle).

        Returns ``(meta, block)`` or ``(meta, None)`` when the article cannot
        be mapped from the flat index and the caller must fall back to the
        full norm bundle.
        """
        async with _http_client(self.valves.timeout_ms) as client:
            try:
                meta = await fetch_metadatos(
                    client, boe_id, "", sem=asyncio.Semaphore(1)
                )
            except BOEError as exc:
                raise BOEError(f"could not fetch BOE id '{boe_id}': {exc}") from exc
            if not meta.in_force:
                raise BOEError(not_in_force_error_message(boe_id, meta))
            meta = meta._replace(
                abbr=meta.abbr or meta.boe_id,
                name=meta.name or meta.title or meta.boe_id,
            )
            try:
                entries = await fetch_indice(
                    client, boe_id, sem=asyncio.Semaphore(1)
                )
            except BOEError as exc:
                raise BOEError(f"could not fetch BOE id '{boe_id}': {exc}") from exc
            mapped = find_article_in_index(entries, article)
            if mapped is None:
                return meta, None
            try:
                parsed = await fetch_bloque(
                    client,
                    boe_id,
                    mapped.block_id,
                    sem=asyncio.Semaphore(1),
                )
            except BOEError as exc:
                raise BOEError(f"could not fetch BOE id '{boe_id}': {exc}") from exc
        block = next(
            (item for item in parsed if item.block_id == mapped.block_id),
            parsed[0] if parsed else None,
        )
        if block is None:
            return meta, None
        if not block.hierarchy and mapped.hierarchy:
            block = block._replace(hierarchy=mapped.hierarchy)
        return meta, block

    async def _remote_article(
        self, boe_id: str, article: str, budget: int, offset: int = 0
    ) -> str:
        cached = self._remote_cache_get(boe_id)
        if cached is not None:
            meta, blocks = cached
            return self._render_remote_article(
                meta, blocks, article, budget, offset
            )
        meta, block = await self._fetch_remote_article_light(boe_id, article)
        if block is not None:
            info = norm_info_from_meta(meta)
            return format_article_output(
                info,
                block.title,
                block.hierarchy,
                block.text,
                derogado=bool(block.derogado),
                upcoming=block.upcoming,
                max_chars=budget,
                offset=offset,
            )
        full_meta, blocks = await self._fetch_remote_norm(boe_id)
        return self._render_remote_article(
            full_meta, blocks, article, budget, offset
        )

    async def _remote_toc(self, boe_id: str, budget: int, offset: int = 0) -> str:
        meta, blocks = await self._fetch_remote_norm(boe_id)
        info = norm_info_from_meta(meta)
        total, lines = build_toc_lines_from_blocks(blocks)
        header = (
            f"**{info.name} ({info.abbr})** — {total} preceptos · vigente"
            f" · act. {info.updated or 'desconocida'}"
        )
        body = "\n".join(lines)
        if _requested_offset(offset) > 0:
            return fit_paged(
                body, budget, offset=offset, prefix=header, separator="\n\n"
            )
        return fit_content(body, budget, prefix=header, separator="\n\n")

    async def boe_refresh_index(
        self, __event_emitter__: Any = None, __user__: Any = None, __id__: Any = None
    ) -> str:
        """Check the BOE metadata for every norm of the corpus and update the local index.

        Re-indexes only the norms whose consolidation date changed and removes
        any norm that is no longer in force. Returns a one-line summary. Use
        this only when the question demands strict currency; normal lookups
        read the local index and never touch the network.
        """
        db_path = _db_path(__id__)
        verbose = self._verbose_enabled()
        requested_at = time.monotonic()
        await self._emit_status(
            __event_emitter__, "Checking BOE metadata…", verbose=verbose
        )
        try:
            async with self._index_lock:
                if (
                    self._last_refresh_line is not None
                    and self._last_refresh_at is not None
                    and self._last_refresh_at >= requested_at
                ):
                    return self._last_refresh_line
                if not db_path.exists():
                    return (
                        f"Error: BOE index not found at {db_path}; "
                        "build it at deployment time with build_index.py"
                    )
                async with _http_client(self.valves.timeout_ms) as client:
                    summary = await refresh_index_data(db_path, client)
        except (BOEError, sqlite3.Error) as exc:
            logger.warning("boe_legal refresh failed: %s", exc)
            return f"Error: {exc}"
        parts = [
            f"Checked {summary['checked']} norms",
            f"{summary['updated']} updated",
            f"{summary['dropped']} dropped",
            f"{summary['unchanged']} unchanged",
        ]
        line = ", ".join(parts) + "."
        if summary["errors"]:
            line += f" {len(summary['errors'])} metadata checks failed."
        self._last_refresh_at = time.monotonic()
        self._last_refresh_line = line
        await self._emit_status(
            __event_emitter__, "Metadata check complete", verbose=verbose, done=True
        )
        return line


    # ── query surface ──────────────────────────────────────────────────

    async def boe_search(
        self,
        query: Optional[str] = None,
        queries: Optional[list[str]] = None,
        norms: Optional[list[str]] = None,
        limit: int = DEFAULT_LIMIT,
        max_chars: Optional[int] = None,
        offset: int = 0,
        __event_emitter__: Any = None,
        __user__: Any = None,
        __id__: Any = None,
    ) -> str:
        """Search Spanish legislation in force and return the matching articles with their text.

        Each hit header shows the norm and the article identifier after "·"; that identifier is valid for boe_get_article. Searches the local index; unindexed BOE ids or titles/names passed in norms are resolved and fetched on demand from the BOE API.

        :param query: A legal question or keywords, in Spanish.
        :param queries: Several queries to resolve in one call; hits are deduplicated.
        :param norms: Optional norm identifiers to restrict the search: abbreviations (e.g. ["CC", "CP"]), BOE ids or display names/titles (unindexed ones are fetched on demand).
        :param limit: Maximum articles returned per query (1-10, default 3).
        :param max_chars: Maximum characters in the result (capped at 32768).
        :param offset: Character offset into the rendered result body to continue a truncated result (default 0).
        """
        try:
            terms = _collect_queries(query, queries)
            if terms is None:
                return "Error: provide 'query' or a non-empty 'queries' list."
            try:
                lim = int(limit)
            except (TypeError, ValueError):
                lim = DEFAULT_LIMIT
            lim = max(1, min(lim, MAX_LIMIT))
            budget = self._budget(max_chars, __user__)
            offset = _requested_offset(offset)
            verbose = self._verbose_enabled()
            await self._emit_status(
                __event_emitter__, "Searching the BOE index…", verbose=verbose
            )
            db_path = await self._require_index(__id__)
            conn = _connect(db_path)
            try:
                norm_ids, remote_ids, filter_error = (
                    await self._resolve_norms_filter(conn, norms)
                )
                if filter_error:
                    return filter_error
                infos = {
                    row["id"]: norm_info_from_row(row)
                    for row in conn.execute("SELECT * FROM norms")
                }
                local_hits: list[list[ArticleHit]] = []
                for term in terms:
                    if norm_ids is None or norm_ids:
                        local_hits.append(
                            search_articles(conn, term, norm_ids=norm_ids, limit=lim)
                        )
                    else:
                        local_hits.append([])
            finally:
                conn.close()
            remote_norms: list[tuple[str, list]] = []
            if remote_ids:
                await self._emit_status(
                    __event_emitter__, "Fetching BOE norms…", verbose=verbose
                )
                for boe_id in remote_ids:
                    meta, blocks = await self._fetch_remote_norm(boe_id)
                    infos[meta.boe_id] = norm_info_from_meta(meta)
                    remote_norms.append((meta.boe_id, blocks))
            synonyms = load_synonyms(db_path.parent) if remote_norms else {}
            sections: list[tuple[str, list[ArticleHit]]] = []
            for term, indexed_hits in zip(terms, local_hits):
                candidates = list(indexed_hits)
                remote_hits: list[ArticleHit] = []
                for norm_id, blocks in remote_norms:
                    remote_hits.extend(
                        search_blocks(
                            blocks,
                            term,
                            norm_id=norm_id,
                            limit=lim,
                            synonyms=synonyms,
                        )
                    )
                remote_hits.sort(
                    key=lambda hit: (-hit.score, hit.norm_id, hit.block_id)
                )
                candidates.extend(remote_hits)
                hits: list[ArticleHit] = []
                seen_hits: set[tuple[str, str]] = set()
                for hit in candidates:
                    key = (hit.norm_id, hit.block_id)
                    if key in seen_hits:
                        continue
                    seen_hits.add(key)
                    hits.append(hit)
                sections.append((term if len(terms) > 1 else "", hits[:lim]))
            await self._emit_status(
                __event_emitter__, "Search complete", verbose=verbose, done=True
            )
            return format_search_output(
                sections, infos, max_chars=budget, offset=offset
            )
        except Exception as exc:  # never raise to the model
            if isinstance(exc, BOEError):
                logger.warning("boe_legal boe_search failed: %s", exc)
            else:
                logger.exception("boe_legal boe_search failed")
            await self._emit_status(
                __event_emitter__, "Search failed", verbose=verbose, done=True
            )
            return f"Error: {exc}"

    async def boe_get_article(
        self,
        norm: str,
        article: str,
        max_chars: Optional[int] = None,
        offset: int = 0,
        __event_emitter__: Any = None,
        __user__: Any = None,
        __id__: Any = None,
    ) -> str:
        """Return the full text of one article of a norm in force.

        Use the article identifier shown after "·" in boe_search headers. A BOE id or norm title/name not present in the local index is resolved and fetched on demand from the BOE API.

        :param norm: Norm abbreviation (e.g. "CC"), BOE id (e.g. "BOE-A-YYYY-NNNNN"), display name or title (unindexed norms are fetched on demand).
        :param article: Article identifier as shown after "·" in boe_search (e.g. "460", "artículo veintidós"), block id ("a12") or provision title.
        :param max_chars: Maximum characters in the result (capped at 32768).
        :param offset: Character offset into the article text to continue a truncated article (default 0).
        """
        verbose = self._verbose_enabled()
        try:
            budget = self._budget(max_chars, __user__)
            offset = _requested_offset(offset)
            await self._emit_status(
                __event_emitter__, f"Looking up {norm}…", verbose=verbose
            )
            db_path = await self._require_index(__id__)
            conn = _connect(db_path)
            remote_id: Optional[str] = None
            pending_name: Optional[str] = None
            try:
                row = resolve_norm(conn, norm)
                if row is None:
                    if _BOE_ID_RE.match(str(norm).strip()):
                        remote_id = str(norm).strip().upper()
                    else:
                        pending_name = str(norm)
                elif not row["vigente"]:
                    return (
                        f"Error: {row['name']} ({row['abbr']}) is no longer in force."
                    )
                else:
                    block = find_article(conn, row["id"], article)
                    if block is None:
                        return unknown_article_error(conn, row, article)
                    out = format_article_output(
                        norm_info_from_row(row),
                        block.title,
                        block.hierarchy,
                        block.text,
                        derogado=bool(block.derogado),
                        upcoming=block.upcoming,
                        max_chars=budget,
                        offset=offset,
                    )
            finally:
                conn.close()
            if pending_name is not None:
                remote_id = await self._resolve_listing_name(pending_name)
            if remote_id is not None:
                out = await self._remote_article(remote_id, article, budget, offset)
                if out.startswith("Error: "):
                    return out
            await self._emit_status(
                __event_emitter__, "Lookup complete", verbose=verbose, done=True
            )
            return out
        except Exception as exc:
            if isinstance(exc, BOEError):
                logger.warning("boe_legal boe_get_article failed: %s", exc)
            else:
                logger.exception("boe_legal boe_get_article failed")
            await self._emit_status(
                __event_emitter__, "Lookup failed", verbose=verbose, done=True
            )
            return f"Error: {exc}"

    async def boe_get_toc(
        self,
        norm: str,
        max_chars: Optional[int] = None,
        offset: int = 0,
        __event_emitter__: Any = None,
        __user__: Any = None,
        __id__: Any = None,
    ) -> str:
        """Return the table of contents of a norm in force: headings with their article counts.

        It lists chapter/title headings only and does not show individual article titles; use boe_search to find an article identifier. A BOE id or norm title/name not present in the local index is resolved and fetched on demand from the BOE API.

        :param norm: Norm abbreviation (e.g. "CC"), BOE id (e.g. "BOE-A-YYYY-NNNNN"), display name or title (unindexed norms are fetched on demand).
        :param max_chars: Maximum characters in the result (capped at 32768).
        :param offset: Character offset into the table of contents to continue a truncated result (default 0).
        """
        try:
            budget = self._budget(max_chars, __user__)
            offset = _requested_offset(offset)
            db_path = await self._require_index(__id__)
            conn = _connect(db_path)
            remote_id: Optional[str] = None
            pending_name: Optional[str] = None
            try:
                row = resolve_norm(conn, norm)
                if row is None:
                    if _BOE_ID_RE.match(str(norm).strip()):
                        remote_id = str(norm).strip().upper()
                    else:
                        pending_name = str(norm)
                elif not row["vigente"]:
                    return (
                        f"Error: {row['name']} ({row['abbr']}) is no longer in force."
                    )
                else:
                    total, lines = build_toc_lines(conn, row["id"])
                    info = norm_info_from_row(row)
            finally:
                conn.close()
            if pending_name is not None:
                remote_id = await self._resolve_listing_name(pending_name)
            if remote_id is not None:
                return await self._remote_toc(remote_id, budget, offset)
            header = (
                f"**{info.name} ({info.abbr})** — {total} preceptos · vigente"
                f" · act. {info.updated or 'desconocida'}"
            )
            body = "\n".join(lines)
            if offset > 0:
                return fit_paged(
                    body, budget, offset=offset, prefix=header, separator="\n\n"
                )
            return fit_content(body, budget, prefix=header, separator="\n\n")
        except Exception as exc:
            if isinstance(exc, BOEError):
                logger.warning("boe_legal boe_get_toc failed: %s", exc)
            else:
                logger.exception("boe_legal boe_get_toc failed")
            return f"Error: {exc}"

    async def boe_search_norms(
        self,
        query: str = "",
        __event_emitter__: Any = None,
        __user__: Any = None,
        __id__: Any = None,
    ) -> str:
        """List the norms in the index, or find which ones deal with a topic.

        Returns the name, abbreviation and BOE id accepted by the other methods. If no indexed norm matches a non-empty query, a bounded BOE listing title lookup adds up to 5 matches marked as not indexed.

        :param query: Topic or keywords (e.g. "despido", "consumo"); empty lists all norms.
        """
        try:
            budget = self._budget(None, __user__)
            db_path = await self._require_index(__id__)
            conn = _connect(db_path)
            try:
                rows = search_norms_rows(conn, query or "")
                lines = []
                for row in rows:
                    info = norm_info_from_row(row)
                    rango = row["rango"] or "norm"
                    lines.append(
                        f"**{info.name} ({info.abbr})** — {rango}"
                        f" · {info.boe_id} · act. {info.updated or 'desconocida'}"
                    )
            finally:
                conn.close()
            term = (query or "").strip()
            remote_section = False
            if not lines and term:
                try:
                    hits = await self._listing_hits(term)
                except BOEError as exc:
                    logger.warning(
                        "boe_legal boe_search_norms listing failed: %s", exc
                    )
                    hits = []
                for hit in hits:
                    if not hit.advertised_in_force:
                        continue
                    if len(lines) >= LISTING_QUERY_LIMIT:
                        break
                    rango = hit.rango or "norm"
                    updated = _iso_from_raw(hit.fecha_actualizacion)
                    lines.append(
                        f"**{hit.title}** — {rango} · {hit.boe_id}"
                        f" · act. {updated or 'desconocida'} · not indexed"
                    )
                    remote_section = True
            if not lines:
                return "No norms matched that topic."
            if not term:
                header = f"Norms in force ({len(lines)}):"
            elif remote_section:
                header = f"Norms matching '{query}' (BOE listing, not indexed):"
            else:
                header = f"Norms matching '{query}':"
            return fit_output(header + "\n" + "\n".join(lines), budget)
        except Exception as exc:
            if isinstance(exc, BOEError):
                logger.warning("boe_legal boe_search_norms failed: %s", exc)
            else:
                logger.exception("boe_legal boe_search_norms failed")
            return f"Error: {exc}"


def _cache_root(tool_id: Optional[str] = None) -> Path:
    """Resolve the directory that holds the index for this tool instance.

    Follows ``smart_fetch_url``'s convention: auto-calculated from Open
    WebUI's own per-tool cache directory — never hardcoded.

        <DATA_DIR>/cache/tools/<tool_id>/boe_index.db

    Standalone execution (tests, scripts) cannot import ``open_webui``; the
    fallback below is only reached there.
    """
    tid = tool_id or "boe_legal"
    try:
        from open_webui.config import CACHE_DIR
    except ImportError:
        base = Path(os.environ.get("TMPDIR", "/tmp"))
        return base / "boe_legal_cache" / tid
    return CACHE_DIR / "tools" / tid


def _db_path(tool_id: Optional[str] = None) -> Path:
    """Path of the SQLite index file."""
    return _cache_root(tool_id) / INDEX_FILENAME


# ──────────────────────────────────────────────
#  BOE metadata
# ──────────────────────────────────────────────


class BOEError(Exception):
    """Any failure talking to the BOE API or parsing its response."""


class NormMeta(NamedTuple):
    """Norm metadata as returned by ``/id/{id}/metadatos``."""

    boe_id: str
    abbr: str
    title: str
    rango: str
    fecha_actualizacion: str
    url_eli: str
    url_html: str
    estado_consolidacion: str
    vigencia_agotada: str
    estatus_derogacion: str
    estatus_anulacion: str
    name: str = ""  # short display name from the deployment corpus

    @property
    def in_force(self) -> bool:
        """True only for norms the index must contain (DESIGN §4.4)."""
        return (
            self.vigencia_agotada == "N"
            and self.estatus_derogacion == "N"
            and self.estatus_anulacion == "N"
            and self.estado_consolidacion == "3"
        )

    @property
    def updated_iso(self) -> str:
        """``fecha_actualizacion`` as YYYY-MM-DD (empty when unknown)."""
        raw = self.fecha_actualizacion[:8]
        if len(raw) == 8 and raw.isdigit():
            return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
        return ""


def not_in_force_error_message(boe_id: str, meta: NormMeta) -> str:
    """Plain error text for a norm that fails the in-force predicate."""
    details = (
        f"estado_consolidacion={meta.estado_consolidacion or 'desconocido'}, "
        f"vigencia_agotada={meta.vigencia_agotada or 'desconocido'}, "
        f"estatus_derogacion={meta.estatus_derogacion or 'desconocido'}, "
        f"estatus_anulacion={meta.estatus_anulacion or 'desconocido'}"
    )
    return f"BOE id '{boe_id}' is not consolidated and in force ({details})"


class ListingNorm(NamedTuple):
    """One norm entry from the ``/legislacion-consolidada`` listing."""

    boe_id: str
    title: str
    rango: str = ""
    fecha_actualizacion: str = ""
    vigencia_agotada: str = ""
    estado_consolidacion: str = ""

    @property
    def advertised_in_force(self) -> bool:
        """True when the listing fields shown do not contradict in-force."""
        return self.vigencia_agotada == "N" and self.estado_consolidacion == "3"


def _elem_text(elem: Optional[ET.Element], path: str) -> str:
    if elem is None:
        return ""
    node = elem.find(path)
    return (node.text or "").strip() if node is not None and node.text else ""


def parse_metadatos(xml_bytes: bytes, abbr: str, *, name: str = "") -> NormMeta:
    """Parse a BOE ``/metadatos`` response into a :class:`NormMeta`."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise BOEError(f"invalid metadata XML: {exc}") from exc

    status = _elem_text(root, "status/code")
    if status != "200":
        detail = _elem_text(root, "status/text") or "unexpected response"
        raise BOEError(f"BOE metadata request failed ({status}): {detail}")

    md = root.find(".//metadatos")
    if md is None:
        raise BOEError("BOE metadata response has no <metadatos>")

    estado = md.find("estado_consolidacion")
    estado_code = (estado.get("codigo") or "") if estado is not None else ""

    boe_id = _elem_text(md, "identificador")
    if not boe_id:
        raise BOEError("BOE metadata response has no identificador")

    return NormMeta(
        boe_id=boe_id,
        abbr=abbr,
        name=name,
        title=_elem_text(md, "titulo"),
        rango=_elem_text(md, "rango"),
        fecha_actualizacion=_elem_text(md, "fecha_actualizacion"),
        url_eli=_elem_text(md, "url_eli"),
        url_html=_elem_text(md, "url_html_consolidada"),
        estado_consolidacion=estado_code,
        vigencia_agotada=_elem_text(md, "vigencia_agotada"),
        estatus_derogacion=_elem_text(md, "estatus_derogacion"),
        estatus_anulacion=_elem_text(md, "estatus_anulacion"),
    )


def parse_listing(xml_bytes: bytes) -> list[ListingNorm]:
    """Parse a BOE catalog listing response into :class:`ListingNorm` rows."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise BOEError(f"invalid listing XML: {exc}") from exc

    status = _elem_text(root, "status/code")
    if status != "200":
        detail = _elem_text(root, "status/text") or "unexpected response"
        raise BOEError(f"BOE listing request failed ({status}): {detail}")

    out: list[ListingNorm] = []
    for item in root.findall(".//data/item"):
        boe_id = _elem_text(item, "identificador")
        if not boe_id:
            continue
        estado = item.find("estado_consolidacion")
        out.append(
            ListingNorm(
                boe_id=boe_id,
                title=_elem_text(item, "titulo"),
                rango=_elem_text(item, "rango"),
                fecha_actualizacion=_elem_text(item, "fecha_actualizacion"),
                vigencia_agotada=_elem_text(item, "vigencia_agotada"),
                estado_consolidacion=(
                    (estado.get("codigo") or "") if estado is not None else ""
                ),
            )
        )
    return out


# ──────────────────────────────────────────────
#  Consolidated text: blocks
# ──────────────────────────────────────────────


class Block(NamedTuple):
    """One consolidated block (article, heading, preamble, ...)."""

    block_id: str
    tipo: str
    title: str
    hierarchy: str
    text: str
    derogado: int
    fecha_vigencia: str
    upcoming: str  # fecha_vigencia of a newer version not yet in force


DEROGADO_RE = re.compile(r"\(\s*derogad", re.IGNORECASE)


def _collect_version_text(elem: ET.Element, out: list[str]) -> None:
    """Collect text of a <version>, dropping editorial notes (nota_pie)."""
    if elem.tag == "blockquote":
        return
    if "nota_pie" in (elem.get("class") or ""):
        return
    if elem.text:
        out.append(elem.text)
    for child in elem:
        _collect_version_text(child, out)
        if child.tail:
            out.append(child.tail)


def _version_text(version: ET.Element) -> str:
    parts: list[str] = []
    _collect_version_text(version, parts)
    return " ".join("".join(parts).split())


def _hierarchy_label(parts: dict[str, str]) -> str:
    return " › ".join(v for v in parts.values() if v)


def _parse_bloque(
    elem: ET.Element, today_str: str, hierarchy: dict[str, str]
) -> Optional[Block]:
    block_id = (elem.get("id") or "").strip()
    if not block_id:
        return None
    tipo = (elem.get("tipo") or "").strip().lower()
    title = (elem.get("titulo") or "").strip()

    if tipo in ("encabezado", "cabecera"):
        up = title.upper()
        if up.startswith(("TÍTULO", "TITULO")):
            hierarchy["titulo"] = title
            hierarchy["capitulo"] = ""
            hierarchy["seccion"] = ""
        elif up.startswith(("CAPÍTULO", "CAPITULO")):
            hierarchy["capitulo"] = title
            hierarchy["seccion"] = ""
        elif up.startswith(("SECCIÓN", "SECCION")):
            hierarchy["seccion"] = title
        return Block(block_id, tipo, title, _hierarchy_label(hierarchy), "", 0, "", "")

    layout = _hierarchy_label(hierarchy)
    if tipo != "precepto":
        # Preamble, initial note, signature: structure only, no text stored.
        return Block(block_id, tipo, title, layout, "", 0, "", "")

    versions = [child for child in elem if child.tag == "version"]
    if not versions:
        return Block(block_id, tipo, title, layout, "", 0, "", "")

    def _vig(v: ET.Element) -> str:
        return v.get("fecha_vigencia") or ""

    latest = max(versions, key=_vig)
    upcoming = ""
    chosen = latest
    if _vig(latest) and _vig(latest) > today_str:
        # Vacatio legis: a newer version is published but not yet in force.
        in_force_versions = [v for v in versions if _vig(v) <= today_str]
        if in_force_versions:
            chosen = max(in_force_versions, key=_vig)
            upcoming = _vig(latest)

    text = _version_text(chosen)
    derogado = 1 if DEROGADO_RE.search(text) else 0
    return Block(
        block_id=block_id,
        tipo=tipo,
        title=title,
        hierarchy=layout,
        text=text,
        derogado=derogado,
        fecha_vigencia=_vig(chosen),
        upcoming=upcoming,
    )


def parse_texto(xml_bytes: bytes, *, today: Optional[date] = None) -> list[Block]:
    """Parse a BOE ``/texto`` (or block) response into :class:`Block` rows.

    Streaming parse: each ``<bloque>`` is processed and cleared as soon as it
    ends, so peak memory stays a few MB regardless of the law size.
    """
    today_str = (today or date.today()).strftime("%Y%m%d")
    blocks: list[Block] = []
    hierarchy = {"titulo": "", "capitulo": "", "seccion": ""}
    try:
        stream = io.BytesIO(xml_bytes)
        for event, elem in ET.iterparse(stream, events=("end",)):
            if event != "end" or elem.tag != "bloque":
                continue
            parsed = _parse_bloque(elem, today_str, hierarchy)
            if parsed is not None:
                blocks.append(parsed)
            elem.clear()
    except ET.ParseError as exc:
        raise BOEError(f"invalid text XML: {exc}") from exc
    if not blocks:
        raise BOEError("BOE text response has no bloques")
    return blocks


class IndexEntry(NamedTuple):
    """One flat ``/texto/indice`` entry (no ``tipo`` or hierarchy)."""

    block_id: str
    title: str
    fecha_actualizacion: str = ""
    url: str = ""


def parse_indice(xml_bytes: bytes) -> list[IndexEntry]:
    """Parse a BOE ``/texto/indice`` response into :class:`IndexEntry` rows."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise BOEError(f"invalid indice XML: {exc}") from exc

    status = _elem_text(root, "status/code")
    if status != "200":
        detail = _elem_text(root, "status/text") or "unexpected response"
        raise BOEError(f"BOE indice request failed ({status}): {detail}")

    entries: list[IndexEntry] = []
    for elem in root.findall(".//bloque"):
        block_id = _elem_text(elem, "id")
        if not block_id:
            continue
        entries.append(
            IndexEntry(
                block_id=block_id,
                title=_elem_text(elem, "titulo"),
                fecha_actualizacion=_elem_text(elem, "fecha_actualizacion"),
                url=_elem_text(elem, "url"),
            )
        )
    if not entries:
        raise BOEError("BOE indice response has no bloques")
    return entries


def index_blocks_from_entries(entries: list[IndexEntry]) -> list[Block]:
    """Approximate blocks from the flat index, with derived hierarchy.

    ``/texto/indice`` carries no ``tipo`` flag; titles are matched by prefix
    to track TÍTULO/CAPÍTULO/SECCIÓN context as the full parser does.
    """
    hierarchy = {"titulo": "", "capitulo": "", "seccion": ""}
    blocks: list[Block] = []
    for entry in entries:
        title = entry.title or ""
        up = title.upper()
        if up.startswith(("TÍTULO", "TITULO")):
            hierarchy["titulo"] = title
            hierarchy["capitulo"] = ""
            hierarchy["seccion"] = ""
        elif up.startswith(("CAPÍTULO", "CAPITULO")):
            hierarchy["capitulo"] = title
            hierarchy["seccion"] = ""
        elif up.startswith(("SECCIÓN", "SECCION")):
            hierarchy["seccion"] = title
        blocks.append(
            Block(
                entry.block_id,
                "precepto",
                title,
                _hierarchy_label(hierarchy),
                "",
                0,
                "",
                "",
            )
        )
    return blocks


def find_article_in_index(entries: list[IndexEntry], article: str) -> Optional[Block]:
    """Map an article identifier to one index entry (with derived hierarchy)."""
    return find_article_in_blocks(index_blocks_from_entries(entries), article)


# ──────────────────────────────────────────────
#  SQLite index
# ──────────────────────────────────────────────

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS norms (
    id                  TEXT PRIMARY KEY,
    abbr                TEXT NOT NULL,
    name                TEXT NOT NULL DEFAULT '',
    title               TEXT NOT NULL DEFAULT '',
    rango               TEXT NOT NULL DEFAULT '',
    fecha_actualizacion TEXT NOT NULL DEFAULT '',
    url_eli             TEXT NOT NULL DEFAULT '',
    url_html            TEXT NOT NULL DEFAULT '',
    vigente             INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS blocks (
    rid            INTEGER PRIMARY KEY,
    norm_id        TEXT NOT NULL,
    ord            INTEGER NOT NULL,
    block_id       TEXT NOT NULL,
    tipo           TEXT NOT NULL DEFAULT '',
    title          TEXT NOT NULL DEFAULT '',
    hierarchy      TEXT NOT NULL DEFAULT '',
    text           TEXT NOT NULL DEFAULT '',
    derogado       INTEGER NOT NULL DEFAULT 0,
    fecha_vigencia TEXT NOT NULL DEFAULT '',
    upcoming       TEXT NOT NULL DEFAULT '',
    UNIQUE (norm_id, block_id)
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
    text, title,
    norm_id UNINDEXED, block_id UNINDEXED,
    content='blocks', content_rowid='rid',
    tokenize="unicode61 remove_diacritics 1"
);
"""


def _connect(path: Path) -> sqlite3.Connection:
    """Open a short-lived connection with bounded, temp-file-free PRAGMAs."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA cache_size=-8000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA mmap_size=0")
    return conn


def fts5_supported(conn: sqlite3.Connection) -> bool:
    """True when this SQLite build has FTS5 compiled in."""
    try:
        conn.execute("CREATE VIRTUAL TABLE temp.fts5_probe USING fts5(x)")
        conn.execute("DROP TABLE temp.fts5_probe")
        return True
    except sqlite3.OperationalError:
        return False


def init_index(conn: sqlite3.Connection, *, use_fts5: Optional[bool] = None) -> None:
    """Create the schema and record its version and FTS5 capability."""
    if use_fts5 is None:
        use_fts5 = fts5_supported(conn)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.executescript(SCHEMA_SQL)
    if use_fts5:
        conn.executescript(FTS_SQL)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (SCHEMA_VERSION,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('fts5', ?)",
        ("1" if use_fts5 else "0",),
    )
    conn.commit()


def reset_index(conn: sqlite3.Connection) -> None:
    """Drop every table (used when the schema is stale or corrupt)."""
    conn.execute("DROP TABLE IF EXISTS articles_fts")
    conn.execute("DROP TABLE IF EXISTS blocks")
    conn.execute("DROP TABLE IF EXISTS norms")
    conn.execute("DROP TABLE IF EXISTS meta")
    conn.commit()


def get_meta(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM meta")}
    except sqlite3.Error:
        return {}


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value)
    )
    conn.commit()


def index_ready(conn: sqlite3.Connection) -> bool:
    meta = get_meta(conn)
    return meta.get("schema_version") == SCHEMA_VERSION and "fts5" in meta


def uses_fts5(conn: sqlite3.Connection) -> bool:
    return get_meta(conn).get("fts5") == "1"


def _delete_norm_rows(conn: sqlite3.Connection, norm_id: str, use_fts5: bool) -> None:
    if use_fts5:
        conn.execute(
            "INSERT INTO articles_fts(articles_fts, rowid, text, title, norm_id, block_id) "
            "SELECT 'delete', rid, text, title, norm_id, block_id "
            "FROM blocks WHERE norm_id = ? AND tipo = 'precepto'",
            (norm_id,),
        )
    conn.execute("DELETE FROM blocks WHERE norm_id = ?", (norm_id,))


def replace_norm(
    conn: sqlite3.Connection,
    meta: NormMeta,
    blocks: list[Block],
    *,
    use_fts5: bool,
) -> None:
    """Insert/replace one norm and its blocks in a single transaction."""
    with conn:
        existing = conn.execute(
            "SELECT name FROM norms WHERE id = ?", (meta.boe_id,)
        ).fetchone()
        display_name = (
            meta.name
            or (existing["name"] if existing is not None else "")
            or meta.abbr
        )
        _delete_norm_rows(conn, meta.boe_id, use_fts5)
        conn.execute(
            "INSERT OR REPLACE INTO norms"
            "(id, abbr, name, title, rango, fecha_actualizacion, url_eli, url_html, vigente) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                meta.boe_id,
                meta.abbr,
                display_name,
                meta.title,
                meta.rango,
                meta.fecha_actualizacion,
                meta.url_eli,
                meta.url_html,
                1 if meta.in_force else 0,
            ),
        )
        if not meta.in_force or not blocks:
            return
        conn.executemany(
            "INSERT INTO blocks"
            "(norm_id, ord, block_id, tipo, title, hierarchy, text, derogado, "
            " fecha_vigencia, upcoming) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    meta.boe_id,
                    ord_idx,
                    b.block_id,
                    b.tipo,
                    b.title,
                    b.hierarchy,
                    b.text,
                    b.derogado,
                    b.fecha_vigencia,
                    b.upcoming,
                )
                for ord_idx, b in enumerate(blocks)
            ],
        )
        if use_fts5:
            conn.execute(
                "INSERT INTO articles_fts(rowid, text, title, norm_id, block_id) "
                "SELECT rid, text, title, norm_id, block_id FROM blocks "
                "WHERE norm_id = ? AND tipo = 'precepto'",
                (meta.boe_id,),
            )


def load_norms(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """All stored norms keyed by BOE id."""
    return {row["id"]: row for row in conn.execute("SELECT * FROM norms")}


# ──────────────────────────────────────────────
#  BOE HTTP client
# ──────────────────────────────────────────────


def _http_client(timeout_ms: int) -> httpx.AsyncClient:
    """One short-lived XML client (closed by ``async with`` at the call site)."""
    return httpx.AsyncClient(
        headers={"Accept": "application/xml"},
        timeout=httpx.Timeout(timeout_ms / 1000.0),
        follow_redirects=True,
    )


def metadatos_url(boe_id: str) -> str:
    return f"{BOE_API_BASE}/id/{boe_id}/metadatos"


def listing_query_url(term: str, *, limit: int = LISTING_QUERY_LIMIT) -> str:
    """Listing URL for one bounded title query with the in-force predicate."""
    cleaned = " ".join(str(term).split())
    escaped = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    query = f'titulo:"{escaped}" and {LISTING_IN_FORCE_FILTER}'
    payload = {"query": {"query_string": {"query": query}}}
    encoded = quote(json.dumps(payload, ensure_ascii=False), safe="")
    return f"{BOE_API_BASE}?query={encoded}&limit={int(limit)}"


def texto_url(boe_id: str) -> str:
    return f"{BOE_API_BASE}/id/{boe_id}/texto"


def indice_url(boe_id: str) -> str:
    return f"{BOE_API_BASE}/id/{boe_id}/texto/indice"


def bloque_url(boe_id: str, block_id: str) -> str:
    return f"{BOE_API_BASE}/id/{boe_id}/texto/bloque/{block_id}"


def bundle_url(boe_id: str) -> str:
    """Single request with metadatos + analisis + texto for one norm."""
    return f"{BOE_API_BASE}/id/{boe_id}"


async def _get_xml(client: httpx.AsyncClient, url: str) -> bytes:
    try:
        resp = await client.get(url)
    except httpx.HTTPError as exc:
        raise BOEError(f"BOE request failed: {exc}") from exc
    if resp.status_code != 200:
        raise BOEError(f"BOE returned HTTP {resp.status_code} for {url}")
    return resp.content


async def fetch_metadatos(
    client: httpx.AsyncClient, boe_id: str, abbr: str, *, sem: asyncio.Semaphore
) -> NormMeta:
    async with sem:
        raw = await _get_xml(client, metadatos_url(boe_id))
    return parse_metadatos(raw, abbr)


async def fetch_listing(
    client: httpx.AsyncClient,
    term: str,
    *,
    sem: asyncio.Semaphore,
    limit: int = LISTING_QUERY_LIMIT,
) -> list[ListingNorm]:
    """One bounded listing query restricted to norms in force."""
    async with sem:
        raw = await _get_xml(client, listing_query_url(term, limit=limit))
    return parse_listing(raw)


async def fetch_texto(
    client: httpx.AsyncClient,
    boe_id: str,
    *,
    sem: asyncio.Semaphore,
    today: Optional[date] = None,
) -> list[Block]:
    async with sem:
        raw = await _get_xml(client, texto_url(boe_id))
    return parse_texto(raw, today=today)


async def fetch_indice(
    client: httpx.AsyncClient, boe_id: str, *, sem: asyncio.Semaphore
) -> list[IndexEntry]:
    async with sem:
        raw = await _get_xml(client, indice_url(boe_id))
    return parse_indice(raw)


async def fetch_bloque(
    client: httpx.AsyncClient,
    boe_id: str,
    block_id: str,
    *,
    sem: asyncio.Semaphore,
    today: Optional[date] = None,
) -> list[Block]:
    async with sem:
        raw = await _get_xml(client, bloque_url(boe_id, block_id))
    return parse_texto(raw, today=today)


async def fetch_norm_bundle(
    client: httpx.AsyncClient,
    boe_id: str,
    abbr: str,
    *,
    sem: asyncio.Semaphore,
    name: str = "",
    today: Optional[date] = None,
) -> tuple[NormMeta, list[Block]]:
    """One request per norm: ``/id/{id}`` carries metadatos and texto together."""
    async with sem:
        raw = await _get_xml(client, bundle_url(boe_id))
    meta = parse_metadatos(raw, abbr, name=name)
    if not meta.in_force:
        return meta, []
    return meta, parse_texto(raw, today=today)


# ──────────────────────────────────────────────
#  Index orchestration (cold start, reconcile, refresh)
# ──────────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _remove_db_files(db_path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            candidate.unlink()


async def refresh_index_data(
    db_path: Path, client: httpx.AsyncClient, *, today: Optional[date] = None
) -> dict[str, Any]:
    """Check metadata for every indexed norm and re-index only what changed."""
    conn = _connect(db_path)
    try:
        if not index_ready(conn):
            raise BOEError("index is not initialised")
        use_fts5 = uses_fts5(conn)
        stored = list(load_norms(conn).values())
        sem = asyncio.Semaphore(METADATA_CONCURRENCY)
        results = await asyncio.gather(
            *(
                fetch_metadatos(client, row["id"], row["abbr"], sem=sem)
                for row in stored
            ),
            return_exceptions=True,
        )
        summary: dict[str, Any] = {
            "checked": len(stored), "updated": 0, "dropped": 0,
            "unchanged": 0, "errors": [],
        }
        for row, item in zip(stored, results):
            if isinstance(item, Exception):
                summary["errors"].append(str(item))
                continue
            meta = item
            changed = (
                row["fecha_actualizacion"] != meta.fecha_actualizacion
                or bool(row["vigente"]) != meta.in_force
            )
            if not changed:
                summary["unchanged"] += 1
                continue
            if meta.in_force:
                blocks = await fetch_texto(
                    client, row["id"], sem=sem, today=today
                )
                replace_norm(conn, meta, blocks, use_fts5=use_fts5)
                summary["updated"] += 1
            else:
                was_in_force = bool(row["vigente"])
                replace_norm(conn, meta, [], use_fts5=use_fts5)
                if was_in_force:
                    summary["dropped"] += 1
        set_meta(conn, "last_metadata_check_at", _now_iso())
        return summary
    finally:
        conn.close()


def metadata_check_expired(db_path: Path, ttl_hours: int) -> bool:
    """True when the TTL valve asks for a metadata check on this call."""
    if ttl_hours <= 0:
        return False
    if not db_path.exists():
        return True
    try:
        conn = _connect(db_path)
        try:
            last = get_meta(conn).get("last_metadata_check_at")
        finally:
            conn.close()
    except sqlite3.Error:
        return True
    if not last:
        return True
    try:
        then = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - then).total_seconds() >= ttl_hours * 3600


# ──────────────────────────────────────────────
#  Article search (FTS5 + pure-Python BM25 fallback)
# ──────────────────────────────────────────────


class ArticleHit(NamedTuple):
    """One matched article row."""

    norm_id: str
    block_id: str
    title: str
    hierarchy: str
    text: str
    derogado: int
    upcoming: str
    score: float


_TOKEN_RE = re.compile(r"[a-z0-9]+")


def strip_accents(text: str) -> str:
    """Lowercase and remove diacritics (shared by FTS and BM25 paths)."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(strip_accents(text))


# Small Spanish stopword set used only to relax a query that matched nothing
# with all its terms (natural-language questions carry filler words).
SPANISH_STOPWORDS = frozenset(
    """
    a al algo ante bajo con contra de del desde donde el ella ellas ellos en
    entre era eran eras eres es esa esas ese eso esos esta estaba estaban
    estamos estan estas este esto estos ha habia habian han has hasta hay la
    las le les lo los mas me mi mis mucho muy no nos o os para pero poco por
    porque que quien se sea sean ser si sin sobre solo son su sus tal tambien
    te tiene tienen todo tu tus un una uno unos y ya
    """.split()
)


def relaxed_tokens(tokens: list[str]) -> list[str]:
    """Query tokens without stopwords (empty when the query is all stopwords)."""
    return [tok for tok in tokens if tok not in SPANISH_STOPWORDS]


# Synonym lexicon: the data lives in a plain-text file next to the SQLite
# database (``<DATA_DIR>/cache/tools/<tool_id>/boe_synonyms.txt``), not in the
# code. It is used only when a strict query did not fill the requested results,
# so the agent gets recall for questions phrased with everyday words or with a
# different legal term than the norm uses. Expansion is internal: it changes
# which articles are retrieved, never the output tokens.
SYNONYMS_FILENAME = "boe_synonyms.json"
SYNONYMS_VERSION = 1

# Open WebUI loads a tool by exec()ing its source from the database, so
# ``__file__`` may not exist there (it does when run from the repo/tests).
try:
    _MODULE_DIR: Optional[Path] = Path(__file__).resolve().parent
except NameError:
    _MODULE_DIR = None


def parse_synonyms(text: str) -> dict[str, tuple[str, ...]]:
    """Parse the JSON synonym lexicon into ``{token: (alternatives…)}``.

    Expected shape::

        {"version": 1, "synonyms": {"alquiler": ["arrendamiento", "arrendar"]}}

    A flat mapping without the ``synonyms`` wrapper is also accepted. Keys and
    alternatives are normalized to accent-free lowercase tokens; multi-word
    keys are ignored. Raises :class:`ValueError` on malformed content.
    """
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid synonym lexicon JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("synonym lexicon must be a JSON object")
    if "synonyms" in payload:
        entries = payload["synonyms"]
    else:
        entries = {
            key: value
            for key, value in payload.items()
            if key not in ("version", "description")
        }
    if not isinstance(entries, dict):
        raise ValueError("'synonyms' must be a JSON object")
    synonyms: dict[str, list[str]] = {}
    for raw_key, raw_values in entries.items():
        keys = tokenize(str(raw_key))
        if len(keys) != 1:
            continue
        key = keys[0]
        if isinstance(raw_values, str):
            raw_values = [raw_values]
        if not isinstance(raw_values, (list, tuple)):
            continue
        current = synonyms.setdefault(key, [])
        for item in raw_values:
            for alt in tokenize(str(item)):
                if alt != key and alt not in current:
                    current.append(alt)
    return {key: tuple(values) for key, values in synonyms.items() if values}


def _conn_db_dir(conn: sqlite3.Connection) -> Optional[Path]:
    """Directory of the SQLite database behind ``conn`` (None for :memory:)."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        try:
            name, file = row["name"], row["file"]
        except (IndexError, KeyError):
            name, file = row[1], row[2]
        if name == "main" and file:
            return Path(file).resolve().parent
    return None


def load_synonyms(
    db_dir: Optional[Path], module_dir: Optional[Path] = None
) -> dict[str, tuple[str, ...]]:
    """Read the synonym lexicon: first next to the DB, then next to the module.

    If the DB directory has no ``boe_synonyms.txt`` but the module directory
    does, the file is copied next to the DB so it can be edited there. When no
    file exists anywhere the lexicon is simply empty (the stemmer and the OR
    relaxation still apply).
    """
    if module_dir is None:
        module_dir = _MODULE_DIR
    module_file = (module_dir / SYNONYMS_FILENAME) if module_dir is not None else None
    if db_dir is not None:
        db_file = db_dir / SYNONYMS_FILENAME
        try:
            if not db_file.exists() and module_file is not None and module_file.exists():
                db_dir.mkdir(parents=True, exist_ok=True)
                db_file.write_text(
                    module_file.read_text(encoding="utf-8", errors="replace"),
                    encoding="utf-8",
                )
            if db_file.exists():
                return parse_synonyms(db_file.read_text(encoding="utf-8", errors="replace"))
        except OSError as exc:
            logger.warning("boe_legal could not use %s: %s", db_dir, exc)
        except ValueError as exc:
            logger.warning("boe_legal ignoring %s: %s", db_file, exc)
            return {}
    if module_file is not None and module_file.exists():
        try:
            return parse_synonyms(module_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return {}
    return {}


_PRONOUN_SUFFIXES = (
    "selas", "selos", "sela", "selo", "las", "los", "les", "la", "lo", "le",
    "nos", "me", "te", "se",
)
_VERB_SUFFIXES = (
    "ariamos", "eriamos", "iriamos", "aremos", "eremos", "iremos",
    "abais", "iais", "aban", "abas", "aron", "ieron",
    "ando", "iendo", "ados", "adas", "idos", "idas",
    "ado", "ada", "ido", "ida", "aba", "ais", "eis",
    "ar", "er", "ir", "en", "an",
)


def stem_token(token: str) -> str:
    """Conservative Spanish stemmer for relaxed query expansion.

    Strips enclitic pronouns, common verb endings and plurals so that
    ``consumirlas``/``consumen``/``consumida`` share the stem ``consum``.
    Only used to widen a query; it never touches the indexed text.
    """
    if len(token) <= 3 or token.isdigit():
        return token
    word = token
    for pronoun in _PRONOUN_SUFFIXES:
        if len(word) > len(pronoun) + 3 and word.endswith(pronoun):
            word = word[: -len(pronoun)]
            break
    stemmed = False
    for suffix in _VERB_SUFFIXES:
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            word = word[: -len(suffix)]
            stemmed = True
            break
    if not stemmed and len(word) > 4 and word.endswith("es"):
        word = word[:-2]
    elif not stemmed and len(word) > 3 and word.endswith("s"):
        word = word[:-1]
    return word


def expand_query_groups(
    tokens: list[str], synonyms: Optional[dict[str, tuple[str, ...]]] = None
) -> list[list[str]]:
    """Alternative term groups per token: raw, stem and lexicon synonyms."""
    synonyms = synonyms or {}
    groups: list[list[str]] = []
    for token in tokens:
        variants = {token}
        stem = stem_token(token)
        if stem and stem != token:
            variants.add(stem)
        for key in (token, stem):
            for synonym in synonyms.get(key, ()):
                for alt in tokenize(synonym):
                    variants.add(alt)
                    alt_stem = stem_token(alt)
                    if alt_stem != alt:
                        variants.add(alt_stem)
        groups.append(sorted(variants))
    return groups


def build_groups_expression(groups: list[list[str]]) -> str:
    """FTS5 OR expression over the alternative groups of a relaxed query."""
    parts: list[str] = []
    for variants in groups:
        terms = [f"{v}*" if len(v) >= 4 else v for v in variants]
        parts.append("(" + " OR ".join(terms) + ")" if len(terms) > 1 else terms[0])
    return " OR ".join(parts)


def group_coverage(groups: list[list[str]], text: str) -> int:
    """How many query concept groups are present in ``text`` (prefix match)."""
    doc_tokens = set(tokenize(text))
    covered = 0
    for variants in groups:
        for variant in variants:
            if variant in doc_tokens or (
                len(variant) >= 4
                and any(tok.startswith(variant) for tok in doc_tokens)
            ):
                covered += 1
                break
    return covered


def build_match_expression(tokens: list[str], *, any_term: bool = False) -> str:
    """FTS5 MATCH expression: AND by default, OR for relaxed queries.

    Tokens of 4+ characters get a prefix wildcard so inflection is covered.
    """
    parts = [f"{tok}*" if len(tok) >= 4 else tok for tok in tokens]
    return (" OR " if any_term else " ").join(parts)


def _row_to_hit(row: sqlite3.Row) -> ArticleHit:
    return ArticleHit(
        norm_id=row["norm_id"],
        block_id=row["block_id"],
        title=row["title"],
        hierarchy=row["hierarchy"],
        text=row["text"],
        derogado=row["derogado"],
        upcoming=row["upcoming"],
        score=float(row["score"]),
    )


def _norm_filter(column: str, norm_ids: Optional[list[str]]) -> tuple[str, list[Any]]:
    if not norm_ids:
        return "", []
    placeholders = ", ".join("?" for _ in norm_ids)
    return f" AND {column} IN ({placeholders})", list(norm_ids)


def _search_fts(
    conn: sqlite3.Connection,
    expression: str,
    norm_ids: Optional[list[str]],
    limit: int,
) -> list[ArticleHit]:
    clause, params = _norm_filter("b.norm_id", norm_ids)
    sql = (
        "SELECT b.norm_id, b.block_id, b.title, b.hierarchy, b.text, b.derogado, "
        "       b.upcoming, -bm25(articles_fts, 1.0, 3.0, 0.0, 0.0) AS score "
        "FROM articles_fts JOIN blocks b ON b.rid = articles_fts.rowid "
        "WHERE articles_fts MATCH ? AND b.tipo = 'precepto' AND b.derogado = 0"
        + clause
        + " ORDER BY score DESC, b.norm_id, b.ord LIMIT ?"
    )
    rows = conn.execute(sql, [expression, *params, limit]).fetchall()
    return [_row_to_hit(row) for row in rows]


class _SearchDoc(NamedTuple):
    """One searchable precepto (indexed row or on-demand block)."""

    norm_id: str
    block_id: str
    title: str
    hierarchy: str
    text: str
    derogado: int
    upcoming: str
    ord: int


def _bm25_hits(
    docs: list[_SearchDoc],
    tokens: list[str],
    limit: int,
    synonyms: dict[str, tuple[str, ...]],
) -> list[ArticleHit]:
    """Pure-Python BM25 ranking shared by local and on-demand searches.

    Strict all-terms hits come first; if they do not fill ``limit``, the query
    is relaxed to an OR over non-stopword terms expanded with the stemmer and
    synonym lexicon and re-ranked by concept coverage.
    """
    if not docs or limit <= 0:
        return []

    n_docs = len(docs)
    doc_text: list[dict[str, int]] = []
    doc_len: list[int] = []
    doc_freq: dict[str, int] = {}
    for doc in docs:
        text_counts: dict[str, int] = {}
        for tok in tokenize(doc.text):
            text_counts[tok] = text_counts.get(tok, 0) + 1
        title_tokens = set(tokenize(doc.title))
        doc_text.append({**text_counts, **{t: text_counts.get(t, 0) + 2 for t in title_tokens}})
        doc_len.append(sum(text_counts.values()) or 1)
        for tok in set(text_counts) | title_tokens:
            doc_freq[tok] = doc_freq.get(tok, 0) + 1

    k1, b = 1.5, 0.75
    avg_len = sum(doc_len) / n_docs
    terms: list[tuple[str, list[str], float]] = []
    for token in tokens:
        prefix = len(token) >= 4
        matched = [
            vocab for vocab in doc_freq
            if vocab == token or (prefix and vocab.startswith(token))
        ]
        if matched:
            df = sum(doc_freq[vocab] for vocab in matched)
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
        else:
            idf = 0.0
        terms.append((token, matched, idf))
    strict_possible = all(matched for _, matched, _ in terms)
    relaxed = relaxed_tokens(tokens)
    relaxed_groups = expand_query_groups(relaxed, synonyms) if relaxed else []
    relaxed_keep = set(relaxed)

    strict: list[tuple[float, int]] = []
    relaxed_hits: list[tuple[int, float, int]] = []
    for idx, counts in enumerate(doc_text):
        score = 0.0
        matched_all = strict_possible
        matched_relaxed = 0
        for token, matched, idf in terms:
            if not matched:
                continue
            tf = sum(counts.get(vocab, 0) for vocab in matched)
            if not tf:
                matched_all = False
                continue
            if token in relaxed_keep:
                matched_relaxed += 1
            denom = tf + k1 * (1.0 - b + b * doc_len[idx] / avg_len)
            score += idf * (tf * (k1 + 1.0) / denom)
        if matched_all and score > 0:
            strict.append((score, idx))
        elif matched_relaxed and score > 0 and relaxed_groups:
            coverage = group_coverage(
                relaxed_groups, f"{docs[idx].title} {docs[idx].text}"
            )
            relaxed_hits.append((coverage, score, idx))

    strict.sort(key=lambda item: (-item[0], docs[item[1]].norm_id, docs[item[1]].ord))
    relaxed_hits.sort(
        key=lambda item: (-item[0], -item[1], docs[item[2]].norm_id, docs[item[2]].ord)
    )
    ordered = strict + [(score, idx) for _, score, idx in relaxed_hits]

    hits: list[ArticleHit] = []
    for score, idx in ordered[:limit]:
        doc = docs[idx]
        hits.append(
            ArticleHit(
                norm_id=doc.norm_id,
                block_id=doc.block_id,
                title=doc.title,
                hierarchy=doc.hierarchy,
                text=doc.text,
                derogado=doc.derogado,
                upcoming=doc.upcoming,
                score=score,
            )
        )
    return hits


def _search_bm25(
    conn: sqlite3.Connection,
    tokens: list[str],
    norm_ids: Optional[list[str]],
    limit: int,
) -> list[ArticleHit]:
    """Pure-Python BM25 over the ``precepto`` rows (no FTS5 available)."""
    clause, params = _norm_filter("norm_id", norm_ids)
    rows = conn.execute(
        "SELECT norm_id, block_id, title, hierarchy, text, derogado, upcoming, ord "
        "FROM blocks WHERE tipo = 'precepto' AND derogado = 0" + clause,
        params,
    ).fetchall()
    docs = [
        _SearchDoc(
            row["norm_id"],
            row["block_id"],
            row["title"],
            row["hierarchy"],
            row["text"],
            row["derogado"],
            row["upcoming"],
            row["ord"],
        )
        for row in rows
    ]
    if not docs:
        return []
    synonyms = load_synonyms(_conn_db_dir(conn)) if relaxed_tokens(tokens) else {}
    return _bm25_hits(docs, tokens, limit, synonyms)


def search_blocks(
    blocks: list[Block],
    query: str,
    *,
    norm_id: str,
    limit: int = 5,
    synonyms: Optional[dict[str, tuple[str, ...]]] = None,
) -> list[ArticleHit]:
    """Search precepto blocks fetched on demand with the index matching rules."""
    tokens = tokenize(query)
    if not tokens or limit <= 0:
        return []
    docs = [
        _SearchDoc(
            norm_id,
            block.block_id,
            block.title,
            block.hierarchy,
            block.text,
            block.derogado,
            block.upcoming,
            ord_idx,
        )
        for ord_idx, block in enumerate(blocks)
        if block.tipo == "precepto" and not block.derogado
    ]
    return _bm25_hits(docs, tokens, limit, synonyms or {})


def search_articles(
    conn: sqlite3.Connection,
    query: str,
    *,
    norm_ids: Optional[list[str]] = None,
    limit: int = 5,
    use_fts5: Optional[bool] = None,
) -> list[ArticleHit]:
    """Search the index and return up to ``limit`` article hits for ``query``.

    Strict all-terms matching comes first. If that does not fill ``limit``,
    the query is relaxed to an OR over its non-stopword terms, expanded with
    a light Spanish stemmer and a legal synonym lexicon, and the candidates
    are re-ranked by how many query concepts they cover (strict hits first).
    Expansion is internal: it changes which articles are retrieved, never the
    output tokens.
    """
    tokens = tokenize(query)
    if not tokens or limit <= 0:
        return []
    if use_fts5 is None:
        use_fts5 = uses_fts5(conn)
    if not use_fts5:
        return _search_bm25(conn, tokens, norm_ids, limit)
    hits = _search_fts(conn, build_match_expression(tokens), norm_ids, limit)
    relaxed = relaxed_tokens(tokens)
    if len(hits) < limit and relaxed:
        groups = expand_query_groups(relaxed, load_synonyms(_conn_db_dir(conn)))
        candidates = _search_fts(
            conn, build_groups_expression(groups), norm_ids, max(limit * 6, 30)
        )
        seen = {(hit.norm_id, hit.block_id) for hit in hits}
        fresh = [hit for hit in candidates if (hit.norm_id, hit.block_id) not in seen]
        fresh.sort(
            key=lambda hit: (
                -group_coverage(groups, f"{hit.title} {hit.text}"),
                -hit.score,
                hit.norm_id,
                hit.block_id,
            )
        )
        hits.extend(fresh[: limit - len(hits)])
    return hits


# ──────────────────────────────────────────────
#  Output formatting and budget
# ──────────────────────────────────────────────


def _iso_from_raw(raw: str) -> str:
    """``YYYYMMDD…`` (BOE raw date) → ``YYYY-MM-DD`` (empty when unknown)."""
    raw8 = (raw or "")[:8]
    if len(raw8) == 8 and raw8.isdigit():
        return f"{raw8[:4]}-{raw8[4:6]}-{raw8[6:]}"
    return ""


def resolve_max_chars(argument: Any, user_value: Any, admin_value: Any) -> int:
    """Precedence: method argument > user valve > admin valve > default.

    ``0`` (or a negative value) means "do not cut" and resolves to the hard
    ceiling; nothing can raise the ceiling.
    """
    for candidate in (argument, user_value, admin_value):
        if candidate is None:
            continue
        if isinstance(candidate, str) and not candidate.strip():
            continue
        try:
            value = int(str(candidate).strip())
        except (TypeError, ValueError):
            continue
        if value <= 0:
            return MAX_OUTPUT_CHARS
        return max(1, min(value, MAX_OUTPUT_CHARS))
    return DEFAULT_MAX_CHARS


def fit_output(text: str, max_chars: int, *, keep_tail: int = 0) -> str:
    """Trim ``text`` so the whole result (marker included) fits ``max_chars``.

    When the content is cut, a leading ``Size: X of Y (truncated)`` marker
    states the delivered and total character counts. The marker is
    informational only: no retry hint is ever added. ``keep_tail`` reserves
    the last N characters (the citations footer) so sources survive the cut.
    """
    if max_chars <= 0:
        max_chars = MAX_OUTPUT_CHARS
    if len(text) <= max_chars:
        return text
    total = len(text)
    tail = text[-keep_tail:] if keep_tail and keep_tail < len(text) else ""
    tail_cost = len(tail) + 1 if tail else 0
    deliver = max(0, max_chars - tail_cost - 60)
    for _ in range(4):
        prefix = text[:deliver]
        marker = f"Size: {len(prefix)} of {total} (truncated)\n"
        overflow = len(prefix) + len(marker) + tail_cost - max_chars
        if overflow <= 0:
            return marker + prefix + ("\n" + tail if tail else "")
        deliver = max(0, deliver - overflow)
    out = f"Size: 0 of {total} (truncated)\n"
    return (out + tail)[:max_chars]


def _requested_offset(value: Any) -> int:
    """Normalize a caller-supplied pagination offset.

    Offsets are absolute character indices into the content being read. A
    missing, blank, non-numeric or negative value means "start at the
    beginning" rather than an error; ``bool`` is rejected (``True`` would
    otherwise mean offset 1).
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


def _windowed_output(
    content: str,
    max_chars: int,
    *,
    offset: int,
    paged: bool,
    prefix: str,
    suffix: str,
    separator: str,
) -> str:
    """Shared content-window renderer for :func:`fit_content` / :func:`fit_paged`."""
    if max_chars <= 0:
        max_chars = MAX_OUTPUT_CHARS
    total = len(content)
    suffix = suffix or ""

    def render(window: str, eof: bool) -> str:
        if paged:
            markers = [f"Offset: {offset}"]
            if window:
                markers.append(f"Size: {len(window)} of {total} (truncated)")
            else:
                markers.append(f"Total: {total}")
            if eof:
                markers.append("EOF: true")
            elif not window:
                markers.append("EOF: false")
            head = "\n".join(markers) + "\n"
        else:
            head = f"Size: {len(window)} of {total} (truncated)\n"
        if prefix and window:
            body = prefix + separator + window
        elif prefix:
            body = prefix
        else:
            body = window
        return head + body + suffix

    if not paged:
        if prefix and content:
            full = prefix + separator + content
        elif prefix:
            full = prefix
        else:
            full = content
        full += suffix
        if len(full) <= max_chars:
            return full
    if paged and offset >= total:
        return render("", True)[:max_chars]

    start = 0 if not paged else offset
    remaining = total - start
    base_len = len(render("", False)) + (
        len(separator) if prefix and remaining > 0 else 0
    )
    window_len = min(remaining, max(0, max_chars - base_len))
    for _ in range(4):
        window = content[start : start + window_len]
        eof = start + len(window) >= total
        text = render(window, eof)
        overflow = len(text) - max_chars
        if overflow <= 0:
            return text
        window_len = max(0, window_len - overflow)
    window = content[start : start + window_len]
    eof = start + len(window) >= total
    return render(window, eof)[:max_chars]


def fit_content(
    content: str,
    max_chars: int,
    *,
    prefix: str = "",
    suffix: str = "",
    separator: str = "\n",
) -> str:
    """Fit ``content`` into ``max_chars``; a cut reports content chars delivered.

    The ``Size: X of Y (truncated)`` marker counts characters of ``content``
    (not of the rendered header/markers), so ``X`` can be passed as the
    ``offset`` of the next call. ``prefix``/``suffix`` stay outside that offset
    space; without a cut no marker is added.
    """
    return _windowed_output(
        content,
        max_chars,
        offset=0,
        paged=False,
        prefix=prefix,
        suffix=suffix,
        separator=separator,
    )


def fit_paged(
    content: str,
    max_chars: int,
    *,
    offset: int = 0,
    prefix: str = "",
    suffix: str = "",
    separator: str = "\n",
) -> str:
    """Return the ``offset`` window of ``content`` so the result fits ``max_chars``.

    ``offset`` is an absolute character index into ``content``, not into the
    rendered result: ``prefix`` (citation/TOC header) and ``suffix``
    (citations footer) are repeated on every page and stay outside the offset
    space. With ``offset > 0`` the output starts with ``Offset`` and
    ``Size``/``Total`` markers and reports ``EOF: true`` on the last window;
    there is deliberately no ``Next`` cursor — the caller continues by adding
    the delivered ``Size`` count to the current offset. An offset at or past
    the end returns an empty body with ``EOF: true``, not an error. With
    ``offset == 0`` it behaves like :func:`fit_content`.
    """
    offset = _requested_offset(offset)
    if offset <= 0:
        return fit_content(
            content, max_chars, prefix=prefix, suffix=suffix, separator=separator
        )
    return _windowed_output(
        content,
        max_chars,
        offset=offset,
        paged=True,
        prefix=prefix,
        suffix=suffix,
        separator=separator,
    )


class NormInfo(NamedTuple):
    """Display data for one norm, taken from the stored index."""

    abbr: str
    boe_id: str
    name: str
    updated: str
    url_html: str


def norm_info_from_row(row: sqlite3.Row) -> NormInfo:
    return NormInfo(
        abbr=row["abbr"],
        boe_id=row["id"],
        name=row["name"] or row["abbr"],
        updated=_iso_from_raw(row["fecha_actualizacion"]),
        url_html=row["url_html"],
    )


def norm_info_from_meta(meta: NormMeta) -> NormInfo:
    """Display data for a norm fetched on demand from the BOE API."""
    return NormInfo(
        abbr=meta.abbr or meta.boe_id,
        boe_id=meta.boe_id,
        name=meta.name or meta.title or meta.boe_id,
        updated=meta.updated_iso,
        url_html=meta.url_html,
    )


def _estimate_remote_norm_bytes(meta: NormMeta, blocks: list[Block]) -> int:
    """Conservative retained-size estimate for the memory-only remote cache."""
    total = 96
    for value in meta:
        if isinstance(value, str):
            total += len(value) + 49
    for block in blocks:
        total += 96
        for value in block:
            if isinstance(value, str):
                total += len(value) + 49
    return total


def clip_article_text(text: str, limit: int = ARTICLE_MAX_CHARS) -> str:
    """Clip one article to ``limit`` characters with a truthful Size marker."""
    if limit <= 0 or len(text) <= limit:
        return text
    total = len(text)
    deliver = max(0, limit - 40)
    for _ in range(4):
        prefix = text[:deliver]
        marker = f"\nSize: {len(prefix)} of {total} (truncated)"
        overflow = len(prefix) + len(marker) - limit
        if overflow <= 0:
            return prefix + marker
        deliver = max(0, deliver - overflow)
    return text[:limit]


def format_article_block(
    info: NormInfo,
    title: str,
    hierarchy: str,
    text: str,
    *,
    derogado: bool = False,
    upcoming: str = "",
    max_article_chars: int = ARTICLE_MAX_CHARS,
) -> str:
    """One hit: a compact header line followed by the (clipped) article text."""
    header = f"**{info.name} ({info.abbr}) · {title or 'precepto'}**"
    if hierarchy:
        header += f" ({hierarchy})"
    header += f" — vigente · act. {info.updated or 'desconocida'}"
    if derogado:
        header += " · [derogado]"
    if upcoming:
        header += f" · nueva versión desde {_iso_from_raw(upcoming)}"
    body = clip_article_text(text.strip(), max_article_chars)
    return f"{header}\n{body}" if body else header


def format_article_output(
    info: NormInfo,
    title: str,
    hierarchy: str,
    text: str,
    *,
    derogado: bool = False,
    upcoming: str = "",
    max_chars: Optional[int] = None,
    offset: int = 0,
) -> str:
    """Format one article; a positive ``offset`` paginates its full text."""
    offset = _requested_offset(offset)
    clean = (text or "").strip()
    header = format_article_block(
        info, title, hierarchy, "", derogado=derogado, upcoming=upcoming
    )
    budget = max_chars if max_chars is not None else MAX_OUTPUT_CHARS
    if offset > 0:
        return fit_paged(clean, budget, offset=offset, prefix=header)
    if not clean:
        return header
    return fit_content(clean, budget, prefix=header)


def _render_search_parts(
    sections: list[tuple[str, list[ArticleHit]]],
    infos: dict[str, NormInfo],
) -> Optional[tuple[str, str]]:
    """Build the search body and citations footer (None when nothing matched)."""
    seen: set[tuple[str, str]] = set()
    used: list[str] = []
    chunks: list[str] = []
    any_hit = False

    for label, hits in sections:
        fresh = [h for h in hits if (h.norm_id, h.block_id) not in seen]
        if label:
            chunks.append(f"Query: {label}")
        if not fresh:
            if label:
                chunks.append("No articles found.")
            continue
        any_hit = True
        for hit in fresh:
            key = (hit.norm_id, hit.block_id)
            seen.add(key)
            info = infos.get(hit.norm_id)
            if info is None:
                continue
            if hit.norm_id not in used:
                used.append(hit.norm_id)
            chunks.append(
                format_article_block(
                    info,
                    hit.title,
                    hit.hierarchy,
                    hit.text,
                    derogado=bool(hit.derogado),
                    upcoming=hit.upcoming,
                )
            )
        chunks.append("")

    if not any_hit:
        return None

    body = "\n".join(chunks).strip()
    footer = ""
    if used:
        sources = [
            f"{infos[nid].boe_id} · {infos[nid].url_html}"
            for nid in used
            if infos[nid].url_html
        ]
        if sources:
            footer = "---\n" + "\n".join(sources)
    return body, footer


def format_search_output(
    sections: list[tuple[str, list[ArticleHit]]],
    infos: dict[str, NormInfo],
    *,
    max_chars: Optional[int] = None,
    offset: int = 0,
) -> str:
    """Render one or more query sections with deduplicated hits and citations.

    With ``max_chars`` the citations footer is kept intact: the body is what
    gets trimmed and the ``Size`` marker reports the cut. A positive
    ``offset`` paginates the rendered body (footer kept on every page).
    """
    parts = _render_search_parts(sections, infos)
    if parts is None:
        return "No articles found in the searched legislation."
    body, footer = parts
    suffix = "\n" + footer if footer else ""
    offset = _requested_offset(offset)
    if offset > 0:
        return fit_paged(
            body,
            max_chars if max_chars is not None else MAX_OUTPUT_CHARS,
            offset=offset,
            suffix=suffix,
        )
    combined = body + suffix
    if max_chars is None:
        return combined
    return fit_content(body, max_chars, suffix=suffix)


# ──────────────────────────────────────────────
#  Norm / article / TOC lookups (local)
# ──────────────────────────────────────────────


def _norm_key(text: str) -> str:
    return re.sub(r"[\s_\-]", "", strip_accents(text or "")).lower()


def choose_listing_match(
    key: str, hits: list[ListingNorm]
) -> tuple[Optional[ListingNorm], list[ListingNorm]]:
    """Pick a norm from listing hits; return ``(match, candidates)``.

    Accepts a single result or one exact normalized title match; anything
    else is ambiguous and returns the candidates for the error message.
    """
    usable = [hit for hit in hits if hit.advertised_in_force]
    if not usable:
        return None, []
    wanted = _norm_key(key)
    exact = [hit for hit in usable if _norm_key(hit.title) == wanted]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, exact
    if len(usable) == 1:
        return usable[0], []
    return None, usable


def resolve_norm(conn: sqlite3.Connection, key: str) -> Optional[sqlite3.Row]:
    """Resolve an abbreviation, BOE id, display name or title to a norm row."""
    if not key:
        return None
    raw = key.strip()
    row = conn.execute("SELECT * FROM norms WHERE id = ?", (raw,)).fetchone()
    if row is not None:
        return row
    row = conn.execute("SELECT * FROM norms WHERE id = ?", (raw.upper(),)).fetchone()
    if row is not None:
        return row
    wanted = _norm_key(raw)
    for row in conn.execute("SELECT * FROM norms"):
        if (
            _norm_key(row["abbr"]) == wanted
            or _norm_key(row["name"]) == wanted
            or _norm_key(row["title"]) == wanted
        ):
            return row
    return None


_BOE_ID_RE = re.compile(r"^BOE-[A-Z]-\d{4}-\d+$", re.IGNORECASE)


_ARTICLE_RE = re.compile(r"^(?:art(?:iculo|\.)?\s*)?(\d+)(?:\s*(bis|ter|quater))?$")


def find_article_in_blocks(
    blocks: list[Block], article: str
) -> Optional[Block]:
    """Resolve an article number, block id or title within parsed blocks."""
    key = (article or "").strip()
    if not key:
        return None
    for block in blocks:
        if block.block_id == key:
            return block

    lowered = strip_accents(key.lower()).strip().rstrip(".")
    match = _ARTICLE_RE.match(lowered)
    if match:
        number, suffix = match.group(1), match.group(2)
        suffix_re = rf"(?:\s*{suffix})?" if suffix else ""
        pattern = re.compile(rf"^art(?:iculo|\.)?\s*{number}{suffix_re}\b")
        for block in blocks:
            if block.tipo != "precepto":
                continue
            title = strip_accents((block.title or "").lower()).strip()
            if pattern.match(title):
                return block
        return None
    for block in blocks:
        title = strip_accents((block.title or "").lower()).strip().rstrip(".")
        if title and title == lowered:
            return block
    return None


def _row_to_block(row: sqlite3.Row) -> Block:
    return Block(
        block_id=row["block_id"],
        tipo=row["tipo"],
        title=row["title"],
        hierarchy=row["hierarchy"],
        text=row["text"],
        derogado=row["derogado"],
        fecha_vigencia=row["fecha_vigencia"],
        upcoming=row["upcoming"],
    )


def find_article(
    conn: sqlite3.Connection, norm_id: str, article: str
) -> Optional[Block]:
    """Resolve an article number, block id or title within one norm."""
    key = (article or "").strip()
    if not key:
        return None
    row = conn.execute(
        "SELECT * FROM blocks WHERE norm_id = ? AND block_id = ?", (norm_id, key)
    ).fetchone()
    if row is not None:
        return _row_to_block(row)
    rows = conn.execute(
        "SELECT * FROM blocks WHERE norm_id = ? ORDER BY ord", (norm_id,)
    ).fetchall()
    return find_article_in_blocks([_row_to_block(row) for row in rows], article)


def unknown_article_error_message(
    name: str, abbr: str, samples: list[str], article: str
) -> str:
    sample_text = ", ".join(f'"{sample}"' for sample in samples if sample)
    hint = f" Examples: {sample_text}." if sample_text else ""
    return (
        f"Error: article '{article}' not found in {name or abbr} ({abbr}). "
        f"Use the identifier shown after \"·\" in boe_search or a block id."
        f"{hint} boe_get_toc does not list article titles."
    )


def unknown_article_error(
    conn: sqlite3.Connection, row: sqlite3.Row, article: str
) -> str:
    samples = conn.execute(
        "SELECT title FROM blocks WHERE norm_id = ? AND tipo = 'precepto' "
        "AND title IS NOT NULL AND title != '' ORDER BY ord LIMIT 3",
        (row["id"],),
    ).fetchall()
    return unknown_article_error_message(
        row["name"], row["abbr"], [sample["title"] for sample in samples], article
    )


def _toc_lines_from_rows(
    rows: list[tuple[str, str, str]]
) -> tuple[int, list[str]]:
    total_preceptos = sum(1 for tipo, _title, _hierarchy in rows if tipo == "precepto")
    groups: list[list[Any]] = []
    for tipo, title, hierarchy in rows:
        if tipo in ("encabezado", "cabecera"):
            label = hierarchy or title or ""
            groups.append([label, 0])
        elif tipo == "precepto":
            if not groups:
                groups.append(["", 0])
            groups[-1][1] += 1
    lines = [
        f"{label} — {count} preceptos" if label else f"{count} preceptos"
        for label, count in groups
        if count > 0
    ]
    return total_preceptos, lines


def build_toc_lines(
    conn: sqlite3.Connection, norm_id: str
) -> tuple[int, list[str]]:
    """Compact table of contents: headings with their precepto counts."""
    rows = [
        (row["tipo"] or "", row["title"] or "", row["hierarchy"] or "")
        for row in conn.execute(
            "SELECT tipo, title, hierarchy FROM blocks WHERE norm_id = ? ORDER BY ord",
            (norm_id,),
        )
    ]
    return _toc_lines_from_rows(rows)


def build_toc_lines_from_blocks(
    blocks: list[Block],
) -> tuple[int, list[str]]:
    """Compact table of contents for blocks fetched on demand."""
    return _toc_lines_from_rows(
        [(b.tipo or "", b.title or "", b.hierarchy or "") for b in blocks]
    )


def search_norms_rows(conn: sqlite3.Connection, query: str) -> list[sqlite3.Row]:
    """Local catalogue search over the indexed (in-force) norms."""
    rows = conn.execute(
        "SELECT * FROM norms WHERE vigente = 1 ORDER BY abbr"
    ).fetchall()
    tokens = tokenize(query)
    if not tokens:
        return list(rows)

    def field_tokens(row: sqlite3.Row) -> list[tuple[str, int]]:
        fields = [
            (row["abbr"], 4),
            (row["name"] or row["title"], 4),
            (row["title"], 3),
            (row["rango"] or "", 1),
        ]
        out: list[tuple[str, int]] = []
        for text, weight in fields:
            out.extend((tok, weight) for tok in tokenize(text))
        return out

    scored: list[tuple[float, sqlite3.Row]] = []
    for row in rows:
        fields = field_tokens(row)
        score = 0.0
        for token in tokens:
            prefix = len(token) >= 4
            best = 0
            for vocab, weight in fields:
                if vocab == token or (prefix and vocab.startswith(token)):
                    best = max(best, weight)
            score += best
        if score > 0:
            scored.append((score, row))
    scored.sort(key=lambda item: (-item[0], item[1]["abbr"]))
    return [row for _, row in scored]


# ──────────────────────────────────────────────
#  Index state helpers
# ──────────────────────────────────────────────




def _user_valve(__user__: Any, name: str) -> Any:
    """Read one UserValve value from the Open WebUI ``__user__`` payload."""
    if not __user__:
        return None
    if isinstance(__user__, dict):
        valves = __user__.get("valves")
        if valves is None:
            return __user__.get(name)
    else:
        valves = getattr(__user__, "valves", None)
    if valves is None:
        return None
    if isinstance(valves, dict):
        return valves.get(name)
    return getattr(valves, name, None)


def _collect_queries(query: Any, queries: Any) -> Optional[list[str]]:
    terms: list[str] = []
    if isinstance(queries, str):
        queries = [queries]
    for item in [query, *(queries or [])]:
        if not isinstance(item, str):
            continue
        cleaned = " ".join(item.split())
        if cleaned and cleaned not in terms:
            terms.append(cleaned)
    if not terms:
        return None
    return terms[:MAX_QUERIES]


