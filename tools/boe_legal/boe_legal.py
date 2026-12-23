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
    except sqlite3.OperationalError:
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
