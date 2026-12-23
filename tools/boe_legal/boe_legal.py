"""
title: BOE Legal
id: boe_legal
author: A. Martin
author_url: https://github.com/amartinr
git_url: https://github.com/amartinr/open-webui-extensions.git
description: Answers questions about Spanish basic legislation in force using the consolidated legislation published by the AEBOE. Returns the text of the relevant article (not the whole law) with its citation, and one call can resolve several queries at once.
required_open_webui_version: 0.9.0
requirements: httpx
version: 1.0.0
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

try:  # POSIX advisory locks (Open WebUI runs on Linux)
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple, Optional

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

# After a failed or partial index build, do not hit the BOE again for this long
# (an agent retry loop must not turn into a request storm).
BUILD_RETRY_SECONDS = 600
# How long a call waits for another process that is building the index.
INDEX_WAIT_SECONDS = 30

USER_AGENT = (
    "open-webui-boe-legal/1.0.0 "
    "(+https://github.com/amartinr/open-webui-extensions)"
)

INDEX_FILENAME = "boe_index.db"
SCHEMA_VERSION = "1"


class Norm(NamedTuple):
    """A norm of the corpus: abbreviation, BOE id and short display name."""

    abbr: str
    boe_id: str
    name: str


# The 25 norms of the corpus (DESIGN §3) — all verified live as in force and
# consolidated (vigencia_agotada=N, derogacion=N, anulacion=N, estado=3).
CORPUS: tuple[Norm, ...] = (
    Norm("CE", "BOE-A-1978-31229", "Constitución Española"),
    Norm("LO3/2007", "BOE-A-2007-6115", "LO 3/2007, igualdad"),
    Norm("LO1/2004", "BOE-A-2004-21760", "LO 1/2004, violencia de género"),
    Norm("L15/2022", "BOE-A-2022-11589", "Ley 15/2022, igualdad de trato"),
    Norm("LOPDGDD", "BOE-A-2018-16673", "LO 3/2018, protección de datos"),
    Norm("LO4/2000", "BOE-A-2000-544", "LO 4/2000, extranjería"),
    Norm("CC", "BOE-A-1889-4763", "Código Civil"),
    Norm("LAU", "BOE-A-1994-26003", "Ley de Arrendamientos Urbanos"),
    Norm("LPH", "BOE-A-1960-10906", "Ley de Propiedad Horizontal"),
    Norm("TRLPI", "BOE-A-1996-8930", "Ley de Propiedad Intelectual"),
    Norm("TRLGDCU", "BOE-A-2007-20555", "Defensa de Consumidores y Usuarios"),
    Norm("CP", "BOE-A-1995-25444", "Código Penal"),
    Norm("CCom", "BOE-A-1885-6627", "Código de Comercio"),
    Norm("LSC", "BOE-A-2010-10544", "Ley de Sociedades de Capital"),
    Norm("TRLC", "BOE-A-2020-4859", "Ley Concursal"),
    Norm("LPAC", "BOE-A-2015-10565", "LPAC 39/2015"),
    Norm("LRJSP", "BOE-A-2015-10566", "LRJSP 40/2015"),
    Norm("LCSP", "BOE-A-2017-12902", "LCSP 9/2017"),
    Norm("LRBRL", "BOE-A-1985-5392", "Ley de Bases del Régimen Local"),
    Norm("LGT", "BOE-A-2003-23186", "Ley General Tributaria"),
    Norm("ET", "BOE-A-2015-11430", "Estatuto de los Trabajadores"),
    Norm("LGSS", "BOE-A-2015-11724", "Ley General de la Seguridad Social"),
    Norm("LPRL", "BOE-A-1995-24292", "Ley de Prevención de Riesgos Laborales"),
    Norm("LETA", "BOE-A-2007-13409", "Estatuto del trabajo autónomo"),
    Norm("LSSI", "BOE-A-2002-13758", "Ley LSSI 34/2002"),
)

CORPUS_BY_ID = {norm.boe_id: norm for norm in CORPUS}
CORPUS_BY_ABBR = {norm.abbr: norm for norm in CORPUS}


# ──────────────────────────────────────────────
#  Valves
# ──────────────────────────────────────────────

_DESC_MAX_CHARS = "Maximum characters returned by a lookup (hard-capped at 32,768)."
_DESC_REFRESH_TTL = (
    "Hours before the index checks BOE metadata again on a call. "
    "0 = only check when refresh_index() is called."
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

    # ── index lifecycle ────────────────────────────────────────────────

    async def _ensure(self, tool_id: Optional[str] = None) -> Path:
        """Make sure the index is usable: cold start, reconcile or TTL refresh.

        Warm calls do no network I/O. A failed build is remembered for
        ``BUILD_RETRY_SECONDS``: within that window the call fails fast (or
        serves a partial index) instead of retrying the BOE.
        """
        db_path = _db_path(tool_id)
        ttl = self.valves.refresh_ttl_hours
        snapshot = index_snapshot(db_path)
        ttl_expired = metadata_check_expired(db_path, ttl) if snapshot["ready"] else False
        if snapshot["ready"] and snapshot["complete"] and not ttl_expired:
            return db_path
        if snapshot["backoff"] and not snapshot["complete"] and not ttl_expired:
            if snapshot["usable"]:
                return db_path
            raise _backoff_error(snapshot)
        async with self._index_lock:
            snapshot = index_snapshot(db_path)
            ttl_expired = (
                metadata_check_expired(db_path, ttl) if snapshot["ready"] else False
            )
            need_ensure = not (snapshot["ready"] and snapshot["complete"])
            if not need_ensure and not ttl_expired:
                return db_path
            if need_ensure and snapshot["backoff"] and not ttl_expired:
                if snapshot["usable"]:
                    return db_path
                raise _backoff_error(snapshot)
            async with _http_client(self.valves.timeout_ms) as client:
                if need_ensure:
                    await ensure_index(db_path, client)
                elif ttl_expired:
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

    def _index_status_message(self, tool_id: Any, default: str) -> str:
        """Progress line: warn when the first index build is running."""
        snapshot = index_snapshot(_db_path(tool_id))
        if snapshot["ready"] and snapshot["complete"]:
            return default
        return "Building the BOE index (first run, may take a few seconds)…"

    def _budget(self, max_chars: Any, __user__: Any) -> int:
        return resolve_max_chars(
            max_chars, _user_valve(__user__, "max_chars"), self.valves.max_chars
        )

    async def refresh_index(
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
                async with _http_client(self.valves.timeout_ms) as client:
                    cold = not index_is_ready(db_path) or not corpus_in_sync(db_path)
                    ensured = await ensure_index(db_path, client, force=True)
                    if cold:
                        summary = {
                            "checked": len(CORPUS), "updated": 0, "dropped": 0,
                            "unchanged": len(CORPUS),
                            "errors": list(ensured.get("errors", [])),
                        }
                    else:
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

    async def search(
        self,
        query: Optional[str] = None,
        queries: Optional[list[str]] = None,
        normas: Optional[list[str]] = None,
        limit: int = DEFAULT_LIMIT,
        max_chars: Optional[int] = None,
        __event_emitter__: Any = None,
        __user__: Any = None,
        __id__: Any = None,
    ) -> str:
        """Search Spanish legislation in force and return the matching articles with their text.

        :param query: A legal question or keywords, in Spanish.
        :param queries: Several queries to resolve in one call; hits are deduplicated.
        :param normas: Optional norm abbreviations to restrict the search (e.g. ["CC", "CP"]).
        :param limit: Maximum articles returned per query (1-10, default 3).
        :param max_chars: Maximum characters in the result (capped at 32768).
        """
        try:
            terms = _collect_queries(query, queries)
            if terms is None:
                return "Error: provide 'query' or a non-empty 'queries' list."
            norm_ids, filter_error = _resolve_norms_filter(normas)
            if filter_error:
                return filter_error
            try:
                lim = int(limit)
            except (TypeError, ValueError):
                lim = DEFAULT_LIMIT
            lim = max(1, min(lim, MAX_LIMIT))
            budget = self._budget(max_chars, __user__)
            verbose = self._verbose_enabled()
            await self._emit_status(
                __event_emitter__,
                self._index_status_message(__id__, "Searching the BOE index…"),
                verbose=verbose,
            )
            db_path = await self._ensure(__id__)
            conn = _connect(db_path)
            try:
                infos = {
                    row["id"]: norm_info_from_row(row)
                    for row in conn.execute("SELECT * FROM norms")
                }
                sections: list[tuple[str, list[ArticleHit]]] = []
                for term in terms:
                    hits = search_articles(conn, term, norm_ids=norm_ids, limit=lim)
                    sections.append((term if len(terms) > 1 else "", hits))
            finally:
                conn.close()
            await self._emit_status(
                __event_emitter__, "Search complete", verbose=verbose, done=True
            )
            return format_search_output(sections, infos, max_chars=budget)
        except Exception as exc:  # never raise to the model
            logger.exception("boe_legal search failed")
            await self._emit_status(
                __event_emitter__, "Search failed", verbose=verbose, done=True
            )
            return f"Error: {exc}"

    async def get_article(
        self,
        norma: str,
        articulo: str,
        max_chars: Optional[int] = None,
        __event_emitter__: Any = None,
        __user__: Any = None,
        __id__: Any = None,
    ) -> str:
        """Return the full text of one article of a norm in force.

        :param norma: Norm abbreviation (e.g. "CE", "CC", "CP") or BOE id.
        :param articulo: Article number ("12"), block id ("a12") or provision title.
        :param max_chars: Maximum characters in the result (capped at 32768).
        """
        try:
            norm = resolve_norm(norma)
            if norm is None:
                return (
                    f"Error: unknown norm '{norma}'. "
                    f"Valid abbreviations: {valid_abbreviations()}."
                )
            budget = self._budget(max_chars, __user__)
            verbose = self._verbose_enabled()
            await self._emit_status(
                __event_emitter__,
                self._index_status_message(__id__, f"Looking up {norm.name}…"),
                verbose=verbose,
            )
            db_path = await self._ensure(__id__)
            conn = _connect(db_path)
            try:
                row = get_norm(conn, norm.boe_id)
                if row is None:
                    return f"Error: {norm.name} ({norm.abbr}) is not in the index."
                if not row["vigente"]:
                    return f"Error: {norm.name} ({norm.abbr}) is no longer in force."
                block = find_article(conn, norm.boe_id, articulo)
                if block is None:
                    return (
                        f"Error: article '{articulo}' not found in {norm.name} "
                        f"({norm.abbr}). Use get_toc or search."
                    )
                info = norm_info_from_row(row)
                out = format_article_block(
                    info,
                    block["title"],
                    block["hierarchy"],
                    block["text"],
                    derogado=bool(block["derogado"]),
                    upcoming=block["upcoming"],
                )
            finally:
                conn.close()
            await self._emit_status(
                __event_emitter__, "Lookup complete", verbose=verbose, done=True
            )
            return fit_output(out, budget)
        except Exception as exc:
            logger.exception("boe_legal get_article failed")
            await self._emit_status(
                __event_emitter__, "Lookup failed", verbose=verbose, done=True
            )
            return f"Error: {exc}"

    async def get_toc(
        self,
        norma: str,
        max_chars: Optional[int] = None,
        __event_emitter__: Any = None,
        __user__: Any = None,
        __id__: Any = None,
    ) -> str:
        """Return the table of contents of a norm in force: headings with their article counts.

        :param norma: Norm abbreviation (e.g. "CC") or BOE id.
        :param max_chars: Maximum characters in the result (capped at 32768).
        """
        try:
            norm = resolve_norm(norma)
            if norm is None:
                return (
                    f"Error: unknown norm '{norma}'. "
                    f"Valid abbreviations: {valid_abbreviations()}."
                )
            budget = self._budget(max_chars, __user__)
            db_path = await self._ensure(__id__)
            conn = _connect(db_path)
            try:
                row = get_norm(conn, norm.boe_id)
                if row is None:
                    return f"Error: {norm.name} ({norm.abbr}) is not in the index."
                if not row["vigente"]:
                    return f"Error: {norm.name} ({norm.abbr}) is no longer in force."
                total, lines = build_toc_lines(conn, norm.boe_id)
                info = norm_info_from_row(row)
            finally:
                conn.close()
            header = (
                f"**{info.name} ({info.abbr})** — {total} preceptos · vigente"
                f" · act. {info.updated or 'desconocida'}"
            )
            return fit_output(header + "\n\n" + "\n".join(lines), budget)
        except Exception as exc:
            logger.exception("boe_legal get_toc failed")
            return f"Error: {exc}"

    async def search_norms(
        self,
        query: str = "",
        __event_emitter__: Any = None,
        __user__: Any = None,
        __id__: Any = None,
    ) -> str:
        """List the norms in the index, or find which ones deal with a topic.

        :param query: Topic or keywords (e.g. "despido", "consumo"); empty lists all norms.
        """
        try:
            budget = self._budget(None, __user__)
            db_path = await self._ensure(__id__)
            conn = _connect(db_path)
            try:
                rows = search_norms_rows(conn, query or "")
                lines = []
                for row in rows:
                    info = norm_info_from_row(row)
                    rango = row["rango"] or "norma"
                    lines.append(
                        f"**{info.name} ({info.abbr})** — {rango}"
                        f" · {info.boe_id} · act. {info.updated or 'desconocida'}"
                    )
            finally:
                conn.close()
            if not lines:
                return "No norms matched that topic."
            header = (
                f"Norms in force ({len(lines)}):" if not (query or "").strip()
                else f"Norms matching '{query}':"
            )
            return fit_output(header + "\n" + "\n".join(lines), budget)
        except Exception as exc:
            logger.exception("boe_legal search_norms failed")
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


def _elem_text(elem: Optional[ET.Element], path: str) -> str:
    if elem is None:
        return ""
    node = elem.find(path)
    return (node.text or "").strip() if node is not None and node.text else ""


def parse_metadatos(xml_bytes: bytes, abbr: str) -> NormMeta:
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


# ──────────────────────────────────────────────
#  SQLite index
# ──────────────────────────────────────────────

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS norms (
    id                  TEXT PRIMARY KEY,
    abbr                TEXT NOT NULL,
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
        _delete_norm_rows(conn, meta.boe_id, use_fts5)
        conn.execute(
            "INSERT OR REPLACE INTO norms"
            "(id, abbr, title, rango, fecha_actualizacion, url_eli, url_html, vigente) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                meta.boe_id,
                meta.abbr,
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


def get_norm(conn: sqlite3.Connection, norm_id: str) -> Optional[sqlite3.Row]:
    row = conn.execute("SELECT * FROM norms WHERE id = ?", (norm_id,)).fetchone()
    return row


# ──────────────────────────────────────────────
#  BOE HTTP client
# ──────────────────────────────────────────────


def _http_client(timeout_ms: int) -> httpx.AsyncClient:
    """One short-lived XML client (closed by ``async with`` at the call site)."""
    return httpx.AsyncClient(
        headers={"Accept": "application/xml", "User-Agent": USER_AGENT},
        timeout=httpx.Timeout(timeout_ms / 1000.0),
        follow_redirects=True,
    )


def metadatos_url(boe_id: str) -> str:
    return f"{BOE_API_BASE}/id/{boe_id}/metadatos"


def texto_url(boe_id: str) -> str:
    return f"{BOE_API_BASE}/id/{boe_id}/texto"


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
    client: httpx.AsyncClient, norm: Norm, *, sem: asyncio.Semaphore
) -> tuple[Norm, NormMeta]:
    async with sem:
        raw = await _get_xml(client, metadatos_url(norm.boe_id))
    return norm, parse_metadatos(raw, norm.abbr)


async def fetch_texto(
    client: httpx.AsyncClient,
    norm: Norm,
    *,
    sem: asyncio.Semaphore,
    today: Optional[date] = None,
) -> tuple[Norm, list[Block]]:
    async with sem:
        raw = await _get_xml(client, texto_url(norm.boe_id))
    return norm, parse_texto(raw, today=today)


async def fetch_norm_bundle(
    client: httpx.AsyncClient,
    norm: Norm,
    *,
    sem: asyncio.Semaphore,
    today: Optional[date] = None,
) -> tuple[NormMeta, list[Block]]:
    """One request per norm: ``/id/{id}`` carries metadatos and texto together."""
    async with sem:
        raw = await _get_xml(client, bundle_url(norm.boe_id))
    meta = parse_metadatos(raw, norm.abbr)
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


def _safe_ready(conn: sqlite3.Connection) -> bool:
    try:
        return index_ready(conn)
    except sqlite3.Error:
        return False


def _parse_iso_utc(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _seconds_since(value: Optional[str]) -> Optional[float]:
    then = _parse_iso_utc(value)
    if then is None:
        return None
    return (datetime.now(timezone.utc) - then).total_seconds()


def index_snapshot(db_path: Path) -> dict[str, Any]:
    """Read-only view of the index state (drives the no-network hot path)."""
    snapshot: dict[str, Any] = {
        "exists": db_path.exists(),
        "ready": False,
        "usable": False,
        "complete": False,
        "backoff": False,
        "retry_after": 0,
    }
    if not snapshot["exists"]:
        return snapshot
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return snapshot
    try:
        meta = get_meta(conn)
        if meta.get("schema_version") != SCHEMA_VERSION or "fts5" not in meta:
            return snapshot
        stored = load_norms(conn)
        snapshot["ready"] = True
        snapshot["usable"] = any(bool(row["vigente"]) for row in stored.values())
        snapshot["complete"] = (
            meta.get("build_state") == "complete"
            and set(stored) == set(CORPUS_BY_ID)
            and all(stored[n.boe_id]["abbr"] == n.abbr for n in CORPUS)
        )
        partial_build = meta.get("build_state") != "complete"
        since = _seconds_since(meta.get("last_build_attempt_at"))
        if partial_build and since is not None and since < BUILD_RETRY_SECONDS:
            snapshot["backoff"] = True
            snapshot["retry_after"] = max(1, int(BUILD_RETRY_SECONDS - since))
        return snapshot
    except sqlite3.Error:
        return snapshot
    finally:
        conn.close()


def _backoff_error(snapshot: dict[str, Any]) -> BOEError:
    minutes = max(1, snapshot.get("retry_after", 0) // 60)
    return BOEError(
        "the BOE index is unavailable after a failed build; "
        f"try again in about {minutes} min (or call refresh_index())"
    )


def _corpus_complete(stored: dict[str, sqlite3.Row]) -> bool:
    return set(stored) == set(CORPUS_BY_ID) and all(
        stored[norm.boe_id]["abbr"] == norm.abbr for norm in CORPUS
    )


async def _full_build(
    conn: sqlite3.Connection, client: httpx.AsyncClient, *, today: Optional[date] = None
) -> dict[str, Any]:
    """Cold start: one bundled request per norm, tolerant of single failures."""
    use_fts5 = uses_fts5(conn)
    sem = asyncio.Semaphore(METADATA_CONCURRENCY)
    results = list(
        await asyncio.gather(
            *(fetch_norm_bundle(client, n, sem=sem, today=today) for n in CORPUS),
            return_exceptions=True,
        )
    )
    indexed = 0
    failures: list[str] = []
    for norm, item in zip(CORPUS, results):
        if isinstance(item, Exception):
            failures.append(f"{norm.abbr}: {item}")
            continue
        meta, blocks = item
        replace_norm(conn, meta, blocks, use_fts5=use_fts5)
        if meta.in_force:
            indexed += 1
    now = _now_iso()
    set_meta(conn, "last_build_attempt_at", now)
    set_meta(conn, "last_metadata_check_at", now)
    if indexed == 0:
        # Nothing could be indexed: leave a clean, empty schema (no law text)
        # that records the failed attempt so the backoff prevents a storm.
        reset_index(conn)
        init_index(conn, use_fts5=use_fts5)
        set_meta(conn, "build_state", "partial")
        set_meta(conn, "last_build_attempt_at", now)
        set_meta(conn, "last_metadata_check_at", now)
        return {
            "built": 0, "indexed": 0, "not_in_force": 0, "updated": 0,
            "dropped": 0, "checked": len(CORPUS), "errors": failures,
            "state": "partial",
        }
    set_meta(conn, "build_state", "complete" if not failures else "partial")
    return {
        "built": len(CORPUS) - len(failures),
        "indexed": indexed,
        "not_in_force": len(CORPUS) - len(failures) - indexed,
        "updated": 0,
        "dropped": 0,
        "checked": len(CORPUS),
        "errors": failures,
        "state": "complete" if not failures else "partial",
    }


async def _reconcile_corpus(
    conn: sqlite3.Connection, client: httpx.AsyncClient, *, today: Optional[date] = None
) -> dict[str, Any]:
    """Align the stored norms with CORPUS: drop removed, build missing."""
    use_fts5 = uses_fts5(conn)
    stored = load_norms(conn)
    removed = [nid for nid in stored if nid not in CORPUS_BY_ID]
    for norm_id in removed:
        with conn:
            _delete_norm_rows(conn, norm_id, use_fts5)
            conn.execute("DELETE FROM norms WHERE id = ?", (norm_id,))
    missing = [
        norm
        for norm in CORPUS
        if norm.boe_id not in stored or stored[norm.boe_id]["abbr"] != norm.abbr
    ]
    summary: dict[str, Any] = {
        "built": 0, "updated": 0, "dropped": 0, "checked": 0, "errors": [],
    }
    if not missing:
        set_meta(conn, "build_state", "complete")
        return summary
    sem = asyncio.Semaphore(METADATA_CONCURRENCY)
    results = list(
        await asyncio.gather(
            *(fetch_norm_bundle(client, n, sem=sem, today=today) for n in missing),
            return_exceptions=True,
        )
    )
    failures: list[str] = []
    for norm, item in zip(missing, results):
        if isinstance(item, Exception):
            failures.append(f"{norm.abbr}: {item}")
            continue
        meta, blocks = item
        replace_norm(conn, meta, blocks, use_fts5=use_fts5)
        summary["built"] += 1
    summary["errors"] = failures
    stored = load_norms(conn)
    set_meta(conn, "last_build_attempt_at", _now_iso())
    set_meta(conn, "build_state", "complete" if _corpus_complete(stored) else "partial")
    return summary


def _try_flock(handle) -> bool:
    if fcntl is None:
        return True
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(handle) -> None:
    if fcntl is not None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


async def _wait_for_other_process(db_path: Path) -> dict[str, Any]:
    """Another process holds the build lock: wait for it to finish."""
    deadline = time.monotonic() + INDEX_WAIT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        snapshot = index_snapshot(db_path)
        if snapshot["complete"]:
            return {
                "built": 0, "updated": 0, "dropped": 0, "checked": 0,
                "errors": [], "skipped": "other-process",
            }
        if snapshot["backoff"]:
            if snapshot["usable"]:
                return {
                    "built": 0, "updated": 0, "dropped": 0, "checked": 0,
                    "errors": [], "skipped": "other-process-partial",
                }
            raise _backoff_error(snapshot)
    snapshot = index_snapshot(db_path)
    if snapshot["usable"]:
        return {
            "built": 0, "updated": 0, "dropped": 0, "checked": 0,
            "errors": [], "skipped": "other-process-timeout",
        }
    raise BOEError("the BOE index is being built right now; try again shortly")


async def ensure_index(
    db_path: Path,
    client: httpx.AsyncClient,
    *,
    today: Optional[date] = None,
    force: bool = False,
) -> dict[str, Any]:
    """Make sure the index exists and matches CORPUS.

    Cold start builds inline (one bundled request per norm, tolerant of single
    failures). A failed attempt leaves only an empty schema plus a backoff
    marker so an agent retry loop cannot storm the BOE. A corrupt or stale DB
    file is replaced from scratch. With a valid DB this only reconciles the
    corpus list and never touches the network when the corpus is unchanged.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot = index_snapshot(db_path)
    if not force and snapshot["backoff"] and not snapshot["complete"]:
        if snapshot["usable"]:
            return {
                "built": 0, "updated": 0, "dropped": 0, "checked": 0,
                "errors": [], "skipped": "backoff",
            }
        raise _backoff_error(snapshot)

    fresh = not db_path.exists()
    # Advisory lock on the DB file itself (no extra lock file on disk).
    lock_handle = open(db_path, "a+")
    locked = _try_flock(lock_handle)
    try:
        if not locked:
            return await _wait_for_other_process(db_path)
        try:
            conn = _connect(db_path)
        except sqlite3.DatabaseError:
            # Corrupt file: PRAGMAs fail before any schema check can run.
            _remove_db_files(db_path)
            fresh = True
            conn = _connect(db_path)
        try:
            if not _safe_ready(conn):
                if not fresh:
                    conn.close()
                    _remove_db_files(db_path)
                    fresh = True
                    conn = _connect(db_path)
                reset_index(conn)
                init_index(conn)
                summary = await _full_build(conn, client, today=today)
                if summary["indexed"] > 0:
                    load_synonyms(db_path.parent)
                if summary["indexed"] == 0:
                    raise BOEError(
                        "could not build the BOE index: "
                        + (summary["errors"][0] if summary["errors"] else "no norms")
                    )
                return summary
            return await _reconcile_corpus(conn, client, today=today)
        except BOEError:
            raise
        except Exception:
            if fresh:
                _remove_db_files(db_path)
            raise
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    finally:
        if locked:
            _unlock(lock_handle)
        lock_handle.close()


