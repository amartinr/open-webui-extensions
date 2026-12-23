"""Index build and refresh orchestration against a mocked BOE API (offline)."""

import asyncio
from datetime import date

import httpx
import pytest

import boe_legal

TODAY = date(2026, 12, 23)


def meta_xml(boe_id, updated="20261104T091715Z", estado="3", agotada="N", derog="N"):
    return f"""<?xml version="1.0" encoding="utf-8"?>
<response>
  <status><code>200</code><text>ok</text></status>
  <data><metadatos>
    <fecha_actualizacion>{updated}</fecha_actualizacion>
    <identificador>{boe_id}</identificador>
    <rango codigo="1300">Ley</rango>
    <titulo>Norma {boe_id}</titulo>
    <estatus_derogacion>{derog}</estatus_derogacion>
    <estatus_anulacion>N</estatus_anulacion>
    <vigencia_agotada>{agotada}</vigencia_agotada>
    <estado_consolidacion codigo="{estado}">x</estado_consolidacion>
    <url_eli>https://www.boe.es/eli/x</url_eli>
    <url_html_consolidada>https://www.boe.es/buscar/act.php?id={boe_id}</url_html_consolidada>
  </metadatos></data>
</response>""".encode()


TEXTO_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<response><status><code>200</code><text>ok</text></status><data><texto>
  <bloque id="ci" tipo="encabezado" titulo="CAPITULO I"/>
  <bloque id="a1" tipo="precepto" titulo="Articulo 1">
    <version fecha_vigencia="20000101"><p>Contenido del articulo primero.</p></version>
  </bloque>
  <bloque id="a2" tipo="precepto" titulo="Articulo 2">
    <version fecha_vigencia="20000101"><p>Contenido del articulo segundo.</p></version>
  </bloque>
