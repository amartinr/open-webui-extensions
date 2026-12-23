"""
title: BOE Legal
id: boe_legal
author: A. Martin
author_url: https://github.com/amartinr
git_url: https://github.com/amartinr/open-webui-extensions.git
description: Answers questions about Spanish basic legislation in force using the consolidated legislation published by the AEBOE. Returns the text of the relevant article (not the whole law) with its citation, and one call can resolve several queries at once.
required_open_webui_version: 0.9.0
requirements: httpx
version: 0.0.1
licence: MIT
"""

import asyncio
import io
import logging
import os
import re
import sqlite3
import unicodedata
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
DEFAULT_TIMEOUT_MS = 15000
DEFAULT_REFRESH_TTL_HOURS = 0  # 0 = refresh only when explicitly asked

# Bounded concurrency for the BOE metadata checks (etiquette, DESIGN §2.3).
METADATA_CONCURRENCY = 4

USER_AGENT = (
    "open-webui-boe-legal/0.0.1 "
    "(+https://github.com/amartinr/open-webui-extensions)"
)

INDEX_FILENAME = "boe_index.db"
SCHEMA_VERSION = "1"


class Norm(NamedTuple):
    """A norm of the corpus: abbreviation + BOE consolidated-legislation id."""

    abbr: str
    boe_id: str


# The 25 norms of the corpus (DESIGN §3) — all verified live as in force and
# consolidated (vigencia_agotada=N, derogacion=N, anulacion=N, estado=3).
CORPUS: tuple[Norm, ...] = (
    Norm("CE", "BOE-A-1978-31229"),
    Norm("LO3/2007", "BOE-A-2007-6115"),
    Norm("LO1/2004", "BOE-A-2004-21760"),
    Norm("L15/2022", "BOE-A-2022-11589"),
    Norm("LOPDGDD", "BOE-A-2018-16673"),
    Norm("LO4/2000", "BOE-A-2000-544"),
    Norm("CC", "BOE-A-1889-4763"),
    Norm("LAU", "BOE-A-1994-26003"),
    Norm("LPH", "BOE-A-1960-10906"),
    Norm("TRLPI", "BOE-A-1996-8930"),
    Norm("TRLGDCU", "BOE-A-2007-20555"),
    Norm("CP", "BOE-A-1995-25444"),
    Norm("CCom", "BOE-A-1885-6627"),
    Norm("LSC", "BOE-A-2010-10544"),
    Norm("TRLC", "BOE-A-2020-4859"),
    Norm("LPAC", "BOE-A-2015-10565"),
    Norm("LRJSP", "BOE-A-2015-10566"),
    Norm("LCSP", "BOE-A-2017-12902"),
    Norm("LRBRL", "BOE-A-1985-5392"),
    Norm("LGT", "BOE-A-2003-23186"),
    Norm("ET", "BOE-A-2015-11430"),
    Norm("LGSS", "BOE-A-2015-11724"),
    Norm("LPRL", "BOE-A-1995-24292"),
    Norm("LETA", "BOE-A-2007-13409"),
    Norm("LSSI", "BOE-A-2002-13758"),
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
        verbose: Optional[bool] = Field(None, description=_DESC_VERBOSE)

    def __init__(self):
        self.valves = self.Valves()
        # Serialises explicit refresh / cold start calls inside this process
        # (single-flight): two concurrent calls do one metadata pass, not two.
        self._index_lock = asyncio.Lock()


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