async def refresh_index_data(
    db_path: Path, client: httpx.AsyncClient, *, today: Optional[date] = None
) -> dict[str, Any]:
    """Check metadata for every corpus norm and re-index only what changed."""
    conn = _connect(db_path)
    try:
        if not index_ready(conn):
            raise BOEError("index is not initialised")
        use_fts5 = uses_fts5(conn)
        stored = load_norms(conn)
        sem = asyncio.Semaphore(METADATA_CONCURRENCY)
        results = await asyncio.gather(
            *(fetch_metadatos(client, n, sem=sem) for n in CORPUS),
            return_exceptions=True,
        )
        summary: dict[str, Any] = {
            "checked": len(CORPUS), "updated": 0, "dropped": 0,
            "unchanged": 0, "errors": [],
        }
        for item in results:
            if isinstance(item, Exception):
                summary["errors"].append(str(item))
                continue
            norm, meta = item
            row = stored.get(norm.boe_id)
            changed = (
                row is None
                or row["fecha_actualizacion"] != meta.fecha_actualizacion
                or bool(row["vigente"]) != meta.in_force
            )
            if not changed:
                summary["unchanged"] += 1
                continue
            if meta.in_force:
                _, blocks = await fetch_texto(client, norm, sem=sem, today=today)
                replace_norm(conn, meta, blocks, use_fts5=use_fts5)
                summary["updated"] += 1
            else:
                was_in_force = bool(row is not None and row["vigente"])
                replace_norm(conn, meta, [], use_fts5=use_fts5)
                if was_in_force:
                    summary["dropped"] += 1
        set_meta(conn, "last_metadata_check_at", _now_iso())
        stored_after = load_norms(conn)
        set_meta(
            conn,
            "build_state",
            "complete" if _corpus_complete(stored_after) else "partial",
        )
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
    if not rows:
        return []

    n_docs = len(rows)
    doc_text: list[dict[str, int]] = []
    doc_len: list[int] = []
    doc_freq: dict[str, int] = {}
    for row in rows:
        text_counts: dict[str, int] = {}
        for tok in tokenize(row["text"]):
            text_counts[tok] = text_counts.get(tok, 0) + 1
        title_tokens = set(tokenize(row["title"]))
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
    relaxed_groups = (
        expand_query_groups(relaxed, load_synonyms(_conn_db_dir(conn)))
        if relaxed
        else []
    )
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
                relaxed_groups, f"{rows[idx]['title']} {rows[idx]['text']}"
            )
            relaxed_hits.append((coverage, score, idx))

    strict.sort(key=lambda item: (-item[0], rows[item[1]]["norm_id"], rows[item[1]]["ord"]))
    relaxed_hits.sort(
        key=lambda item: (-item[0], -item[1], rows[item[2]]["norm_id"], rows[item[2]]["ord"])
    )
    ordered = strict + [(score, idx) for _, score, idx in relaxed_hits]

    hits: list[ArticleHit] = []
    for score, idx in ordered[:limit]:
        row = rows[idx]
        hits.append(
            ArticleHit(
                norm_id=row["norm_id"],
                block_id=row["block_id"],
                title=row["title"],
                hierarchy=row["hierarchy"],
                text=row["text"],
                derogado=row["derogado"],
                upcoming=row["upcoming"],
                score=score,
            )
        )
    return hits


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


