"""
title: BOE Legal
id: boe_legal
author: A. Martin
author_url: https://github.com/amartinr
git_url: https://github.com/amartinr/open-webui-extensions.git
description: Answers questions about Spanish basic legislation in force using the consolidated legislation published by the AEBOE. Returns the text of the relevant article (not the whole law) with its citation, and one call can resolve several queries at once.
required_open_webui_version: 0.9.0
requirements: httpx
version: 0.1.0
licence: MIT
"""

import asyncio
import io
import logging
import math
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
    "open-webui-boe-legal/0.1.0 "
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
        verbose: Optional[bool] = Field(None, description=_DESC_VERBOSE)

    def __init__(self):
        self.valves = self.Valves()
        # Serialises explicit refresh / cold start calls inside this process
        # (single-flight): two concurrent calls do one metadata pass, not two.
        self._index_lock = asyncio.Lock()

    # ── index lifecycle ────────────────────────────────────────────────

    async def _ensure(self, tool_id: Optional[str] = None) -> dict[str, Any]:
        """Cold start / corpus reconciliation / optional TTL refresh."""
        db_path = _db_path(tool_id)
        async with self._index_lock:
            async with _http_client(self.valves.timeout_ms) as client:
                summary = await ensure_index(db_path, client)
                if metadata_check_expired(db_path, self.valves.refresh_ttl_hours):
                    refreshed = await refresh_index_data(db_path, client)
                    summary["ttl_refresh"] = refreshed
            return summary

    async def refresh_index(
        self, __event_emitter__: Any = None, __user__: Any = None, __id__: Any = None
    ) -> str:
        """Check the BOE metadata for every norm of the corpus and update the local index.

        Re-indexes only the norms whose consolidation date changed and removes
        any norm that is no longer in force. Returns a one-line summary. Use
        this only when the question demands strict currency; normal lookups
        read the local index and never touch the network.
        """
        del __event_emitter__, __user__  # injected by Open WebUI, unused here
        db_path = _db_path(__id__)
        try:
            async with self._index_lock:
                async with _http_client(self.valves.timeout_ms) as client:
                    await ensure_index(db_path, client)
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
        return line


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


