"""Offset pagination — reading a document past the first window.

The offset is an absolute character index into the *extracted* content (after
base64 stripping), not into the rendered tool string. The cursor (`Next`) is
computed from the body that actually survives ``_fit``, so it never skips
characters that the header or JSON escaping pushed out of the window.

Supported in v1 for a single URL and for the text-like formats:
``skimmd``, ``markdown``, ``txt`` and ``json``. ``html`` and ``raw`` are
rejected because an arbitrary character cut can split tags/entities.
"""

import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import smart_fetch_url as sf
from smart_fetch_url import FetchResult, Tools

_TEXT = "lorem ipsum dolor sit amet consectetur adipiscing elit " * 40
_HTML = (
    "<html><head><title>Offset fixture</title></head><body><article><p>"
    + _TEXT
    + "</p></article></body></html>"
)


class _RecordingTools(Tools):
    """Tools whose fetch returns a fixture instead of touching the network."""

    async def _fetch_with_fingerprint(self, **kwargs):
        url = kwargs["url"]
        return FetchResult(
            raw_html=_HTML,
            final_url=url,
            status_code=200,
            content_type="text/html; charset=utf-8",
            resp_headers={},
            raw_bytes=None,
        )


def _call(urls, *, fmt="txt", max_chars=None, offset=0):
    """Run one ``smart_fetch_url`` call against the fixture."""

    async def scenario():
        tools = _RecordingTools()
        real_root = sf._cache_root
        sf._cache_root = lambda tool_id=None: Path(tempfile.mkdtemp()) / "cache"
        try:
            out = await tools.smart_fetch_url(
                urls, format=fmt, max_chars=max_chars, offset=offset
            )
            await sf._drain_pending_writes()
            return out
        finally:
            sf._cache_root = real_root
            await tools._aclose()
            await sf._cache_sweep_stop()

    return asyncio.run(scenario())


def _body(out: str) -> str:
    """Return the content after the metadata block."""
    marker = "\n\n"
    if marker not in out:
        return ""
    return out.split(marker, 1)[1]


def _next(out: str) -> int:
    match = re.search(r"^> Next: (\d+)$", out, re.MULTILINE)
    assert match, out[:400]
    return int(match.group(1))


def _out(**overrides) -> str:
    kwargs = dict(
        url="https://example.com/x",
        final_url="https://example.com/x",
        title="",
        author="",
        site="",
        language="",
        published="",
        content="",
        format="markdown",
        status_code=200,
    )
    kwargs.update(overrides)
    return Tools()._format_output(**kwargs)


# ── offset normalization ──────────────────────────────────────────────


def test_requested_offset_normalizes():
    assert sf._requested_offset(None) == 0
    assert sf._requested_offset("") == 0
    assert sf._requested_offset("  ") == 0
    assert sf._requested_offset(" 42 ") == 42
    assert sf._requested_offset(42) == 42
    assert sf._requested_offset(-5) == 0
    assert sf._requested_offset("junk") == 0
    assert sf._requested_offset(True) == 0


# ── _prepare_content: absolute window + full total ────────────────────


def test_prepare_content_offset_uses_absolute_indices():
    returned, total = Tools._prepare_content("abcdefghij", 3, offset=2)
    assert returned == "cde"
    assert total == 10


def test_prepare_content_offset_past_end_is_empty():
    for offset in (10, 11, 10_000):
        returned, total = Tools._prepare_content("abcdefghij", 3, offset=offset)
        assert returned == ""
        assert total == 10


def test_prepare_content_offset_zero_is_todays_behavior():
    content = "x" * 100
    assert Tools._prepare_content(content, 10) == Tools._prepare_content(
        content, 10, offset=0
    )


# ── cursor fields ─────────────────────────────────────────────────────


def test_text_offset_carries_offset_size_and_next():
    out = _out(content="x" * 100, total_chars=1000, offset=100)
    assert "> Offset: 100" in out
    assert "> Size: 100 of 1000 (truncated)" in out
    assert "> Next: 200" in out
    assert "EOF" not in out


def test_eof_with_empty_body_still_reports_total():
    out = _out(content="", total_chars=100, offset=100)
    assert "> Offset: 100" in out
    assert "> Total: 100" in out
    assert "> EOF: true" in out
    assert "> Next:" not in out


def test_offset_past_end_is_eof_not_an_error():
    out = _out(content="", total_chars=100, offset=150)
    assert "> Status: HTTP 200 OK" in out
    assert "> Offset: 150" in out
    assert "> Total: 100" in out
    assert "> EOF: true" in out