class NormInfo(NamedTuple):
    """Display data for one norm, taken from the stored index."""

    abbr: str
    boe_id: str
    name: str
    updated: str
    url_html: str


def norm_info_from_row(row: sqlite3.Row) -> NormInfo:
    norm = CORPUS_BY_ID.get(row["id"])
    return NormInfo(
        abbr=norm.abbr if norm else row["abbr"],
        boe_id=row["id"],
        name=norm.name if norm else row["title"],
        updated=_iso_from_raw(row["fecha_actualizacion"]),
        url_html=row["url_html"],
    )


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


def format_search_output(
    sections: list[tuple[str, list[ArticleHit]]],
    infos: dict[str, NormInfo],
    *,
    max_chars: Optional[int] = None,
) -> str:
    """Render one or more query sections with deduplicated hits and citations.

    With ``max_chars`` the citations footer is kept intact: the body is what
    gets trimmed and the ``Size`` marker reports the cut.
    """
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
        return "No articles found in the indexed legislation."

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
    combined = body + ("\n" + footer if footer else "")
    if max_chars is None:
        return combined
    return fit_output(combined, max_chars, keep_tail=len(footer))


# ──────────────────────────────────────────────
#  Norm / article / TOC lookups (local)
# ──────────────────────────────────────────────


def _norm_key(text: str) -> str:
    return re.sub(r"[\s_\-]", "", strip_accents(text or "")).lower()


