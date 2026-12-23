"""Lifecycle, memory and storage-hygiene contracts (offline)."""

import asyncio
import gc
import os
import subprocess
import sys
import tracemalloc
from pathlib import Path

import httpx
import pytest

import boe_legal
from helpers import FakeBOE, build_index


def run(coro):
    return asyncio.run(coro)


def _forbid_network(monkeypatch):
    def boom(timeout_ms):
        raise AssertionError("unexpected network access on a warm call")

    monkeypatch.setattr(boe_legal, "_http_client", boom)


def _mock_client(monkeypatch, fake):
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )


def test_warm_search_never_touches_the_network(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_index(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()
    _forbid_network(monkeypatch)
    out = run(tools.boe_search("mayoria de edad", normas=["CC"]))
    assert "La mayoria de edad" in out


def test_storage_hygiene_only_the_database_file(tmp_path, monkeypatch):
    fake = FakeBOE()
    db = build_index(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()
    _mock_client(monkeypatch, fake)
    run(tools.boe_search("mayoria de edad"))
    run(tools.boe_get_article("CC", "1"))
    run(tools.boe_get_toc("CC"))
    run(tools.boe_search_norms("penal"))
    run(tools.boe_refresh_index())
    fake.not_in_force.add("BOE-A-1889-4763")
    run(tools.boe_refresh_index())
    assert sorted(os.listdir(db.parent)) == ["boe_index.db", "boe_synonyms.json"]


def test_corrupt_database_is_reported_and_replaced_by_the_deployment_build(
    tmp_path, monkeypatch
):
    import build_index as deploy
    from helpers import FakeBOE

    fake = FakeBOE()
    db = build_index(tmp_path, monkeypatch, fake)
    db.write_bytes(b"this is not a sqlite database")
    tools = boe_legal.Tools()
    _mock_client(monkeypatch, fake)
    out = run(tools.boe_search("mayoria de edad", normas=["CC"]))
    assert out.startswith("Error: ")  # sqlite error surfaced as plain text
    # the deployment builder replaces the corrupt file
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    deploy.build(db.parent)
    assert "La mayoria de edad" in run(tools.boe_search("mayoria de edad", normas=["CC"]))


def test_missing_index_fails_without_writing_anything(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200)

    db = tmp_path / "sub" / "boe_index.db"
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: db)
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    out = run(boe_legal.Tools().boe_search("edad"))
    assert out.startswith("Error: BOE index not found")
    assert "build_index.py" in out
    assert calls == []
    assert not db.exists()
    assert not (tmp_path / "sub").exists()


def test_single_flight_collapses_concurrent_refreshes(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_index(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()
    _mock_client(monkeypatch, fake)
    fake.requests.clear()

    async def both():
        return await asyncio.gather(tools.boe_refresh_index(), tools.boe_refresh_index())

    first, second = run(both())
    assert first == second
    assert len(fake.requests) == 25  # one metadata pass, not two
    # a later, sequential refresh does check again
    fake.requests.clear()
    run(tools.boe_refresh_index())
    assert len(fake.requests) == 25


def test_1000_searches_do_not_grow_memory(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_index(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()
    _forbid_network(monkeypatch)

    async def main():
        for _ in range(20):  # warm-up
            await tools.boe_search("mayoria de edad arrendamiento", normas=["CC"])
        tracemalloc.start()
        before = tracemalloc.take_snapshot()
        for i in range(1000):
            query = "mayoria de edad" if i % 2 else "arrendamiento vivienda"
            await tools.boe_search(query)
        gc.collect()
        after = tracemalloc.take_snapshot()
        tracemalloc.stop()
        return sum(stat.size_diff for stat in after.compare_to(before, "lineno"))

    growth = run(main())
    assert growth < 400_000, f"memory grew {growth} bytes over 1000 searches"


def test_20_refresh_cycles_keep_rows_and_memory_stable(tmp_path, monkeypatch):
    fake = FakeBOE()
    db = build_index(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()
    _mock_client(monkeypatch, fake)

    tracemalloc.start()
    before = tracemalloc.take_snapshot()
    for i in range(20):
        if i % 3 == 0:
            fake.updates["BOE-A-1889-4763"] = f"2026120{i % 9}T000000Z"
        if i % 5 == 0:
            fake.not_in_force.add("BOE-A-1995-25444")
        else:
            fake.not_in_force.discard("BOE-A-1995-25444")
        out = run(tools.boe_refresh_index())
        assert out.startswith("Checked 25 norms")
    gc.collect()
    after = tracemalloc.take_snapshot()
    tracemalloc.stop()
    growth = sum(stat.size_diff for stat in after.compare_to(before, "lineno"))
    assert growth < 400_000, f"memory grew {growth} bytes over refresh cycles"
    conn = boe_legal._connect(db)
    try:
        norms = conn.execute("SELECT count(*) FROM norms").fetchone()[0]
        blocks = conn.execute("SELECT count(*) FROM blocks").fetchone()[0]
    finally:
        conn.close()
    assert norms == 25
    assert blocks == 25 * 4  # fixture TEXTO_XML has 4 blocks; no duplication


def test_tool_instances_are_collectable(tmp_path):
    tool_dir = str(Path(boe_legal.__file__).resolve().parent)
    script = f"""
import gc, sys, weakref
sys.path.insert(0, {tool_dir!r})
import boe_legal
refs = []
for _ in range(50):
    instance = boe_legal.Tools()
    refs.append(weakref.ref(instance))
    del instance
gc.collect()
alive = sum(1 for r in refs if r() is not None)
assert alive == 0, f"{{alive}} instances pinned"
print("ok")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    assert "ok" in proc.stdout


def test_no_temp_or_wal_files_after_failed_refresh(tmp_path, monkeypatch):
    fake = FakeBOE()
    db = build_index(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()

    def broken(request):
        raise httpx.ConnectError("network down")

    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(broken)),
    )
    out = run(tools.boe_refresh_index())
    assert "25 metadata checks failed" in out
    assert sorted(os.listdir(db.parent)) == ["boe_index.db", "boe_synonyms.json"]
    # existing data still serves afterwards
    assert "mayoria de edad" in run(tools.boe_search("mayoria de edad", normas=["CC"])).lower()
