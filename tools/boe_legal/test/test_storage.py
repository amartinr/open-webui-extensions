"""SQLite index layer: schema, replace, FTS5 and its fallback (offline)."""

import os

import boe_legal


def _meta(estado="3", agotada="N", updated="20261104T091715Z"):
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<response>
  <status><code>200</code><text>ok</text></status>
  <data><metadatos>
    <fecha_actualizacion>{updated}</fecha_actualizacion>
    <identificador>BOE-A-1889-4763</identificador>
    <rango codigo="1340">Real Decreto</rango>
    <titulo>Codigo Civil.</titulo>
    <estatus_derogacion>N</estatus_derogacion>
    <estatus_anulacion>N</estatus_anulacion>
    <vigencia_agotada>{agotada}</vigencia_agotada>
    <estado_consolidacion codigo="{estado}">x</estado_consolidacion>
    <url_eli>https://www.boe.es/eli/es/rd/1889/07/24/(1)</url_eli>
    <url_html_consolidada>https://www.boe.es/buscar/act.php?id=BOE-A-1889-4763</url_html_consolidada>
  </metadatos></data>
</response>""".encode()
    return boe_legal.parse_metadatos(xml, "CC")


def _blocks():
    return [
        boe_legal.Block("tpreliminar", "encabezado", "TITULO PRELIMINAR", "TITULO PRELIMINAR", "", 0, "", ""),
        boe_legal.Block(
            "a1", "precepto", "Art 1", "TITULO PRELIMINAR",
            "La mayoria de edad se alcanza a los dieciocho anos.", 0, "19740729", "",
        ),
        boe_legal.Block(
            "a2", "precepto", "Art 2", "TITULO PRELIMINAR",
            "El arrendamiento de cosas.", 0, "19740729", "",
        ),
    ]


def test_init_index_and_flags(tmp_path):
    path = tmp_path / "boe_index.db"
    conn = boe_legal._connect(path)
    try:
        boe_legal.init_index(conn)
        assert boe_legal.index_ready(conn) is True
        assert boe_legal.uses_fts5(conn) is True
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "delete"
    finally:
        conn.close()
    assert sorted(os.listdir(tmp_path)) == ["boe_index.db"]


def test_replace_norm_inserts_blocks_and_fts(tmp_path):
    conn = boe_legal._connect(tmp_path / "boe_index.db")
    try:
        boe_legal.init_index(conn)
        boe_legal.replace_norm(conn, _meta(), _blocks(), use_fts5=True)
        rows = list(conn.execute(
            "SELECT b.block_id FROM articles_fts f JOIN blocks b ON b.rid = f.rowid "
            "WHERE articles_fts MATCH 'mayoria' ORDER BY bm25(articles_fts)"
        ))
        assert [r["block_id"] for r in rows] == ["a1"]
        # headings are stored but not indexed
        hits = list(conn.execute(
            "SELECT block_id FROM articles_fts WHERE articles_fts MATCH 'preliminar'"
        ))
        assert hits == []
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 3
    finally:
        conn.close()


def test_replace_norm_is_idempotent_and_drops_old_fts_rows(tmp_path):
    conn = boe_legal._connect(tmp_path / "boe_index.db")
    try:
        boe_legal.init_index(conn)
        boe_legal.replace_norm(conn, _meta(), _blocks(), use_fts5=True)
        boe_legal.replace_norm(conn, _meta(updated="20261201T000000Z"), _blocks(), use_fts5=True)
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 3
        hits = list(conn.execute(
            "SELECT block_id FROM articles_fts WHERE articles_fts MATCH 'mayoria'"
        ))
        assert len(hits) == 1
        conn.execute("INSERT INTO articles_fts(articles_fts) VALUES('integrity-check')")
        # a norm that is no longer in force loses its blocks
        boe_legal.replace_norm(conn, _meta(agotada="S"), [], use_fts5=True)
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 0
        hits = list(conn.execute(
            "SELECT block_id FROM articles_fts WHERE articles_fts MATCH 'mayoria'"
        ))
        assert hits == []
        conn.execute("INSERT INTO articles_fts(articles_fts) VALUES('integrity-check')")
    finally:
        conn.close()


def test_fallback_without_fts5(tmp_path):
    conn = boe_legal._connect(tmp_path / "boe_index.db")
    try:
        boe_legal.init_index(conn, use_fts5=False)
        assert boe_legal.uses_fts5(conn) is False
        boe_legal.replace_norm(conn, _meta(), _blocks(), use_fts5=False)
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 3
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "articles_fts" not in tables
    finally:
        conn.close()


def test_reset_index_drops_everything(tmp_path):
    conn = boe_legal._connect(tmp_path / "boe_index.db")
    try:
        boe_legal.init_index(conn)
        boe_legal.replace_norm(conn, _meta(), _blocks(), use_fts5=True)
        boe_legal.reset_index(conn)
        assert boe_legal.get_meta(conn) == {}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == set()
    finally:
        conn.close()