def resolve_norm(key: str) -> Optional[Norm]:
    """Resolve an abbreviation, BOE id or display name to a corpus norm."""
    if not key:
        return None
    raw = key.strip()
    if raw in CORPUS_BY_ID:
        return CORPUS_BY_ID[raw]
    if raw.upper() in CORPUS_BY_ID:
        return CORPUS_BY_ID[raw.upper()]
    wanted = _norm_key(raw)
    for norm in CORPUS:
        if _norm_key(norm.abbr) == wanted or _norm_key(norm.name) == wanted:
            return norm
    return None


def valid_abbreviations() -> str:
    return ", ".join(norm.abbr for norm in CORPUS)


_ARTICLE_RE = re.compile(r"^(?:art(?:iculo|\.)?\s*)?(\d+)(?:\s*(bis|ter|quater))?$")


def find_article(
    conn: sqlite3.Connection, norm_id: str, articulo: str
) -> Optional[sqlite3.Row]:
    """Resolve an article number, block id or title within one norm."""
    key = (articulo or "").strip()
    if not key:
        return None
    row = conn.execute(
        "SELECT * FROM blocks WHERE norm_id = ? AND block_id = ?", (norm_id, key)
    ).fetchone()
    if row is not None:
        return row

    lowered = strip_accents(key.lower()).strip().rstrip(".")
    match = _ARTICLE_RE.match(lowered)
    rows = conn.execute(
        "SELECT * FROM blocks WHERE norm_id = ? ORDER BY ord", (norm_id,)
    ).fetchall()
    if match:
        number, suffix = match.group(1), match.group(2)
        suffix_re = rf"(?:\s*{suffix})?" if suffix else ""
        pattern = re.compile(rf"^art(?:iculo|\.)?\s*{number}{suffix_re}\b")
        for row in rows:
            if row["tipo"] != "precepto":
                continue
            title = strip_accents((row["title"] or "").lower()).strip()
            if pattern.match(title):
                return row
        return None
    for row in rows:
        title = strip_accents((row["title"] or "").lower()).strip().rstrip(".")
        if title and title == lowered:
            return row
    return None


