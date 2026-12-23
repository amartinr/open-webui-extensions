"""Public tool methods against a full offline fixture index."""

import asyncio

import httpx
import pytest

import boe_legal
from helpers import FakeBOE, Emitter, build_index


@pytest.fixture()
def tools(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_index(tmp_path, monkeypatch, fake)
    return boe_legal.Tools(), fake


def run(coro):
    return asyncio.run(coro)


def test_search_returns_article_text_and_citation(tools):
    t, _ = tools
    out = run(t.boe_search("mayoria de edad", norms=["CC"]))
    assert "**Código Civil (CC) · Articulo 1** (TITULO PRELIMINAR)" in out
    assert "vigente" in out and "act. 2026-11-04" in out
    assert "La mayoria de edad y la capacidad juridica." in out
    assert "BOE-A-1889-4763 · https://www.boe.es/buscar/act.php?id=BOE-A-1889-4763" in out
    assert "Articulo 2" not in out


def test_search_multi_query_dedupes_hits(tools):
    t, _ = tools
    out = run(t.boe_search(queries=["mayoria de edad", "capacidad juridica"], norms=["CC"]))
    assert out.count("**Código Civil (CC) · Articulo 1**") == 1
    assert "Query: mayoria de edad" in out
    assert "Query: capacidad juridica" in out


def test_search_no_match_and_bad_arguments(tools):
    t, _ = tools
    assert "No articles found" in run(t.boe_search("zzzz", norms=["CC"]))
    assert run(t.boe_search()).startswith("Error: provide")
    bad = run(t.boe_search("edad", norms=["NOPE"]))
    assert bad.startswith("Error: unknown norm 'NOPE'")
    assert "CC, CCom, CE" in bad  # abbreviations from the index, sorted
    assert "boe_search, boe_get_article and boe_get_toc" in bad


def test_search_respects_limit_and_max_chars(tools):
    t, _ = tools
    out = run(t.boe_search("arrendamiento vivienda", limit=1))
    assert out.count("**") == 2  # one hit header (bold open/close) + no other hit
    tiny = run(t.boe_search("mayoria de edad", max_chars=120))
    assert len(tiny) <= 120
    assert tiny.startswith("Size: ")


def test_search_accepts_norm_aliases(tools):
    t, _ = tools
    out = run(t.boe_search("edad", norms=["cc"]))
    assert "Código Civil (CC)" in out
    out = run(t.boe_search("edad", norms=["Código Civil"]))
    assert "Código Civil (CC)" in out
    out = run(t.boe_search("edad", norms=["BOE-A-1889-4763"]))
    assert "Código Civil (CC)" in out
    # mixing an indexed norm and an unindexed BOE id searches both
    mixed = run(t.boe_search("edad", norms=["CC", "BOE-A-2004-12676"]))
    assert "Código Civil (CC)" in mixed
    assert "Norma BOE-A-2004-12676" in mixed


def test_get_article_by_number_block_id_and_title(tools):
    t, _ = tools
    by_number = run(t.boe_get_article("CC", "1"))
    by_block = run(t.boe_get_article("cc", "a1"))
    assert by_number == by_block
    assert run(t.boe_get_article("BOE-A-1889-4763", "1")) == by_number
    assert "La mayoria de edad" in by_number
    by_title = run(t.boe_get_article("CC", "Articulo 2"))
    assert "El arrendamiento urbano" in by_title


def test_get_article_errors(tools):
    t, _ = tools
    bad = run(t.boe_get_article("NOPE", "1"))
    assert bad.startswith("Error: unknown norm 'NOPE'")
    assert "display names" in bad and "boe_get_article" in bad
    assert "boe_search_norms" in bad
    missing = run(t.boe_get_article("CC", "999"))
    assert missing.startswith("Error: article '999' not found")
    assert "boe_search" in missing and "boe_get_toc" in missing
    assert 'Examples: "Articulo 1"' in missing
    assert "Valid abbreviations" not in missing


def test_unindexed_boe_id_fetches_article_toc_and_search_on_demand(tools):
    t, fake = tools
    unindexed = "BOE-A-2004-12676"
    fake.requests.clear()
    search = run(t.boe_search("arrendamiento vivienda", norms=[unindexed], limit=1))
    assert "**Norma BOE-A-2004-12676 (BOE-A-2004-12676) · Articulo 2**" in search
    assert "El arrendamiento urbano y la vivienda." in search
    assert f"---\n{unindexed} · https://www.boe.es/buscar/act.php?id={unindexed}" in search
    assert len(fake.requests) == 1
    article = run(t.boe_get_article(unindexed, "1"))
    assert "Norma BOE-A-2004-12676" in article
    assert "La mayoria de edad" in article
    assert len(fake.requests) == 1
    toc = run(t.boe_get_toc(unindexed))
    assert "**Norma BOE-A-2004-12676 (BOE-A-2004-12676)** — 2 preceptos" in toc
    assert len(fake.requests) == 1  # served from the in-memory cache
    multi = run(
        t.boe_search(
            queries=["mayoria de edad", "capacidad juridica"],
            norms=[unindexed],
        )
    )
    assert multi.count("**Norma BOE-A-2004-12676 (BOE-A-2004-12676) · Articulo 1**") == 1
    assert "Query: capacidad juridica" in multi
    assert len(fake.requests) == 1
    # The on-demand fetch is memory-only: no DB row is added.
    conn = boe_legal._connect(boe_legal._db_path())
    try:
        assert conn.execute("SELECT count(*) FROM norms").fetchone()[0] == 27
    finally:
        conn.close()


def test_search_without_unindexed_ids_never_fetches(tools):
    t, fake = tools
    fake.requests.clear()
    out = run(t.boe_search("arrendamiento vivienda"))
    assert "El arrendamiento urbano y la vivienda." in out
    assert fake.requests == []


def test_search_rejects_too_many_unindexed_ids(tools):
    t, fake = tools
    fake.requests.clear()
    ids = [f"BOE-A-2004-{n}" for n in range(12690, 12695)]
    out = run(t.boe_search("edad", norms=ids))
    assert out.startswith("Error: boe_search can fetch at most")


def test_unindexed_boe_id_fetch_errors_are_clear(tools):
    t, fake = tools
    failing = "BOE-A-2004-12677"
    fake.fail_status.add(failing)
    out = run(t.boe_get_article(failing, "1"))
    assert out.startswith(f"Error: could not fetch BOE id '{failing}'")
    assert "503" in out
    out = run(t.boe_search("edad", norms=[failing]))
    assert out.startswith(f"Error: could not fetch BOE id '{failing}'")
    revoked = "BOE-A-2004-12678"
    fake.not_in_force.add(revoked)
    out = run(t.boe_get_toc(revoked))
    assert out.startswith(f"Error: BOE id '{revoked}' is not consolidated and in force")
    assert "vigencia_agotada=S" in out
    out = run(t.boe_search("edad", norms=[revoked]))
    assert out.startswith(f"Error: BOE id '{revoked}' is not consolidated and in force")


def test_remote_cache_is_lru_and_bounded(tools, monkeypatch):
    t, fake = tools
    monkeypatch.setattr(boe_legal, "REMOTE_CACHE_MAX_ENTRIES", 2)
    fake.requests.clear()
    ids = ["BOE-A-2004-12681", "BOE-A-2004-12682", "BOE-A-2004-12683"]
    run(t.boe_get_article(ids[0], "1"))
    run(t.boe_get_article(ids[0], "1"))
    run(t.boe_get_article(ids[1], "1"))
    assert len(fake.requests) == 2  # second call for ids[0] hit the cache
    run(t.boe_get_article(ids[0], "1"))  # touch ids[0], ids[1] is now LRU
    run(t.boe_get_article(ids[2], "1"))  # evicts ids[1]
    assert len(fake.requests) == 3
    run(t.boe_get_article(ids[2], "1"))
    assert len(fake.requests) == 3
    run(t.boe_get_article(ids[1], "1"))  # miss again
    assert len(fake.requests) == 4
    assert len(t._remote_cache) == 2


def test_remote_cache_skips_entries_over_byte_budget(tools, monkeypatch):
    t, fake = tools
    monkeypatch.setattr(boe_legal, "REMOTE_CACHE_MAX_BYTES", 1)
    fake.requests.clear()
    run(t.boe_get_article("BOE-A-2004-12684", "1"))
    run(t.boe_get_article("BOE-A-2004-12684", "1"))
    assert len(fake.requests) == 2
    assert t._remote_cache_bytes == 0


def test_get_toc_lists_headings_with_counts(tools):
    t, _ = tools
    out = run(t.boe_get_toc("CC"))
    assert "**Código Civil (CC)** — 2 preceptos" in out
    assert "TITULO PRELIMINAR — 1 preceptos" in out
    assert "TITULO PRELIMINAR › CAPITULO I — 1 preceptos" in out
    assert "La mayoria de edad" not in out  # no article text in the TOC


def test_search_norms_lists_and_filters(tools):
    t, _ = tools
    out = run(t.boe_search_norms(""))
    assert "Norms in force (27):" in out
    assert "**Código Civil (CC)**" in out
    filtered = run(t.boe_search_norms("penal"))
    assert "Norms matching 'penal':" in filtered
    assert "**Código Penal (CP)**" in filtered
    assert "Código Civil" not in filtered


def test_user_valves_and_argument_precedence(tools):
    t, _ = tools
    user = {"valves": {"max_chars": 100}}
    out = run(t.boe_search("mayoria de edad", norms=["CC"], __user__=user))
    assert len(out) <= 100 and out.startswith("Size: ")
    out2 = run(t.boe_search("mayoria de edad", norms=["CC"], max_chars=300, __user__=user))
    assert len(out2) <= 300
    out3 = run(t.boe_search("mayoria de edad", norms=["CC"], max_chars=0, __user__=user))
    assert not out3.startswith("Size: ")


def test_status_events_are_emitted_and_failures_tolerated(tools):
    t, _ = tools
    emitter = Emitter()
    run(t.boe_search("mayoria de edad", norms=["CC"], __event_emitter__=emitter))
    assert emitter.events
    assert {e["type"] for e in emitter.events} == {"status"}
    assert emitter.events[-1]["data"]["done"] is True
    # a broken emitter never breaks the lookup
    out = run(t.boe_search("mayoria de edad", norms=["CC"], __event_emitter__=Emitter(fail=True)))
    assert "La mayoria de edad" in out


def test_norm_no_longer_in_force_after_refresh(tools, monkeypatch):
    t, fake = tools
    db = boe_legal._db_path()
    fake.not_in_force.add("BOE-A-1889-4763")
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    summary = run(t.boe_refresh_index())
    assert "1 dropped" in summary
    out = run(t.boe_get_article("CC", "1"))
    assert out == "Error: Código Civil (CC) is no longer in force."
    assert "No articles found" in run(t.boe_search("edad", norms=["CC"]))
    # the norm still resolves in the catalogue search? no: it is not in force
    assert "Código Civil" not in run(t.boe_search_norms(""))
    assert db.exists()


def test_missing_index_becomes_a_deployment_error(tmp_path, monkeypatch):
    t = boe_legal.Tools()
    db = tmp_path / "boe_index.db"
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: db)

    def forbidden(request):
        raise AssertionError("no network expected when the index is missing")

    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(forbidden)),
    )
    out = run(t.boe_search("edad"))
    assert out.startswith("Error: BOE index not found")
    assert "build_index.py" in out
    assert not db.exists()
