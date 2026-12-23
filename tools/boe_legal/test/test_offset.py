"""Offset pagination: reading content in character windows (offline)."""

import asyncio

import httpx
import pytest

import boe_legal
from helpers import FakeBOE, build_index

_MARKERS = ("Offset: ", "Size: ", "Total: ", "EOF: ")


def _split_markers(out: str) -> tuple[dict[str, str], str]:
    """Split a paginated result into its leading markers and remaining body."""
    lines = out.splitlines()
    markers: dict[str, str] = {}
    idx = 0
    while idx < len(lines) and lines[idx].startswith(_MARKERS):
        key, _, value = lines[idx].partition(": ")
        markers[key] = value
        idx += 1
    return markers, "\n".join(lines[idx:])


def _delivered(markers: dict[str, str]) -> int:
    return int(markers["Size"].split()[0])


# ── offset normalization ──────────────────────────────────────────────


def test_requested_offset_normalizes():
    assert boe_legal._requested_offset(None) == 0
    assert boe_legal._requested_offset("") == 0
    assert boe_legal._requested_offset("  ") == 0
    assert boe_legal._requested_offset(" 42 ") == 42
    assert boe_legal._requested_offset(42) == 42
    assert boe_legal._requested_offset(-5) == 0
    assert boe_legal._requested_offset("junk") == 0
    assert boe_legal._requested_offset(True) == 0


# ── fit_paged / fit_content ───────────────────────────────────────────


def test_fit_paged_returns_absolute_window_with_markers():
    out = boe_legal.fit_paged("abcdefghij", 100, offset=2)
    assert out.startswith(
        "Offset: 2\nSize: 8 of 10 (truncated)\nEOF: true\ncdefghij"
    )
    assert "Next" not in out


def test_fit_paged_offset_zero_behaves_like_fit_content():
    content = "abcd"
    assert boe_legal.fit_paged(content, 100, offset=0) == content
    assert "Offset" not in boe_legal.fit_paged(content, 100, offset=0)


def test_fit_paged_offset_past_end_is_eof_not_an_error():
    out = boe_legal.fit_paged("abcdefghij", 100, offset=50)
    markers, body = _split_markers(out)
    assert markers["Offset"] == "50"
    assert markers["Total"] == "10"
    assert markers["EOF"] == "true"
    assert body == ""
    assert "Next" not in out


def test_fit_paged_no_progress_reports_eof_false():
    out = boe_legal.fit_paged("x" * 100, 32, offset=10)
    markers, _body = _split_markers(out)
    assert markers["Offset"] == "10"
    assert markers["Total"] == "100"
    assert markers["EOF"] == "false"
    assert len(out) <= 32


def test_fit_paged_pages_reconstruct_the_full_content():
    content = "".join(str(i % 10) for i in range(1000))
    pages: list[str] = []
    offset = 0
    first = boe_legal.fit_content(content, 200)
    markers, body = _split_markers(first)
    pages.append(body)
    assert _delivered(markers) == len(body)
    offset = len(body)
    for _ in range(50):
        page = boe_legal.fit_paged(content, 200, offset=offset)
        markers, body = _split_markers(page)
        assert markers["Offset"] == str(offset)
        assert "Next" not in page
        pages.append(body)
        assert len(page) <= 200
        if markers.get("EOF") == "true":
            break
        offset += len(body)
        assert offset <= len(content)
    else:
        raise AssertionError("pagination did not reach EOF")
    assert "".join(pages) == content


def test_fit_content_keeps_prefix_and_suffix_out_of_the_offset_space():
    content = "x" * 500
    out = boe_legal.fit_content(
        content, 300, prefix="HEADER", separator="\n", suffix="\nFOOTER"
    )
    markers, rest = _split_markers(out)
    assert rest.startswith("HEADER\n")
    assert rest.endswith("\nFOOTER")
    window = rest[len("HEADER\n") : -len("\nFOOTER")]
    assert _delivered(markers) == len(window)
    assert len(out) <= 300
    assert markers["Size"].endswith("of 500 (truncated)")


# ── method-level integration ──────────────────────────────────────────


def _info():
    return boe_legal.NormInfo(
        "CC",
        "BOE-A-1889-4763",
        "Código Civil",
        "2026-09-07",
        "https://www.boe.es/buscar/act.php?id=BOE-A-1889-4763",
    )


def test_format_article_output_paginates_the_full_text():
    text = "".join(str(i % 10) for i in range(900))
    info = _info()
    out = boe_legal.format_article_output(
        info, "Art 1", "TITULO I", text, max_chars=400
    )
    markers, rest = _split_markers(out)
    header, window = rest.split("\n", 1)
    assert header.startswith("**Código Civil (CC) · Art 1**")
    assert window == text[:_delivered(markers)]
    assert len(out) <= 400
    offset = _delivered(markers)
    seen = [window]
    for _ in range(50):
        page = boe_legal.format_article_output(
            info, "Art 1", "TITULO I", text, max_chars=400, offset=offset
        )
        markers, rest = _split_markers(page)
        header, window = rest.split("\n", 1)
        assert header.startswith("**Código Civil (CC) · Art 1**")
        assert len(page) <= 400
        seen.append(window)
        if markers.get("EOF") == "true":
            break
        offset += _delivered(markers)
    else:
        raise AssertionError("pagination did not reach EOF")
    assert "".join(seen) == text


