"""Deployment helper: pre-building the index outside the agent flow."""

import httpx

import boe_legal
import build_index
from helpers import FakeBOE


def test_build_writes_database_and_synonyms(tmp_path, monkeypatch):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "cache" / "tools" / "boe_legal"
    summary = build_index.build(dest)
    assert summary["indexed"] == 25
    assert sorted(p.name for p in dest.iterdir()) == [
        "boe_index.db", "boe_synonyms.json",
    ]
    conn = boe_legal._connect(dest / "boe_index.db")
    try:
        assert conn.execute("SELECT count(*) FROM norms WHERE vigente = 1").fetchone()[0] == 25
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 25 * 4
    finally:
        conn.close()
    # running it again rebuilds the database from scratch
    fake.requests.clear()
    summary2 = build_index.build(dest)
    assert summary2["built"] == 25
    assert len(fake.requests) == 25


def test_cli_main_prints_summary(tmp_path, monkeypatch, capsys):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "dest"
    assert build_index.main(["--dest", str(dest)]) == 0
    out = capsys.readouterr().out
    assert "built 25 norms (25 in force)" in out
    assert (dest / "boe_index.db").exists()



def test_rebuild_preserves_local_synonym_edits(tmp_path, monkeypatch):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "dest"
    build_index.build(dest)
    custom = dest / "boe_synonyms.json"
    custom.write_text('{"version": 1, "synonyms": {"x": ["y"]}}', encoding="utf-8")
    build_index.build(dest)
    assert "custom" not in custom.read_text(encoding="utf-8")
    assert '"x"' in custom.read_text(encoding="utf-8")


def test_refresh_mode_checks_metadata_and_updates_changed(tmp_path, monkeypatch):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "dest"
    build_index.build(dest)
    fake.requests.clear()
    summary = build_index.refresh(dest)
    assert summary["checked"] == 25 and summary["unchanged"] == 25
    assert all(u.endswith("/metadatos") for u in fake.requests)
    fake.updates["BOE-A-1889-4763"] = "20261201T000000Z"
    fake.requests.clear()
    summary = build_index.refresh(dest)
    assert summary["updated"] == 1
    assert [u for u in fake.requests if u.endswith("/texto")] == [
        boe_legal.texto_url("BOE-A-1889-4763")
    ]


def test_refresh_mode_requires_an_existing_index(tmp_path, monkeypatch):
    import pytest

    with pytest.raises(FileNotFoundError):
        build_index.refresh(tmp_path / "missing")


def test_cli_refresh_prints_summary(tmp_path, monkeypatch, capsys):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "dest"
    build_index.build(dest)
    assert build_index.main(["--dest", str(dest), "--refresh"]) == 0
    out = capsys.readouterr().out
    assert "checked 25 norms: 0 updated, 0 dropped, 25 unchanged" in out
