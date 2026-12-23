"""Output budget and formatting helpers (offline)."""

import boe_legal


def test_resolve_max_chars_precedence_and_ceiling():
    assert boe_legal.resolve_max_chars(100, 200, 300) == 100
    assert boe_legal.resolve_max_chars(None, 200, 300) == 200
    assert boe_legal.resolve_max_chars(None, None, 300) == 300
    assert boe_legal.resolve_max_chars(None, None, None) == boe_legal.DEFAULT_MAX_CHARS
    assert boe_legal.resolve_max_chars("", None, 300) == 300
    assert boe_legal.resolve_max_chars(0, None, 300) == boe_legal.MAX_OUTPUT_CHARS
    assert boe_legal.resolve_max_chars(-5, None, 300) == boe_legal.MAX_OUTPUT_CHARS
    assert boe_legal.resolve_max_chars(999999, None, 300) == boe_legal.MAX_OUTPUT_CHARS
    assert boe_legal.resolve_max_chars("garbage", None, 300) == 300


def test_fit_output_leaves_short_text_untouched():
    assert boe_legal.fit_output("hola", 100) == "hola"


def test_fit_output_truncates_with_marker_within_budget():
    text = "x" * 1000
    out = boe_legal.fit_output(text, 200)
    assert len(out) <= 200
    assert out.startswith("Size: ")
    assert out.endswith("(truncated)\n" + "x" * (len(out) - out.index("\n") - 1))
    delivered = int(out.split()[1])
    assert delivered == len(out) - out.index("\n") - 1
    assert "of 1000" in out
    assert "max_chars" not in out  # no retry hint


def test_fit_output_respects_tiny_budget():
    out = boe_legal.fit_output("x" * 100, 10)
    assert len(out) <= 10


def test_iso_from_raw():
    assert boe_legal._iso_from_raw("20261104T091715Z") == "2026-11-04"
    assert boe_legal._iso_from_raw("19740729") == "1974-07-29"
    assert boe_legal._iso_from_raw("") == ""


def _info():
    return boe_legal.NormInfo("CC", "BOE-A-1889-4763", "Código Civil", "2026-09-07",
                              "https://www.boe.es/buscar/act.php?id=BOE-A-1889-4763")


def test_format_article_block_header_and_markers():
    out = boe_legal.format_article_block(
        _info(), "Art 231", "TÍTULO IV", "Texto del artículo.",
        derogado=True, upcoming="20270101",
    )
    first = out.splitlines()[0]
    assert first.startswith("**Código Civil (CC) · Art 231** (TÍTULO IV) — vigente · act. 2026-09-07")
    assert "[derogado]" in first
    assert "nueva versión desde 2027-01-01" in first
    assert out.endswith("Texto del artículo.")


def test_format_search_output_dedupes_and_lists_sources():
    hit = boe_legal.ArticleHit(
        "BOE-A-1889-4763", "a1", "Art 1", "TÍTULO PRELIMINAR", "Texto.", 0, "", 1.0
    )
    infos = {"BOE-A-1889-4763": _info()}
    out = boe_legal.format_search_output(
        [("primera", [hit]), ("segunda", [hit])], infos
    )
    assert out.count("**Código Civil (CC) · Art 1**") == 1
    assert "Query: primera" in out and "Query: segunda" in out
    assert out.count("BOE-A-1889-4763 · https://www.boe.es/buscar/act.php?id=BOE-A-1889-4763") == 1


def test_format_search_output_empty():
    out = boe_legal.format_search_output([("q", [])], {})
    assert "No articles found" in out
