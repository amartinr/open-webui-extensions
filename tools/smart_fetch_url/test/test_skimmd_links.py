"""Link resolution in the ``skimmd`` converter.

ISSUES: the converter resolved ``href``/``src`` by concatenating the *whole*
page URL with the attribute. Every root-relative link from a page whose path
was not the site root therefore carried that path again:

    page  http://redlib.private/r/singularity/hot/
    href  /r/singularity/u/Mindrust
    got   http://redlib.private/r/singularity/hot/r/singularity/u/Mindrust
    want  http://redlib.private/r/singularity/u/Mindrust

A page URL with a query string made it worse: the query ended up in the
middle of the path, so the result was not even a valid URL. Resolution now
goes through ``urljoin`` against the page URL.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smart_fetch_url import _skimmd_parse


def render(html: str, base_url: str, *, strip_external: bool = False) -> str:
    return _skimmd_parse(html, base_url=base_url, strip_external=strip_external)


# ── the reported cases ────────────────────────────────────────────────


def test_root_relative_href_does_not_repeat_page_path():
    html = '<p><a href="/r/singularity/u/Mindrust">Mindrust</a></p>'
    out = render(html, "http://redlib.private/r/singularity/hot/")
    assert (
        "[Mindrust](http://redlib.private/r/singularity/u/Mindrust)" in out
    ), out


def test_root_relative_href_on_a_page_without_trailing_slash():
    html = '<p><a href="/r/singularity/u/Mindrust">Mindrust</a></p>'
    out = render(html, "http://redlib.private/r/singularity")
    assert (
        "[Mindrust](http://redlib.private/r/singularity/u/Mindrust)" in out
    ), out


def test_query_string_from_page_url_does_not_leak_into_links():
    html = '<p><a href="/r/wallstreetbets/comments/1yedp7e/">post</a></p>'
    out = render(
        html,
        "http://redlib.private/r/wallstreetbets/search?q=AI&restrict_sr=on&sort=top&t=week",
    )
    assert (
        "[post](http://redlib.private/r/wallstreetbets/comments/1yedp7e/)" in out
    ), out
    assert "search?q=AI" not in out, out


# ── the other forms resolve like a browser ────────────────────────────


def test_path_relative_href_resolves_against_page_directory():
    html = '<p><a href="u/Mindrust">Mindrust</a></p>'
    out = render(html, "http://redlib.private/r/singularity/")
    assert (
        "[Mindrust](http://redlib.private/r/singularity/u/Mindrust)" in out
    ), out


def test_root_relative_path_with_trailing_slash():
    html = '<p><a href="/r/singularity">sub</a></p>'
    out = render(html, "http://redlib.private/r/singularity")
    assert "[sub](http://redlib.private/r/singularity)" in out, out


def test_query_only_href_keeps_the_page_path():
    html = '<p><a href="?page=2">next</a></p>'
    out = render(html, "http://redlib.private/r/wallstreetbets?sort=hot")
    assert (
        "[next](http://redlib.private/r/wallstreetbets?page=2)" in out
    ), out


def test_protocol_relative_href_gets_the_page_scheme():
    html = '<p><a href="//cdn.example.com/a.png">cdn</a></p>'
    out = render(html, "https://example.com/page")
    assert "[cdn](https://cdn.example.com/a.png)" in out, out


def test_absolute_href_is_left_untouched():
    html = '<p><a href="https://other.example/x?y=1">out</a></p>'
    out = render(html, "https://example.com/page")
    assert "[out](https://other.example/x?y=1)" in out, out


def test_fragment_href_is_left_untouched():
    html = '<p><a href="#section">jump</a></p>'
    out = render(html, "https://example.com/page")
    assert "[jump](#section)" in out, out


def test_img_src_uses_the_same_resolution():
    html = '<p><img src="/r/singularity/thumb.png" alt="t"></p>'
    out = render(html, "http://redlib.private/r/singularity/hot/")
    assert (
        "![t](http://redlib.private/r/singularity/thumb.png)" in out
    ), out


def test_resolved_links_stay_internal_for_strip_external():
    # A same-host link must not be mistaken for external just because the
    # page URL had a path prefix.
    html = (
        '<p><a href="/r/singularity/u/Mindrust">Mindrust</a> '
        'and <a href="https://elsewhere.example/x">spam</a></p>'
    )
    out = render(html, "http://redlib.private/r/singularity/hot/", strip_external=True)
    assert (
        "[Mindrust](http://redlib.private/r/singularity/u/Mindrust)" in out
    ), out
    assert "elsewhere.example" not in out, out