def test_offset_zero_equals_omitting_the_argument():
    without = _out(content="x" * 100, total_chars=1000)
    with_zero = _out(content="x" * 100, total_chars=1000, offset=0)
    assert without == with_zero
    assert "> Offset:" not in with_zero
    assert "> Next:" not in with_zero
    assert "> EOF:" not in with_zero


def test_first_truncated_page_does_not_invite_continuation():
    out = _out(content="x" * 100, total_chars=1000)
    assert "> Size: 100 of 1000 (truncated)" in out
    assert "> Next:" not in out
    assert "> Offset:" not in out
    assert "> EOF:" not in out


def test_json_offset_fields():
    payload = json.loads(
        _out(content="x" * 100, total_chars=1000, offset=100, format="json")
    )
    assert payload["Offset"] == "100"
    assert payload["Next"] == "200"
    assert payload["Size"].startswith("100 of 1000")


def test_json_next_uses_the_unescaped_body_length():
    payload = json.loads(
        _out(
            content="\t" * sf.MAX_OUTPUT_CHARS,
            total_chars=100_000,
            offset=100,
            format="json",
        )
    )
    assert payload["Next"] == str(100 + len(payload["content"]))
    assert len(payload["content"]) < sf.MAX_OUTPUT_CHARS


def test_html_does_not_advertise_an_unsupported_cursor():
    out = _out(content="x" * 100, total_chars=1000, format="html")
    assert "(truncated)" in out
    assert "> Next:" not in out
    assert "> Offset:" not in out


def test_no_progress_is_reported_instead_of_looping():
    out = _out(content="", total_chars=100, offset=10)
    assert "> Offset: 10" in out
    assert "> EOF: false" in out
    assert "> Note: content could not be returned at this offset" in out
    assert "> Next:" not in out


def test_next_uses_the_rendered_body_not_max_chars():
    """``_fit`` trims the body for the header; Next must follow the body."""
    content = "x" * sf.MAX_OUTPUT_CHARS
    out = _out(content=content, total_chars=sf.MAX_OUTPUT_CHARS * 2, offset=100)
    body = _body(out)
    next_offset = _next(out)
    assert len(body) < sf.MAX_OUTPUT_CHARS
    assert next_offset == 100 + len(body), (next_offset, len(body))
    assert next_offset != 100 + sf.MAX_OUTPUT_CHARS


# ── end-to-end: pages concatenate back to the full text ───────────────


def _paginate(fmt: str, *, page_size: int = 300) -> list[str]:
    """Read a fixture to EOF through the public, opt-in offset interface."""
    pages: list[str] = []
    offset = 0
    for _ in range(50):
        page = _call(
            ["https://example.com/a"], fmt=fmt, max_chars=page_size, offset=offset
        )
        pages.append(_body(page))
        header = page.split("\n\n", 1)[0]
        if "(truncated)" not in header:
            return pages
        if offset == 0:
            # Pagination is opt-in: the first response has no Next. The
            # delivered count in Size is the safe starting offset.
            offset = int(re.search(r"^> Size: (\d+)", page, re.MULTILINE).group(1))
        else:
            match = re.search(r"^> Next: (\d+)$", page, re.MULTILINE)
            if not match:
                return pages
            offset = int(match.group(1))
    raise AssertionError("pagination did not reach EOF")


# ── end-to-end: pages concatenate back to the full text ───────────────


def test_public_pages_reconstruct_the_full_text():
    full = _body(_call(["https://example.com/a"], max_chars=sf.MAX_OUTPUT_CHARS))
    pages = _paginate("txt")
    assert "".join(pages) == full
    assert len(pages) > 1


def test_public_skimmd_pages_reconstruct_the_full_text():
    full = _body(
        _call(["https://example.com/a"], fmt="skimmd", max_chars=sf.MAX_OUTPUT_CHARS)
    )
    pages = _paginate("skimmd")
    assert "".join(pages) == full
    assert len(pages) > 1


def test_public_rejects_offset_for_html_and_raw():
    for fmt in ("html", "raw"):
        out = _call(["https://example.com/a"], fmt=fmt, offset=10)
        assert "offset pagination is not supported" in out
        assert "HTTP" not in out


def test_public_rejects_offset_for_a_batch():
    out = _call(
        ["https://example.com/a", "https://example.com/b"],
        offset=10,
    )
    assert "only supported for a single URL" in out
    assert "HTTP" not in out


def test_batch_does_not_advertise_a_cursor():
    out = _call(
        ["https://example.com/a", "https://example.com/b"],
        max_chars=100,
    )
    assert "HTTP 200 OK" in out
    assert "> Next:" not in out
    assert "> Offset:" not in out