def build_toc_lines(
    conn: sqlite3.Connection, norm_id: str
) -> tuple[int, list[str]]:
    """Compact table of contents: headings with their precepto counts."""
    rows = conn.execute(
        "SELECT tipo, title, hierarchy FROM blocks WHERE norm_id = ? ORDER BY ord",
        (norm_id,),
    ).fetchall()
    total_preceptos = sum(1 for row in rows if row["tipo"] == "precepto")
    groups: list[list[Any]] = []
    for row in rows:
        if row["tipo"] in ("encabezado", "cabecera"):
            label = row["hierarchy"] or row["title"] or ""
            groups.append([label, 0])
        elif row["tipo"] == "precepto":
            if not groups:
                groups.append(["", 0])
            groups[-1][1] += 1
    lines = [
        f"{label} — {count} preceptos" if label else f"{count} preceptos"
        for label, count in groups
        if count > 0
    ]
    return total_preceptos, lines


def search_norms_rows(conn: sqlite3.Connection, query: str) -> list[sqlite3.Row]:
    """Local catalogue search over the indexed (in-force) norms."""
    rows = conn.execute(
        "SELECT * FROM norms WHERE vigente = 1 ORDER BY abbr"
    ).fetchall()
    tokens = tokenize(query)
    if not tokens:
        return list(rows)

    def field_tokens(row: sqlite3.Row) -> list[tuple[str, int]]:
        norm = CORPUS_BY_ID.get(row["id"])
        fields = [
            (row["abbr"], 4),
            (norm.name if norm else row["title"], 4),
            (row["title"], 3),
            (row["rango"], 1),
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


def index_is_ready(db_path: Path) -> bool:
    """True when the DB exists and has the current schema."""
    if not db_path.exists():
        return False
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return False
    try:
        return index_ready(conn)
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def corpus_in_sync(db_path: Path) -> bool:
    """True when the stored norm list matches CORPUS (abbr and id)."""
    if not db_path.exists():
        return False
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return False
    try:
        stored = load_norms(conn)
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    if set(stored) != set(CORPUS_BY_ID):
        return False
    return all(stored[n.boe_id]["abbr"] == n.abbr for n in CORPUS)


# ──────────────────────────────────────────────
#  User valves and query-argument helpers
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


def _resolve_norms_filter(normas: Any) -> tuple[Optional[list[str]], Optional[str]]:
    if normas is None:
        return None, None
    if isinstance(normas, str):
        normas = [normas]
    ids: list[str] = []
    for item in normas:
        norm = resolve_norm(str(item))
        if norm is None:
            return None, (
                f"Error: unknown norm '{item}'. "
                f"Valid abbreviations: {valid_abbreviations()}."
            )
        if norm.boe_id not in ids:
            ids.append(norm.boe_id)
    return (ids or None), None
