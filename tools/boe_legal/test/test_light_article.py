"""Lightweight on-demand article reads: metadatos + indice + bloque (offline)."""

import asyncio

import pytest

import boe_legal
from helpers import FakeBOE, INDICE_XML, build_index


@pytest.fixture()
def tools(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_index(tmp_path, monkeypatch, fake)
    return boe_legal.Tools(), fake


def run(coro):
    return asyncio.run(coro)


def test_parse_indice_and_derived_hierarchy():
    entries = boe_legal.parse_indice(INDICE_XML)
    assert [entry.block_id for entry in entries] == [
        "tpreliminar",
        "a1",
        "ci",
        "a2",
    ]
    assert entries[0].title == "TITULO PRELIMINAR"
    mapped = boe_legal.find_article_in_index(entries, "2")
    assert mapped is not None
    assert mapped.block_id == "a2"
    assert mapped.hierarchy == "TITULO PRELIMINAR › CAPITULO I"
    assert boe_legal.find_article_in_index(entries, "a12") is None


def test_parse_indice_rejects_bad_status_and_garbage():
    bad = INDICE_XML.replace(b"<code>200</code>", b"<code>400</code>")
    with pytest.raises(boe_legal.BOEError, match="indice request failed"):
        boe_legal.parse_indice(bad)
    with pytest.raises(boe_legal.BOEError, match="invalid indice XML"):
        boe_legal.parse_indice(b"<bad")
    with pytest.raises(boe_legal.BOEError, match="has no bloques"):
        boe_legal.parse_indice(
            b"<response><status><code>200</code></status><data></data></response>"
        )


def test_light_article_request_sequence_and_hierarchy(tools):
    t, fake = tools
    fake.requests.clear()
    out = run(t.boe_get_article("BOE-A-2004-12700", "2"))
    assert "**Norma BOE-A-2004-12700 (BOE-A-2004-12700) · Articulo 2**" in out
    assert "(TITULO PRELIMINAR › CAPITULO I)" in out
    assert "El arrendamiento urbano y la vivienda." in out
    assert len(fake.requests) == 3
    assert fake.requests[0].endswith("/metadatos")
    assert fake.requests[1].endswith("/texto/indice")
    assert fake.requests[2].endswith("/texto/bloque/a2")
    # The light path does not populate the full-norm LRU cache.
    assert not t._remote_cache and t._remote_cache_bytes == 0
    run(t.boe_get_article("BOE-A-2004-12700", "2"))
    assert len(fake.requests) == 6


def test_light_article_falls_back_to_bundle_when_unmappable(tools):
    t, fake = tools
    fake.indice_xml = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b"<response><status><code>200</code><text>ok</text></status><data>"
        b"<bloque><id>tpreliminar</id><titulo>TITULO PRELIMINAR</titulo></bloque>"
        b"<bloque><id>ci</id><titulo>CAPITULO I</titulo></bloque>"
        b"</data></response>"
    )
    fake.requests.clear()
    out = run(t.boe_get_article("BOE-A-2004-12701", "2"))
    assert "El arrendamiento urbano y la vivienda." in out
    assert len(fake.requests) == 3
    assert fake.requests[0].endswith("/metadatos")
    assert fake.requests[1].endswith("/texto/indice")
    assert fake.requests[2].endswith("/id/BOE-A-2004-12701")
    assert len(t._remote_cache) == 1
    # The fallback cached the full norm: the next lookup is served from it.
    run(t.boe_get_article("BOE-A-2004-12701", "2"))
    assert len(fake.requests) == 3


def test_light_article_unmappable_and_unknown_falls_back_to_article_error(tools):
    t, fake = tools
    fake.requests.clear()
    out = run(t.boe_get_article("BOE-A-2004-12702", "999"))
    assert out.startswith("Error: article '999' not found")
    assert 'Examples: "Articulo 1"' in out
    assert len(fake.requests) == 3
    assert fake.requests[2].endswith("/id/BOE-A-2004-12702")


def test_light_article_fetch_errors_are_wrapped(tools):
    t, fake = tools
    fake.fail_indice = True
    out = run(t.boe_get_article("BOE-A-2004-12703", "1"))
    assert out.startswith("Error: could not fetch BOE id 'BOE-A-2004-12703'")
    assert "503" in out

    fake.fail_indice = False
    fake.fail_blocks.add("a1")
    out = run(t.boe_get_article("BOE-A-2004-12703", "1"))
    assert out.startswith("Error: could not fetch BOE id 'BOE-A-2004-12703'")
    assert "503" in out

    fake.not_in_force.add("BOE-A-2004-12704")
    out = run(t.boe_get_article("BOE-A-2004-12704", "1"))
    assert out.startswith("Error: BOE id 'BOE-A-2004-12704' is not consolidated and in force")
    assert "vigencia_agotada=S" in out
