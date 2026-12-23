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
    out = run(t.search("mayoria de edad", normas=["CC"]))
    assert "**Código Civil (CC) · Articulo 1** (TITULO PRELIMINAR)" in out
    assert "vigente" in out and "act. 2026-11-04" in out
    assert "La mayoria de edad y la capacidad juridica." in out
    assert "BOE-A-1889-4763 · https://www.boe.es/buscar/act.php?id=BOE-A-1889-4763" in out
    assert "Articulo 2" not in out


def test_search_multi_query_dedupes_hits(tools):
    t, _ = tools
    out = run(t.search(queries=["mayoria de edad", "capacidad juridica"], normas=["CC"]))
    assert out.count("**Código Civil (CC) · Articulo 1**") == 1
    assert "Query: mayoria de edad" in out
    assert "Query: capacidad juridica" in out


def test_search_no_match_and_bad_arguments(tools):
    t, _ = tools
    assert "No articles found" in run(t.search("zzzz", normas=["CC"]))
    assert run(t.search()).startswith("Error: provide")
    bad = run(t.search("edad", normas=["NOPE"]))
    assert bad.startswith("Error: unknown norm 'NOPE'")
    assert "CE, LO3/2007" in bad


def test_search_respects_limit_and_max_chars(tools):
    t, _ = tools
    out = run(t.search("arrendamiento vivienda", limit=1))
    assert out.count("**") == 2  # one hit header (bold open/close) + no other hit
    tiny = run(t.search("mayoria de edad", max_chars=120))
    assert len(tiny) <= 120
    assert tiny.startswith("Size: ")


def test_search_accepts_norm_aliases(tools):
    t, _ = tools
    out = run(t.search("edad", normas=["cc"]))
    assert "Código Civil (CC)" in out
    out = run(t.search("edad", normas=["Código Civil"]))
    assert "Código Civil (CC)" in out


def test_get_article_by_number_block_id_and_title(tools):
    t, _ = tools
    by_number = run(t.get_article("CC", "1"))
    by_block = run(t.get_article("cc", "a1"))
    assert by_number == by_block
    assert "La mayoria de edad" in by_number
    by_title = run(t.get_article("CC", "Articulo 2"))
    assert "El arrendamiento urbano" in by_title


def test_get_article_errors(tools):
    t, _ = tools
    assert run(t.get_article("NOPE", "1")).startswith("Error: unknown norm 'NOPE'")
    missing = run(t.get_article("CC", "999"))
    assert missing.startswith("Error: article '999' not found")
    assert "Valid abbreviations" not in missing


def test_get_toc_lists_headings_with_counts(tools):
    t, _ = tools
    out = run(t.get_toc("CC"))
    assert "**Código Civil (CC)** — 2 preceptos" in out
    assert "TITULO PRELIMINAR — 1 preceptos" in out
    assert "TITULO PRELIMINAR › CAPITULO I — 1 preceptos" in out
    assert "La mayoria de edad" not in out  # no article text in the TOC


def test_search_norms_lists_and_filters(tools):
    t, _ = tools
    out = run(t.search_norms(""))
    assert "Norms in force (25):" in out
    assert "**Código Civil (CC)**" in out
    filtered = run(t.search_norms("penal"))
    assert "Norms matching 'penal':" in filtered
    assert "**Código Penal (CP)**" in filtered
    assert "Código Civil" not in filtered


def test_user_valves_and_argument_precedence(tools):
    t, _ = tools
    user = {"valves": {"max_chars": 100}}
    out = run(t.search("mayoria de edad", normas=["CC"], __user__=user))
    assert len(out) <= 100 and out.startswith("Size: ")
    out2 = run(t.search("mayoria de edad", normas=["CC"], max_chars=300, __user__=user))
    assert len(out2) <= 300
    out3 = run(t.search("mayoria de edad", normas=["CC"], max_chars=0, __user__=user))
    assert not out3.startswith("Size: ")


def test_status_events_are_emitted_and_failures_tolerated(tools):
    t, _ = tools
    emitter = Emitter()
    run(t.search("mayoria de edad", normas=["CC"], __event_emitter__=emitter))
    assert emitter.events
    assert {e["type"] for e in emitter.events} == {"status"}
    assert emitter.events[-1]["data"]["done"] is True
    # a broken emitter never breaks the lookup
    out = run(t.search("mayoria de edad", normas=["CC"], __event_emitter__=Emitter(fail=True)))
    assert "La mayoria de edad" in out


def test_norm_no_longer_in_force_after_refresh(tools, monkeypatch):
    t, fake = tools
    db = boe_legal._db_path()
    fake.not_in_force.add("BOE-A-1889-4763")
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    summary = run(t.refresh_index())
    assert "1 dropped" in summary
    out = run(t.get_article("CC", "1"))
    assert out == "Error: Código Civil (CC) is no longer in force."
    assert "No articles found" in run(t.search("edad", normas=["CC"]))
    # the norm still resolves in the catalogue search? no: it is not in force
    assert "Código Civil" not in run(t.search_norms(""))
    assert db.exists()


def test_boe_failure_becomes_plain_error_text(tmp_path, monkeypatch):
    t = boe_legal.Tools()
    db = tmp_path / "boe_index.db"
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: db)

    def broken(request):
        return httpx.Response(503)

    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(broken)),
    )
    out = run(t.search("edad"))
    assert out.startswith("Error: ")
    assert "503" in out


def test_verbose_valve_is_admin_only(tools):
    t, _ = tools
    user_fields = getattr(boe_legal.Tools.UserValves, "model_fields", None) or getattr(
        boe_legal.Tools.UserValves, "__fields__", {}
    )
    assert "verbose" not in user_fields
    assert "verbose" in (getattr(boe_legal.Tools.Valves, "model_fields", None) or
                         getattr(boe_legal.Tools.Valves, "__fields__", {}))
    # a user payload trying to flip verbose is ignored
    emitter = Emitter()
    out = run(t.search("mayoria de edad", normas=["CC"],
                       __event_emitter__=emitter, __user__={"valves": {"verbose": False}}))
    assert "La mayoria de edad" in out
    assert emitter.events and emitter.events[-1]["data"]["done"] is True
    # the admin valve disables the events and users cannot re-enable them
    t.valves.verbose = False
    emitter = Emitter()
    run(t.get_article("CC", "1", __event_emitter__=emitter,
                      __user__={"valves": {"verbose": True}}))
    assert emitter.events == []
    # back on at admin level -> events again
    t.valves.verbose = True
    emitter = Emitter()
    run(t.get_article("CC", "1", __event_emitter__=emitter))
    assert {e["type"] for e in emitter.events} == {"status"}


def test_refresh_index_emits_progress_when_verbose(tools, monkeypatch):
    import httpx

    t, fake = tools
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    emitter = Emitter()
    run(t.refresh_index(__event_emitter__=emitter))
    assert len(emitter.events) == 2
    assert all(e["type"] == "status" for e in emitter.events)
    assert emitter.events[-1]["data"]["done"] is True
    emitter = Emitter()
    run(t.refresh_index(__event_emitter__=emitter, __user__={"valves": {"verbose": False}}))
    assert emitter.events  # user attempt to silence verbose is ignored