def test_format_search_output_paginates_body_and_keeps_the_footer():
    hit = boe_legal.ArticleHit(
        "BOE-A-1889-4763",
        "a1",
        "Art 1",
        "TITULO I",
        "".join(str(i % 10) for i in range(3000)),
        0,
        "",
        1.0,
    )
    infos = {"BOE-A-1889-4763": _info()}
    full = boe_legal.format_search_output([("", [hit])], infos)
    body, footer = full.split("\n---\n", 1)
    pages: list[str] = []
    offset = 0
    for _ in range(50):
        page = boe_legal.format_search_output(
            [("", [hit])], infos, max_chars=500, offset=offset
        )
        assert len(page) <= 500
        assert footer in page and "Next" not in page
        rest = page.split("\n---\n", 1)[0]
        markers, body_window = _split_markers(rest)
        pages.append(body_window)
        if markers.get("EOF") == "true":
            break
        offset += _delivered(markers)
    else:
        raise AssertionError("pagination did not reach EOF")
    assert "".join(pages) == body


@pytest.fixture()
def tools(tmp_path, monkeypatch):
    fake = FakeBOE()
    build_index(tmp_path, monkeypatch, fake)
    return boe_legal.Tools(), fake


def run(coro):
    return asyncio.run(coro)


def test_get_article_offset_pages_through_the_index(tools):
    t, _ = tools
    long_text = " ".join(f"palabra{i}" for i in range(600))
    conn = boe_legal._connect(boe_legal._db_path())
    try:
        conn.execute(
            "UPDATE blocks SET text = ? WHERE norm_id = ? AND block_id = 'a1'",
            (long_text, "BOE-A-1889-4763"),
        )
        conn.commit()
    finally:
        conn.close()

    # offset=0 returns the full first window with a content-based Size marker
    first = run(t.boe_get_article("CC", "1", max_chars=400))
    markers, rest = _split_markers(first)
    header, window = rest.split("\n", 1)
    assert header.startswith("**Código Civil (CC) · Articulo 1**")
    assert window == long_text[:_delivered(markers)]
    assert len(first) <= 400
    assert first == run(
        t.boe_get_article("CC", "1", max_chars=400, offset=0)
    )
    assert run(t.boe_get_article("CC", "1", max_chars=400, offset="junk")) == first

    pages = [window]
    offset = _delivered(markers)
    for _ in range(50):
        page = run(t.boe_get_article("CC", "1", max_chars=400, offset=offset))
        markers, rest = _split_markers(page)
        header, window = rest.split("\n", 1)
        assert header.startswith("**Código Civil (CC) · Articulo 1**")
        assert len(page) <= 400 and "Next" not in page
        pages.append(window)
        if markers.get("EOF") == "true":
            break
        offset += _delivered(markers)
    else:
        raise AssertionError("pagination did not reach EOF")
    assert "".join(pages) == long_text


def test_get_article_offset_past_end(tools):
    t, _ = tools
    out = run(t.boe_get_article("CC", "1", offset=100000))
    markers, _body = _split_markers(out)
    assert markers["Offset"] == "100000"
    assert markers["Total"] == "43"
    assert markers["EOF"] == "true"
    assert "Error" not in out


def test_get_toc_offset_pages_through_the_headings(tools):
    t, _ = tools
    full = run(t.boe_get_toc("CC", max_chars=0))
    header, body = full.split("\n\n", 1)
    pages: list[str] = []
    offset = 0
    for _ in range(20):
        page = run(t.boe_get_toc("CC", max_chars=140, offset=offset))
        assert len(page) <= 140
        markers, rest = _split_markers(page)
        assert rest.startswith(header + "\n\n")
        window = rest[len(header + "\n\n") :]
        pages.append(window)
        if markers.get("EOF") == "true":
            break
        offset += _delivered(markers)
    else:
        raise AssertionError("pagination did not reach EOF")
    assert "".join(pages) == body


def test_search_offset_pages_through_hits_and_keeps_citations(tools):
    t, _ = tools
    full = run(t.boe_search("mayoria de edad", norms=["CC", "CP"], limit=3))
    assert "\n---\n" in full
    body, footer = full.split("\n---\n", 1)
    pages: list[str] = []
    offset = 0
    for _ in range(20):
        page = run(
            t.boe_search(
                "mayoria de edad",
                norms=["CC", "CP"],
                limit=3,
                max_chars=260,
                offset=offset,
            )
        )
        assert len(page) <= 260
        assert footer in page and "Next" not in page
        rest = page.split("\n---\n", 1)[0]
        markers, window = _split_markers(rest)
        pages.append(window)
        if markers.get("EOF") == "true":
            break
        offset += _delivered(markers)
    else:
        raise AssertionError("pagination did not reach EOF")
    assert "".join(pages) == body


def test_offset_does_not_break_remote_articles_or_toc(tools):
    t, fake = tools
    unindexed = "BOE-A-2004-12676"
    fake.requests.clear()
    out = run(t.boe_get_article(unindexed, "1", offset=5))
    markers, rest = _split_markers(out)
    assert markers["Offset"] == "5"
    assert "yoria de edad" in out and "La mayoria de edad" not in out
    assert len(fake.requests) == 3  # metadatos + indice + bloque
    toc = run(t.boe_get_toc(unindexed, offset=1))
    assert "Offset: 1" in toc and "Norma BOE-A-2004-12676" in toc
    assert len(fake.requests) == 4  # toc fetches the full bundle
