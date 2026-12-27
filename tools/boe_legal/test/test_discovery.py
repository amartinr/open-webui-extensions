"""Listing-based norm resolution for unindexed norms (offline)."""

import asyncio
import json
import urllib.parse

import httpx
import pytest

import boe_legal
from helpers import FakeBOE, build_index, listing_xml


@pytest.fixture()
def tools(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_index(tmp_path, monkeypatch, fake)
    return boe_legal.Tools(), fake


def run(coro):
    return asyncio.run(coro)


LISTING_XML = listing_xml(
    [
        ("BOE-A-1862-4073", "Ley del Notariado de 28 de mayo de 1862."),
        ("BOE-A-2023-12203", "Ley 12/2023, de 24 de mayo, por el derecho a la vivienda."),
    ]
)


def test_listing_query_url_is_encoded_with_full_in_force_predicate():
    url = boe_legal.listing_query_url('Ley "del" Notariado')
    parsed = httpx.URL(url)
    assert parsed.params["limit"] == "5"
    payload = json.loads(urllib.parse.unquote(parsed.params["query"]))
    query = payload["query"]["query_string"]["query"]
    assert query.startswith('titulo:"Ley \\"del\\" Notariado" and ')
    for clause in (
        "vigencia_agotada:N",
        "estatus_derogacion:N",
        "estatus_anulacion:N",
        "estado_consolidacion@codigo:3",
    ):
        assert clause in query


def test_parse_listing_reads_items_and_flags():
    items = boe_legal.parse_listing(LISTING_XML)
    assert [item.boe_id for item in items] == [
        "BOE-A-1862-4073",
        "BOE-A-2023-12203",
    ]
    assert items[0].title == "Ley del Notariado de 28 de mayo de 1862."
    assert items[0].rango == "Ley"
    assert items[0].advertised_in_force is True


def test_parse_listing_rejects_bad_status_and_xml():
    bad = LISTING_XML.replace(b"<code>200</code>", b"<code>400</code>")
    with pytest.raises(boe_legal.BOEError, match="listing request failed"):
        boe_legal.parse_listing(bad)
    with pytest.raises(boe_legal.BOEError, match="invalid listing XML"):
        boe_legal.parse_listing(b"<bad")


def test_choose_listing_match_rules():
    def hit(boe_id, title, agotada="N", estado="3"):
        return boe_legal.ListingNorm(
            boe_id, title, "Ley", "20260101T000000Z", agotada, estado
        )

    only = [hit("BOE-A-1", "Otra cosa")]
    match, candidates = boe_legal.choose_listing_match("Ley del Notariado", only)
    assert match is only[0] and candidates == []

    exact = [hit("BOE-A-2", "Ley del Notariado"), hit("BOE-A-3", "Otra ley")]
    match, _ = boe_legal.choose_listing_match("ley del notariado", exact)
    assert match.boe_id == "BOE-A-2"

    ambiguous = [hit("BOE-A-4", "Ley 12/2023, de mayo"), hit("BOE-A-5", "Ley 12/2023, de noviembre")]
    match, candidates = boe_legal.choose_listing_match("Ley 12/2023", ambiguous)
    assert match is None and len(candidates) == 2

    excluded = [hit("BOE-A-6", "Ley del Notariado", agotada="S")]
    match, candidates = boe_legal.choose_listing_match("Ley del Notariado", excluded)
    assert match is None and candidates == []


def test_get_article_resolves_unindexed_title_via_listing(tools):
    t, fake = tools
    fake.listing_hits = [
        ("BOE-A-2004-12676", "Norma BOE-A-2004-12676")
    ]
    fake.requests.clear()
    out = run(t.boe_get_article("Norma BOE-A-2004-12676", "1"))
    assert "La mayoria de edad y la capacidad juridica." in out
    assert "**Norma BOE-A-2004-12676" in out
    # listing query + metadatos validation + light path (metadatos, indice, bloque)
    assert len(fake.requests) == 5
    assert "/metadatos" in fake.requests[1]
    assert "/texto/indice" in fake.requests[3]
    assert fake.requests[4].endswith("/texto/bloque/a1")
    assert not any(url.endswith("/id/BOE-A-2004-12676") for url in fake.requests)


def test_listing_resolution_errors_are_clear(tools):
    t, fake = tools
    fake.requests.clear()
    out = run(t.boe_get_article("Norma inexistente", "1"))
    assert out.startswith("Error: no norm in force matches 'Norma inexistente'")
    assert len(fake.requests) == 1

    fake.listing_hits = [
        ("BOE-A-1", "Ley 12/2023, de mayo"),
        ("BOE-A-2", "Ley 12/2023, de noviembre"),
    ]
    fake.requests.clear()
    out = run(t.boe_get_toc("Ley 12/2023"))
    assert out.startswith("Error: ambiguous norm 'Ley 12/2023'; candidates:")
    assert "BOE-A-1" in out and "BOE-A-2" in out
    assert len(fake.requests) == 1

    fake.listing_hits = [("BOE-A-2004-12678", "Norma BOE-A-2004-12678")]
    fake.not_in_force.add("BOE-A-2004-12678")
    out = run(t.boe_get_article("Norma BOE-A-2004-12678", "1"))
    assert out.startswith("Error: BOE id 'BOE-A-2004-12678' is not consolidated and in force")
    assert "vigencia_agotada=S" in out

    fake.fail_listing = True
    out = run(t.boe_get_article("Norma BOE-A-2004-12676", "1"))
    assert out.startswith("Error: could not resolve norm 'Norma BOE-A-2004-12676'")
    assert "503" in out


def test_listing_resolution_filters_non_in_force_items(tools):
    t, fake = tools
    fake.listing_hits = [
        {"id": "BOE-A-2004-12676", "title": "Norma BOE-A-2004-12676", "agotada": "S"}
    ]
    out = run(t.boe_get_toc("Norma BOE-A-2004-12676"))
    assert out.startswith("Error: no norm in force matches")


def test_search_and_toc_resolve_unindexed_titles(tools):
    t, fake = tools
    fake.listing_hits = [("BOE-A-2004-12676", "Norma BOE-A-2004-12676")]
    fake.requests.clear()
    search = run(t.boe_search("arrendamiento vivienda", norms=["Norma BOE-A-2004-12676"]))
    assert "**Norma BOE-A-2004-12676 (BOE-A-2004-12676) · Articulo 2**" in search
    assert "El arrendamiento urbano y la vivienda." in search
    toc = run(t.boe_get_toc("Norma BOE-A-2004-12676"))
    assert "**Norma BOE-A-2004-12676 (BOE-A-2004-12676)** — 2 preceptos" in toc
    # search: listing + metadatos + bundle; toc: listing + metadatos, bundle cached
    assert len(fake.requests) == 5
    assert sum("/metadatos" in url for url in fake.requests) == 2
    assert sum(url.endswith("/BOE-A-2004-12676") for url in fake.requests) == 1


def test_local_norm_names_never_hit_the_listing(tools):
    t, fake = tools
    fake.requests.clear()
    run(t.boe_get_article("Código Civil", "1"))
    run(t.boe_search("edad", norms=["Código Civil"]))
    run(t.boe_get_toc("CC"))
    assert fake.requests == []


def test_listing_query_is_sent_on_the_wire(tools):
    t, fake = tools
    fake.requests.clear()
    run(t.boe_get_article("NOPE", "1"))
    assert len(fake.requests) == 1
    url = httpx.URL(fake.requests[0])
    payload = json.loads(urllib.parse.unquote(url.params["query"]))
    query = payload["query"]["query_string"]["query"]
    assert query.startswith('titulo:"NOPE" and vigencia_agotada:N')
    assert url.params["limit"] == "5"


def test_search_norms_falls_back_to_listing_title_matches(tools):
    t, fake = tools
    fake.listing_hits = [
        ("BOE-A-1862-4073", "Ley del Notariado de 28 de mayo de 1862."),
        {"id": "BOE-A-9999-1", "title": "Norma derogada", "agotada": "S"},
    ]
    fake.requests.clear()
    out = run(t.boe_search_norms("notariado"))
    assert out.startswith("Norms matching 'notariado' (BOE listing, not indexed):")
    assert "**Ley del Notariado de 28 de mayo de 1862.** — Ley · BOE-A-1862-4073" in out
    assert "not indexed" in out
    assert "Norma derogada" not in out
    assert len(fake.requests) == 1
    url = httpx.URL(fake.requests[0])
    payload = json.loads(urllib.parse.unquote(url.params["query"]))
    query = payload["query"]["query_string"]["query"]
    assert query.startswith('titulo:"notariado" and vigencia_agotada:N')


def test_search_norms_local_hits_do_not_hit_listing_and_failures_degrade(tools):
    t, fake = tools
    fake.requests.clear()
    out = run(t.boe_search_norms("penal"))
    assert "**Código Penal (CP)**" in out
    assert fake.requests == []

    fake.listing_hits = [("BOE-A-1", f"Ley {n}") for n in range(8)]
    out = run(t.boe_search_norms("notariado"))
    assert out.count("· not indexed") == 5

    fake.fail_listing = True
    out = run(t.boe_search_norms("notariado"))
    assert out == "No norms matched that topic."
