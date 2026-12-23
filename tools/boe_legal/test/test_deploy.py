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
    # running it again is a warm no-op: no network
    fake.requests.clear()
    summary2 = build_index.build(dest)
    assert summary2["built"] == 0
    assert fake.requests == []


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
    # a second run is warm and reports it
    assert build_index.main(["--dest", str(dest)]) == 0
    assert "already up to date" in capsys.readouterr().out