</texto></data></response>"""


class FakeBOE:
    """Configurable BOE API stand-in with a request log."""

    def __init__(self):
        self.requests: list[str] = []
        self.updates: dict[str, str] = {}
        self.not_in_force: set[str] = set()
        self.fail_text: set[str] = set()
        self.fail_status: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        parts = url.split("/id/", 1)[1].split("/")
        boe_id = parts[0]
        if boe_id in self.fail_status:
            return httpx.Response(503, text="unavailable")
        if len(parts) == 1:  # bundle: /id/{boe_id}
            if boe_id in self.fail_text:
                return httpx.Response(500, text="boom")
            body = meta_xml(
                boe_id,
                updated=self.updates.get(boe_id, "20261104T091715Z"),
                agotada="S" if boe_id in self.not_in_force else "N",
                derog="S" if boe_id in self.not_in_force else "N",
            )
            texto = TEXTO_XML.split(b"<texto>", 1)[1].split(b"</texto>", 1)[0]
            bundled = body.replace(
                b"</metadatos></data>",
                b"</metadatos><texto>" + texto + b"</texto></data>",
            )
            return httpx.Response(200, content=bundled)
        if url.endswith("/metadatos"):
            derog = boe_id in self.not_in_force
            return httpx.Response(
                200,
                content=meta_xml(
                    boe_id,
                    updated=self.updates.get(boe_id, "20261104T091715Z"),
                    agotada="S" if derog else "N",
                    derog="S" if derog else "N",
                ),
            )
        if url.endswith("/texto"):
            if boe_id in self.fail_text:
                return httpx.Response(500, text="boom")
            return httpx.Response(200, content=TEXTO_XML)
        return httpx.Response(404)


def run(handler, coro_factory):
    async def runner():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await coro_factory(client)

    return asyncio.run(runner())


def test_cold_build_indexes_all_25_norms(tmp_path):
    fake = FakeBOE()
    db = tmp_path / "boe_index.db"
    summary = run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    assert summary["built"] == 25
    assert summary["indexed"] == 25
    assert summary["not_in_force"] == 0
    assert len(fake.requests) == 25  # one bundled request per norm

    conn = boe_legal._connect(db)
    try:
        assert conn.execute("SELECT count(*) FROM norms WHERE vigente = 1").fetchone()[0] == 25
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 75  # 3 per norm
        hits = list(conn.execute(
            "SELECT block_id FROM articles_fts WHERE articles_fts MATCH 'contenido' LIMIT 1"
        ))
        assert len(hits) == 1
    finally:
        conn.close()


def test_warm_ensure_does_not_touch_the_network(tmp_path):
    fake = FakeBOE()
    db = tmp_path / "boe_index.db"
    run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    fake.requests.clear()
    summary = run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    assert fake.requests == []
    assert summary["built"] == 0


def test_norm_not_in_force_is_stored_without_blocks(tmp_path):
    fake = FakeBOE()
    fake.not_in_force.add("BOE-A-1889-4763")  # CC
    db = tmp_path / "boe_index.db"
    summary = run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    assert summary["indexed"] == 24
    assert summary["not_in_force"] == 1
    assert len(fake.requests) == 25  # one bundled request per norm
    conn = boe_legal._connect(db)
    try:
        assert conn.execute("SELECT vigente FROM norms WHERE id = ?", ("BOE-A-1889-4763",)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM blocks WHERE norm_id = ?", ("BOE-A-1889-4763",)).fetchone()[0] == 0
    finally:
        conn.close()


def test_refresh_unchanged_only_checks_metadata(tmp_path):
    fake = FakeBOE()
    db = tmp_path / "boe_index.db"
    run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    fake.requests.clear()
    summary = run(fake, lambda client: boe_legal.refresh_index_data(db, client, today=TODAY))
    assert summary["checked"] == 25
    assert summary["updated"] == 0
    assert summary["dropped"] == 0
    assert summary["unchanged"] == 25
    assert all(u.endswith("/metadatos") for u in fake.requests)


def test_refresh_reindexes_changed_and_drops_derogated(tmp_path):
    fake = FakeBOE()
    db = tmp_path / "boe_index.db"
    run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    fake.requests.clear()
    fake.updates["BOE-A-1889-4763"] = "20261201T000000Z"  # CC changed
    fake.not_in_force.add("BOE-A-1995-25444")  # CP no longer in force
    summary = run(fake, lambda client: boe_legal.refresh_index_data(db, client, today=TODAY))
    assert summary["updated"] == 1
    assert summary["dropped"] == 1
    texto_requests = [u for u in fake.requests if u.endswith("/texto")]
    assert texto_requests == [boe_legal.texto_url("BOE-A-1889-4763")]
    conn = boe_legal._connect(db)
    try:
        assert conn.execute("SELECT count(*) FROM blocks WHERE norm_id = ?", ("BOE-A-1995-25444",)).fetchone()[0] == 0
        assert conn.execute("SELECT vigente FROM norms WHERE id = ?", ("BOE-A-1995-25444",)).fetchone()[0] == 0
        assert conn.execute("SELECT fecha_actualizacion FROM norms WHERE id = ?", ("BOE-A-1889-4763",)).fetchone()[0] == "20261201T000000Z"
    finally:
        conn.close()


def test_refresh_records_metadata_errors(tmp_path):
    fake = FakeBOE()
    db = tmp_path / "boe_index.db"
    run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    fake.fail_status.add("BOE-A-1885-6627")
    summary = run(fake, lambda client: boe_legal.refresh_index_data(db, client, today=TODAY))
    assert summary["updated"] == 0
    assert len(summary["errors"]) == 1
    assert summary["unchanged"] == 24


def test_partial_cold_start_indexes_what_it_could(tmp_path):
    fake = FakeBOE()
    fake.fail_text.add("BOE-A-1889-4763")  # the bundle for CC fails
    db = tmp_path / "boe_index.db"
    summary = run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    assert summary["indexed"] == 24
    assert summary["state"] == "partial"
    assert len(summary["errors"]) == 1
    conn = boe_legal._connect(db)
    try:
        assert boe_legal.get_meta(conn)["build_state"] == "partial"
        assert conn.execute("SELECT count(*) FROM norms").fetchone()[0] == 24
    finally:
        conn.close()
    # next ensure within the backoff window does not touch the network
    fake.requests.clear()
    skipped = run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    assert skipped.get("skipped") == "backoff"
    assert fake.requests == []


def test_total_cold_start_failure_records_backoff_and_no_law_data(tmp_path):
    fake = FakeBOE()
    fake.fail_status.add(next(iter(boe_legal.CORPUS_BY_ID)))  # not enough: fail all
    class AllFail(FakeBOE):
        def __call__(self, request):
            self.requests.append(str(request.url))
            return httpx.Response(503)
    fake = AllFail()
    db = tmp_path / "boe_index.db"
    with pytest.raises(boe_legal.BOEError):
        run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    # an empty schema remains (no law text) recording the failed attempt
    assert db.exists()
    conn = boe_legal._connect(db)
    try:
        assert conn.execute("SELECT count(*) FROM norms").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 0
        assert boe_legal.get_meta(conn)["build_state"] == "partial"
    finally:
        conn.close()
    assert not (tmp_path / "boe_synonyms.json").exists()
    # a retry inside the backoff window fails fast without touching the BOE
    fake.requests.clear()
    with pytest.raises(boe_legal.BOEError) as excinfo:
        run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    assert "try again in about" in str(excinfo.value)
    assert fake.requests == []


def test_corpus_reconciliation_drops_removed_norms(tmp_path):
    fake = FakeBOE()
    db = tmp_path / "boe_index.db"
    run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    conn = boe_legal._connect(db)
    try:
        conn.execute(
            "INSERT INTO norms(id, abbr, title, rango, fecha_actualizacion, url_eli, url_html, vigente) "
            "VALUES ('BOE-A-1999-1', 'OLD', 'Old', '', '', '', '', 1)"
        )
        conn.commit()
    finally:
        conn.close()
    fake.requests.clear()
    run(fake, lambda client: boe_legal.ensure_index(db, client, today=TODAY))
    conn = boe_legal._connect(db)
    try:
        assert conn.execute("SELECT count(*) FROM norms").fetchone()[0] == 25
        assert conn.execute("SELECT count(*) FROM norms WHERE id = 'BOE-A-1999-1'").fetchone()[0] == 0
    finally:
        conn.close()


def test_ttl_expiry(tmp_path):
    db = tmp_path / "boe_index.db"
    assert boe_legal.metadata_check_expired(db, 0) is False
    assert boe_legal.metadata_check_expired(db, 12) is True  # missing db
    conn = boe_legal._connect(db)
    try:
        boe_legal.init_index(conn)
        boe_legal.set_meta(conn, "last_metadata_check_at", boe_legal._now_iso())
    finally:
        conn.close()
    assert boe_legal.metadata_check_expired(db, 12) is False
    conn = boe_legal._connect(db)
    try:
        boe_legal.set_meta(conn, "last_metadata_check_at", "2020-01-01T00:00:00Z")
    finally:
        conn.close()
    assert boe_legal.metadata_check_expired(db, 12) is True


def test_refresh_index_tool_method_returns_summary(tmp_path, monkeypatch):
    fake = FakeBOE()
    monkeypatch.setattr(boe_legal, "_http_client", lambda timeout_ms: httpx.AsyncClient(
        transport=httpx.MockTransport(fake)
    ))
    tools = boe_legal.Tools()
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: tmp_path / "boe_index.db")
    out = asyncio.run(tools.refresh_index())
    assert out.startswith("Checked 25 norms, 0 updated, 0 dropped, 25 unchanged.")
    out2 = asyncio.run(tools.refresh_index())
    assert out2.startswith("Checked 25 norms, 0 updated, 0 dropped, 25 unchanged.")
