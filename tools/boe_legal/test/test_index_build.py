"""Deployment build and refresh orchestration against a mocked BOE API (offline)."""

import asyncio
from datetime import date

import httpx
import pytest

import boe_legal
import build_index as deploy
from helpers import FakeBOE, build_index as build_fixture

TODAY = date(2026, 12, 23)


def run(handler, coro_factory):
    async def runner():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await coro_factory(client)

    return asyncio.run(runner())


def _mock_transport(monkeypatch, fake):
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )


def test_deployment_build_indexes_all_25_norms(tmp_path, monkeypatch):
    fake = FakeBOE()
    _mock_transport(monkeypatch, fake)
    dest = tmp_path / "cache"
    summary = deploy.build(dest)
    assert summary["built"] == 25
    assert summary["indexed"] == 25
    assert summary["not_in_force"] == 0
    assert len(fake.requests) == 25  # one bundled request per norm
    assert sorted(p.name for p in dest.iterdir()) == ["boe_index.db", "boe_synonyms.json"]
    conn = boe_legal._connect(dest / "boe_index.db")
    try:
        assert conn.execute("SELECT count(*) FROM norms WHERE vigente = 1").fetchone()[0] == 25
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 25 * 4
        hits = list(conn.execute(
            "SELECT block_id FROM articles_fts WHERE articles_fts MATCH 'mayoria' LIMIT 1"
        ))
        assert len(hits) == 1
    finally:
        conn.close()


def test_build_skips_norms_not_in_force(tmp_path, monkeypatch):
    fake = FakeBOE()
    fake.not_in_force.add("BOE-A-1889-4763")  # CC
    _mock_transport(monkeypatch, fake)
    summary = deploy.build(tmp_path)
    assert summary["indexed"] == 24
    assert summary["not_in_force"] == 1
    conn = boe_legal._connect(tmp_path / "boe_index.db")
    try:
        assert conn.execute("SELECT vigente FROM norms WHERE id = ?", ("BOE-A-1889-4763",)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM blocks WHERE norm_id = ?", ("BOE-A-1889-4763",)).fetchone()[0] == 0
    finally:
        conn.close()


def test_build_failure_leaves_no_database(tmp_path, monkeypatch):
    fake = FakeBOE()
    fake.fail_bundle.add("BOE-A-1889-4763")
    _mock_transport(monkeypatch, fake)
    with pytest.raises(boe_legal.BOEError):
        deploy.build(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_refresh_unchanged_only_checks_metadata(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_fixture(tmp_path, monkeypatch, fake)
    fake.requests.clear()
    summary = run(fake, lambda client: boe_legal.refresh_index_data(
        tmp_path / "boe_index.db", client, today=TODAY))
    assert summary["checked"] == 25
    assert summary["updated"] == 0
    assert summary["dropped"] == 0
    assert summary["unchanged"] == 25
    assert all(u.endswith("/metadatos") for u in fake.requests)


def test_refresh_reindexes_changed_and_drops_derogated(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_fixture(tmp_path, monkeypatch, fake)
    fake.requests.clear()
    fake.updates["BOE-A-1889-4763"] = "20261201T000000Z"  # CC changed
    fake.not_in_force.add("BOE-A-1995-25444")  # CP no longer in force
    summary = run(fake, lambda client: boe_legal.refresh_index_data(
        tmp_path / "boe_index.db", client, today=TODAY))
    assert summary["updated"] == 1
    assert summary["dropped"] == 1
    texto_requests = [u for u in fake.requests if u.endswith("/texto")]
    assert texto_requests == [boe_legal.texto_url("BOE-A-1889-4763")]
    conn = boe_legal._connect(tmp_path / "boe_index.db")
    try:
        assert conn.execute("SELECT count(*) FROM blocks WHERE norm_id = ?", ("BOE-A-1995-25444",)).fetchone()[0] == 0
        assert conn.execute("SELECT vigente FROM norms WHERE id = ?", ("BOE-A-1995-25444",)).fetchone()[0] == 0
        assert conn.execute("SELECT fecha_actualizacion FROM norms WHERE id = ?", ("BOE-A-1889-4763",)).fetchone()[0] == "20261201T000000Z"
    finally:
        conn.close()


def test_refresh_records_metadata_errors(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_fixture(tmp_path, monkeypatch, fake)
    fake.fail_status.add("BOE-A-1885-6627")
    summary = run(fake, lambda client: boe_legal.refresh_index_data(
        tmp_path / "boe_index.db", client, today=TODAY))
    assert summary["updated"] == 0
    assert len(summary["errors"]) == 1
    assert summary["unchanged"] == 24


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
    build_fixture(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()
    out = asyncio.run(tools.boe_refresh_index())
    assert out.startswith("Checked 25 norms, 0 updated, 0 dropped, 25 unchanged.")
    out2 = asyncio.run(tools.boe_refresh_index())
    assert out2.startswith("Checked 25 norms, 0 updated, 0 dropped, 25 unchanged.")


def test_refresh_index_errors_when_the_index_was_not_built(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200)

    db = tmp_path / "boe_index.db"
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: db)
    _mock_transport(monkeypatch, handler)
    out = asyncio.run(boe_legal.Tools().boe_refresh_index())
    assert out.startswith("Error: BOE index not found")
    assert "build_index.py" in out
    assert calls == []


def test_tool_lookups_error_when_the_index_was_not_built(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200)

    db = tmp_path / "boe_index.db"
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: db)
    _mock_transport(monkeypatch, handler)
    tools = boe_legal.Tools()
    for out in (
        asyncio.run(tools.boe_search("edad")),
        asyncio.run(tools.boe_get_article("CC", "1")),
        asyncio.run(tools.boe_get_toc("CC")),
        asyncio.run(tools.boe_search_norms("penal")),
    ):
        assert out.startswith("Error: BOE index not found")
        assert "build_index.py" in out
    assert calls == []


def test_tool_does_not_recheck_the_corpus_on_every_call(tmp_path, monkeypatch):
    """The database is presumed consistent: no corpus check on the hot path."""
    fake = FakeBOE()
    build_fixture(tmp_path, monkeypatch, fake)
    db = tmp_path / "boe_index.db"
    conn = boe_legal._connect(db)
    try:
        conn.execute("DELETE FROM norms WHERE id = 'BOE-A-1889-4763'")
        conn.commit()
    finally:
        conn.close()
    out = asyncio.run(boe_legal.Tools().boe_search("mayoria de edad"))
    assert not out.startswith("Error:")
    assert "vigente · act." in out  # remaining norms still answer
