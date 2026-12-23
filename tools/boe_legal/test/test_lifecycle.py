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
    out = run(tools.search("mayoria de edad", normas=["CC"]))
    assert "La mayoria de edad" in out


def test_storage_hygiene_only_the_database_file(tmp_path, monkeypatch):
    fake = FakeBOE()
    db = build_index(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()
    _mock_client(monkeypatch, fake)
    run(tools.search("mayoria de edad"))
    run(tools.get_article("CC", "1"))
    run(tools.get_toc("CC"))
    run(tools.search_norms("penal"))
    run(tools.refresh_index())
    fake.not_in_force.add("BOE-A-1889-4763")
    run(tools.refresh_index())
    assert sorted(os.listdir(db.parent)) == ["boe_index.db", "boe_synonyms.json"]


def test_corrupt_database_is_rebuilt_automatically(tmp_path, monkeypatch):
    fake = FakeBOE()
    db = build_index(tmp_path, monkeypatch, fake)
    db.write_bytes(b"this is not a sqlite database")
    tools = boe_legal.Tools()
    _mock_client(monkeypatch, fake)
    out = run(tools.search("mayoria de edad", normas=["CC"]))
    assert "La mayoria de edad" in out
    assert sorted(os.listdir(db.parent)) == ["boe_index.db", "boe_synonyms.json"]


def test_failed_cold_start_via_tool_records_backoff_and_no_law_data(tmp_path, monkeypatch):
    calls = []

    def broken(request):
        calls.append(str(request.url))
        return httpx.Response(503)

    db = tmp_path / "boe_index.db"
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: db)
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(broken)),
    )
    tools = boe_legal.Tools()
    out = run(tools.search("edad"))
    assert out.startswith("Error: could not build the BOE index")
    assert len(calls) == 25  # one bundled request per norm, once
    # no law text was left behind
    conn = boe_legal._connect(db)
    try:
        assert conn.execute("SELECT count(*) FROM norms").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 0
    finally:
        conn.close()
    # the agent retry does not storm the BOE: fast error, zero requests
    calls.clear()
    out2 = run(tools.search("edad"))
    assert out2.startswith("Error: the BOE index is unavailable")
    assert "try again in about" in out2
    assert calls == []


def test_single_flight_collapses_concurrent_refreshes(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_index(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()
    _mock_client(monkeypatch, fake)
    fake.requests.clear()

    async def both():
        return await asyncio.gather(tools.refresh_index(), tools.refresh_index())

    first, second = run(both())
    assert first == second
    assert len(fake.requests) == 25  # one metadata pass, not two
    # a later, sequential refresh does check again
    fake.requests.clear()
    run(tools.refresh_index())
    assert len(fake.requests) == 25


def test_1000_searches_do_not_grow_memory(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_index(tmp_path, monkeypatch, fake)
    tools = boe_legal.Tools()
    _forbid_network(monkeypatch)

    async def main():
        for _ in range(20):  # warm-up
            await tools.search("mayoria de edad arrendamiento", normas=["CC"])
        tracemalloc.start()
        before = tracemalloc.take_snapshot()
        for i in range(1000):
            query = "mayoria de edad" if i % 2 else "arrendamiento vivienda"
            await tools.search(query)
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
        out = run(tools.refresh_index())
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
    out = run(tools.refresh_index())
    assert "25 metadata checks failed" in out
    assert sorted(os.listdir(db.parent)) == ["boe_index.db", "boe_synonyms.json"]
    # existing data still serves afterwards
    assert "mayoria de edad" in run(tools.search("mayoria de edad", normas=["CC"])).lower()


def test_partial_cold_start_serves_results_and_retries_after_backoff(tmp_path, monkeypatch):
    from helpers import FakeBOE

    fake = FakeBOE()
    fake.fail_bundle.add("BOE-A-1995-25444")  # CP unavailable on first run
    db = tmp_path / "boe_index.db"
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: db)
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    tools = boe_legal.Tools()
    out = run(tools.search("mayoria de edad", normas=["CC"]))
    assert "La mayoria de edad" in out  # the partial index answers
    assert len(fake.requests) == 25
    # during the backoff window: warm, no network
    fake.requests.clear()
    assert "La mayoria de edad" in run(tools.search("mayoria de edad", normas=["CC"]))
    assert fake.requests == []
    # after the backoff expires, the missing norm is retried and completes
    conn = boe_legal._connect(db)
    try:
        boe_legal.set_meta(conn, "last_build_attempt_at", "2020-01-01T00:00:00Z")
    finally:
        conn.close()
    fake.fail_bundle.clear()
    assert "La mayoria de edad" in run(tools.search("mayoria de edad", normas=["CP"]))
    assert len(fake.requests) == 1  # only the missing norm
    conn = boe_legal._connect(db)
    try:
        assert boe_legal.get_meta(conn)["build_state"] == "complete"
    finally:
        conn.close()


def test_cross_process_lock_times_out_without_network(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200)

    db = tmp_path / "boe_index.db"
    monkeypatch.setattr(boe_legal, "INDEX_WAIT_SECONDS", 0.4)
    handle = open(db, "a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(boe_legal.BOEError) as excinfo:
            run(_ensure_with_handler(db, handler))
        assert "being built right now" in str(excinfo.value)
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
    assert calls == []


def test_cross_process_lock_waits_for_the_other_builder(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200)

    db = tmp_path / "boe_index.db"
    handle = open(db, "a+")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    async def other_process():
        await asyncio.sleep(0.3)
        conn = boe_legal._connect(db)
        try:
            boe_legal.init_index(conn)
            for norm in boe_legal.CORPUS:
                conn.execute(
                    "INSERT INTO norms(id, abbr, title, rango, fecha_actualizacion,"
                    " url_eli, url_html, vigente) VALUES (?,?,?,?,?,?,?,1)",
                    (norm.boe_id, norm.abbr, norm.name, "Ley", "", "", ""),
                )
            conn.commit()
            boe_legal.set_meta(conn, "build_state", "complete")
        finally:
            conn.close()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    async def main():
        builder = asyncio.create_task(other_process())
        result = await _ensure_with_handler(db, handler)
        await builder
        return result

    try:
        summary = run(main())
    finally:
        handle.close()
    assert summary.get("skipped") == "other-process"
    assert calls == []


async def _ensure_with_handler(db_path, handler):
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        return await boe_legal.ensure_index(db_path, client)


def test_cold_start_emits_a_building_status_event(tmp_path, monkeypatch):
    from helpers import Emitter, FakeBOE

    fake = FakeBOE()
    db = tmp_path / "boe_index.db"
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: db)
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    emitter = Emitter()
    run(boe_legal.Tools().search("mayoria de edad", normas=["CC"], __event_emitter__=emitter))
    descriptions = [e["data"]["description"] for e in emitter.events]
    assert descriptions[0].startswith("Building the BOE index")
    assert descriptions[-1] == "Search complete"
    # afterwards the warm path says "Searching…"
    emitter = Emitter()
    run(boe_legal.Tools().search("mayoria de edad", normas=["CC"], __event_emitter__=emitter))
    assert emitter.events[0]["data"]["description"] == "Searching the BOE index…"
