"""HTML entities must come out decoded in body and header.

ISSUES: ``&#x2022;`` survived because ``handle_charref`` did ``int(name)``,
which cannot parse the ``x`` prefix, so hex references fell into the
``except`` branch and were emitted verbatim. Named entities outside the small
hand-written map (``&copy;``) survived for the same reason. The metadata
helpers never unescaped at all, so ``<title>``/``<meta>`` kept ``&#39;`` and
``&amp;`` in the header.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smart_fetch_url import Tools, _skimmd_parse


def render(html: str) -> str:
    return _skimmd_parse(html, base_url="https://example.com/page", strip_external=False)


# ── body ──────────────────────────────────────────────────────────────


def test_hex_character_reference_is_decoded():
    assert "Bullet \u2022 dot" in render("<p>Bullet &#x2022; dot</p>")


def test_decimal_character_reference_is_decoded():
    assert "It's" in render("<p>It&#39;s</p>")


def test_named_reference_is_decoded():
    assert "A & B" in render("<p>A &amp; B</p>")


def test_named_reference_outside_the_old_map_is_decoded():
    assert "\u00a9 2026" in render("<p>&copy; 2026</p>")


def test_unknown_entity_is_left_alone():
    assert "&bogus;" in render("<p>&bogus;</p>")


def test_entities_in_alt_attributes_are_decoded():
    out = render('<p><img src="/x.png" alt="A &amp; B &#x2022;"></p>')
    assert "![A & B \u2022](" in out, out


# ── header ────────────────────────────────────────────────────────────


def test_title_is_unescaped():
    html = "<html><head><title>It&#39;s &amp; more &#x2022;</title></head></html>"
    assert Tools()._extract_title(html) == "It's & more \u2022"


def test_meta_is_unescaped():
    html = '<meta property="og:title" content="A &amp; B &#39;quoted&#39;">'
    assert Tools()._extract_meta(html, "og:title") == "A & B 'quoted'"


def test_meta_content_first_is_unescaped():
    html = '<meta content="Tom &amp; Jerry" name="author">'
    assert Tools()._extract_meta(html, "author") == "Tom & Jerry"


def test_strip_html_unescapes_entities():
    assert Tools()._strip_html("<p>a &amp; b &#39;c&#39; &#x2022;</p>") == "a & b 'c' \u2022"