# ──────────────────────────────────────────────
#  Index orchestration (cold start, reconcile, refresh)
# ──────────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _full_build(
    conn: sqlite3.Connection, client: httpx.AsyncClient, *, today: Optional[date] = None
) -> dict[str, Any]:
    """Cold start: metadata for all norms, text for those in force."""
    use_fts5 = uses_fts5(conn)
    sem = asyncio.Semaphore(METADATA_CONCURRENCY)
    metas = list(await asyncio.gather(*(fetch_metadatos(client, n, sem=sem) for n in CORPUS)))
    in_force = [n for n, m in metas if m.in_force]
    textos: dict[str, list[Block]] = {}
    if in_force:
        fetched = await asyncio.gather(
            *(fetch_texto(client, n, sem=sem, today=today) for n in in_force)
        )
        textos = {norm.boe_id: blocks for norm, blocks in fetched}
    for norm, meta in metas:
        replace_norm(conn, meta, textos.get(norm.boe_id, []), use_fts5=use_fts5)
    set_meta(conn, "last_metadata_check_at", _now_iso())
    return {
        "built": len(metas),
        "indexed": len(in_force),
        "not_in_force": len(metas) - len(in_force),
        "updated": 0,
        "dropped": 0,
        "checked": len(metas),
        "errors": [],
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
    missing = [norm for norm in CORPUS if norm.boe_id not in stored or stored[norm.boe_id]["abbr"] != norm.abbr]
    summary: dict[str, Any] = {
        "built": 0, "updated": 0, "dropped": 0, "checked": 0, "errors": [],
    }
    if missing:
        sem = asyncio.Semaphore(METADATA_CONCURRENCY)
        metas = list(await asyncio.gather(*(fetch_metadatos(client, n, sem=sem) for n in missing)))
        in_force = [n for n, m in metas if m.in_force]
        textos: dict[str, list[Block]] = {}
        if in_force:
            fetched = await asyncio.gather(
                *(fetch_texto(client, n, sem=sem, today=today) for n in in_force)
            )
            textos = {norm.boe_id: blocks for norm, blocks in fetched}
        for norm, meta in metas:
            replace_norm(conn, meta, textos.get(norm.boe_id, []), use_fts5=use_fts5)
        summary["built"] = len(missing)
    return summary


async def ensure_index(
    db_path: Path, client: httpx.AsyncClient, *, today: Optional[date] = None
) -> dict[str, Any]:
    """Make sure the index exists and matches CORPUS.

    Cold start (no valid DB) builds inline and removes the file if it fails,
    so no partial database is ever left behind. With a valid DB this only
    reconciles the corpus list and never touches the network when the corpus
    is unchanged.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not db_path.exists()
    conn = _connect(db_path)
    try:
        if fresh or not index_ready(conn):
            reset_index(conn)
            init_index(conn)
            return await _full_build(conn, client, today=today)
        return await _reconcile_corpus(conn, client, today=today)
    except Exception:
        conn.close()
        if fresh:
            for suffix in ("", "-journal", "-wal", "-shm"):
                candidate = Path(str(db_path) + suffix)
                if candidate.exists():
                    candidate.unlink()
        raise
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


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
        return summary
    finally:
        conn.close()


def metadata_check_expired(db_path: Path, ttl_hours: int) -> bool:
    """True when the TTL valve asks for a metadata check on this call."""
    if ttl_hours <= 0:
        return False
    if not db_path.exists():
        return True
    conn = _connect(db_path)
    try:
        last = get_meta(conn).get("last_metadata_check_at")
    finally:
        conn.close()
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


def build_match_expression(tokens: list[str]) -> str:
    """FTS5 MATCH expression: implicit AND, prefix on tokens of 4+ chars."""
    parts = [f"{tok}*" if len(tok) >= 4 else tok for tok in tokens]
    return " ".join(parts)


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
    tokens: list[str],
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
    rows = conn.execute(sql, [build_match_expression(tokens), *params, limit]).fetchall()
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
    query_terms: list[tuple[list[str], float]] = []
    for token in tokens:
        prefix = len(token) >= 4
        matched = [
            vocab for vocab in doc_freq
            if vocab == token or (prefix and vocab.startswith(token))
        ]
        if not matched:
            # FTS5 evaluates space-separated terms as AND: an unmatched term
            # yields no results. Mirror that here.
            return []
        df = sum(doc_freq[vocab] for vocab in matched)
        idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
        query_terms.append((matched, idf))

    scored: list[tuple[float, int]] = []
    for idx, counts in enumerate(doc_text):
        score = 0.0
        matched_all = True
        for matched, idf in query_terms:
            tf = sum(counts.get(vocab, 0) for vocab in matched)
            if not tf:
                matched_all = False
                break
            denom = tf + k1 * (1.0 - b + b * doc_len[idx] / avg_len)
            score += idf * (tf * (k1 + 1.0) / denom)
        if matched_all and score > 0:
            scored.append((score, idx))
    scored.sort(key=lambda item: (-item[0], rows[item[1]]["norm_id"], rows[item[1]]["ord"]))

    hits: list[ArticleHit] = []
    for score, idx in scored[:limit]:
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
    """Search the index and return up to ``limit`` article hits for ``query``."""
    tokens = tokenize(query)
    if not tokens:
        return []
    if use_fts5 is None:
        use_fts5 = uses_fts5(conn)
    if use_fts5:
        return _search_fts(conn, tokens, norm_ids, limit)
    return _search_bm25(conn, tokens, norm_ids, limit)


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


def fit_output(text: str, max_chars: int) -> str:
    """Trim ``text`` so the whole result (marker included) fits ``max_chars``.

    When the content is cut, a leading ``Size: X of Y (truncated)`` marker
    states the delivered and total character counts. The marker is
    informational only: no retry hint is ever added.
    """
    if max_chars <= 0:
        max_chars = MAX_OUTPUT_CHARS
    if len(text) <= max_chars:
        return text
    total = len(text)
    deliver = max(0, max_chars - 60)
    for _ in range(4):
        prefix = text[:deliver]
        marker = f"Size: {len(prefix)} of {total} (truncated)\n"
        overflow = len(prefix) + len(marker) - max_chars
        if overflow <= 0:
            return marker + prefix
        deliver = max(0, deliver - overflow)
    return (f"Size: 0 of {total} (truncated)\n")[:max_chars]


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


def format_article_block(
    info: NormInfo,
    title: str,
    hierarchy: str,
    text: str,
    *,
    derogado: bool = False,
    upcoming: str = "",
) -> str:
    """One hit: a compact header line followed by the article text."""
    header = f"**{info.name} ({info.abbr}) · {title or 'precepto'}**"
    if hierarchy:
        header += f" ({hierarchy})"
    header += f" — vigente · act. {info.updated or 'desconocida'}"
    if derogado:
        header += " · [derogado]"
    if upcoming:
        header += f" · nueva versión desde {_iso_from_raw(upcoming)}"
    body = text.strip()
    return f"{header}\n{body}" if body else header


def format_search_output(
    sections: list[tuple[str, list[ArticleHit]]],
    infos: dict[str, NormInfo],
) -> str:
    """Render one or more query sections with deduplicated hits and citations."""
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
    if used:
        sources = [
            f"{infos[nid].boe_id} · {infos[nid].url_html}"
            for nid in used
            if infos[nid].url_html
        ]
        if sources:
            chunks.append("---")
            chunks.extend(sources)
    return "\n".join(chunks).strip()
