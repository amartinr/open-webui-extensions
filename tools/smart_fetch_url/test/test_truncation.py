"""Truncation marker — does the output tell the agent that content was cut?

ISSUES.md #3: ``Size`` used to report the length *after* ``max_chars``, so a
truncated result was indistinguishable from a genuinely short page. The agent
either retried for nothing (page was complete) or gave up on content that a
larger ``max_chars`` would have returned. The marker adds the pre-cut total:

    > Size: 16384 of 212053 (truncated — re-call with max_chars=212053 for the full text)

Covered here: the marker itself (text/JSON), its absence when nothing was
cut, the measurement order (base64 stripped *before* measuring, so data URIs
never inflate ``Size`` or fake a truncation), the three truncation sites in
``_execute_fetch`` (documents / skimmd / text) and the batch cap that drops
whole results.
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import smart_fetch_url as sf
from smart_fetch_url import FetchResult, Tools

_LONG_TEXT = "lorem ipsum dolor sit amet consectetur adipiscing elit " * 40


def _out(**overrides) -> str:
    """Call ``_format_output`` with the test defaults, overridable."""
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


# ── the marker itself ─────────────────────────────────────────────────


def test_marker_reports_returned_and_total():
    out = _out(content="x" * 100, total_chars=5000)
    assert "> Size: 100 of 5000 (truncated" in out
    assert "max_chars=5000" in out


def test_no_marker_when_nothing_was_cut():
    assert "truncated" not in _out(content="x" * 100, total_chars=100)
    assert "> Size: 100" in _out(content="x" * 100, total_chars=100)
    # A caller that does not report a total keeps the old shape.
    assert "> Size: 100" in _out(content="x" * 100)


def test_no_size_on_error():
    out = _out(
        content="",
        status_code=0,
        error={"error_type": "timeout", "message": "The operation timed out"},
    )
    assert "Size:" not in out


def test_json_format_carries_the_marker():
    payload = json.loads(_out(content="x" * 100, format="json", total_chars=900))
    assert payload["Size"].startswith("100 of 900")
    assert "truncated" in payload["Size"]
    assert payload["content"] == "x" * 100


# ── measurement order: strip base64, then measure, then truncate ──────


def test_prepare_content_strips_before_measuring():
    data_uri = "![i](data:image/png;base64," + "A" * 500 + ")"
    content = "head " + data_uri + " tail"
    returned, total = Tools._prepare_content(content, 10_000)
    assert len(content) > len(returned), "base64 was stripped"
    assert total == len(returned), "total is measured after the strip"
    assert "data:image" not in returned


def test_prepare_content_truncates_last():
    returned, total = Tools._prepare_content(_LONG_TEXT, 100)
    assert returned == _LONG_TEXT[:100]
    assert total == len(_LONG_TEXT)


def test_prepare_content_enforces_hard_ceiling():
    """A huge requested cap (model argument or valve) cannot exceed the limit."""
    content = "x" * (sf.MAX_OUTPUT_CHARS + 5_000)
    returned, total = Tools._prepare_content(content, 10_000_000)
    assert len(returned) == sf.MAX_OUTPUT_CHARS
    assert total == len(content)


def test_metadata_fields_are_bounded():
    """Page-derived <title>/<meta> values cannot flood the header."""
    out = _out(title="T" * (sf.MAX_METADATA_FIELD_CHARS + 100))
    assert "T" * (sf.MAX_METADATA_FIELD_CHARS + 100) not in out
    assert "…" in out
    # The clip must land *on* the limit: the ellipsis is part of the budget.
    assert len(Tools._clip_metadata("T" * 600)) == sf.MAX_METADATA_FIELD_CHARS
    assert len(Tools._clip_metadata("T" * 500)) == sf.MAX_METADATA_FIELD_CHARS


def test_character_valves_render_as_text_boxes():
    """No ``input.type = "range"``: Open WebUI's slider cannot express the bounds.

    With ``minimum: 1`` and ``step: 1024`` the only reachable values were
    ``1 + k*1024``, so neither the default (16,384) nor the ceiling (65,535)
    was valid: the number input went ``stepMismatch`` and the valves form
    refused to submit. A plain text box forwards the digits untouched.
    """
    admin = Tools.Valves.model_json_schema()["properties"]
    user = Tools.UserValves.model_json_schema()["properties"]

    for spec in (admin["max_chars"], admin["max_batch_chars"], user["max_chars"]):
        assert spec.get("input", {}).get("type") != "range"
        assert "step" not in spec.get("input", {})
        # Valves.svelte picks the text box for any non-``string`` type.
        assert spec.get("type", "integer") != "string"

    # Bounds stay advertised in the schema itself (``ge``/``le``).
    assert admin["max_chars"]["maximum"] == sf.MAX_OUTPUT_CHARS
    assert admin["max_chars"]["minimum"] == 1
    assert admin["max_batch_chars"]["maximum"] == sf.MAX_OUTPUT_CHARS
    user_int = next(
        branch for branch in user["max_chars"]["anyOf"] if branch.get("type") == "integer"
    )
    assert user_int["maximum"] == sf.MAX_OUTPUT_CHARS
    assert user_int["minimum"] == 1

    # Pre-fill for the "Custom" toggle (an empty box would be blocked by
    # the UI's ``required``).
    assert user["max_chars"]["default"] == sf.DEFAULT_MAX_CHARS


def test_text_box_values_are_coerced():
    """A text box submits strings: digits pass, blanks mean "unset"."""
    assert Tools.Valves(max_chars="32768").max_chars == 32768
    assert Tools.Valves(max_chars=" 32768 ").max_chars == 32768
    assert Tools.Valves(max_chars="").max_chars == sf.DEFAULT_MAX_CHARS
    assert Tools.Valves(max_batch_chars="").max_batch_chars == sf.MAX_BATCH_CHARS

    # Optional user valve: a blank box inherits the admin value instead of
    # failing validation (the UI would otherwise send ``""``).
    assert Tools.UserValves(max_chars="").max_chars is None
    assert Tools.UserValves(max_chars="   ").max_chars is None
    assert Tools.UserValves(max_chars="65535").max_chars == sf.MAX_OUTPUT_CHARS
    assert Tools.UserValves(max_chars="1000000").max_chars == sf.MAX_OUTPUT_CHARS


def test_zero_means_the_ceiling():
    """``0``/negative = "do not cut", resolved to the ceiling (65,535).

    The pre-v0.11.7 meaning of 0 ("return everything") is preserved as far as
    the hard ceiling allows. ``None``/blank/non-numeric stay "not specified"
    and fall through to the next layer.
    """
    assert sf._requested_max_chars(0) == sf.MAX_OUTPUT_CHARS
    assert sf._requested_max_chars(-100) == sf.MAX_OUTPUT_CHARS
    assert sf._requested_max_chars("0") == sf.MAX_OUTPUT_CHARS
    assert sf._requested_max_chars(" -5 ") == sf.MAX_OUTPUT_CHARS

    # "not specified" is a different thing.
    assert sf._requested_max_chars(None) is None
    assert sf._requested_max_chars("") is None
    assert sf._requested_max_chars("   ") is None
    assert sf._requested_max_chars("nah") is None
    assert sf._requested_max_chars(True) is None
    assert sf._requested_max_chars(65_535) == 65_535
    assert sf._requested_max_chars(200) == 200

    # Every layer resolves a typed 0 to the ceiling, never to the default.
    assert Tools.Valves(max_chars=0).max_chars == sf.MAX_OUTPUT_CHARS
    assert Tools.Valves(max_chars="0").max_chars == sf.MAX_OUTPUT_CHARS
    assert Tools.Valves(max_chars=-5).max_chars == sf.MAX_OUTPUT_CHARS
    assert Tools.Valves(max_batch_chars=0).max_batch_chars == sf.MAX_BATCH_CHARS
    assert Tools.UserValves(max_chars=0).max_chars == sf.MAX_OUTPUT_CHARS
    assert Tools.UserValves(max_chars=-1).max_chars == sf.MAX_OUTPUT_CHARS

    # A blank box is still "unset", not 0-by-omission.
    assert Tools.UserValves(max_chars="").max_chars is None
    assert Tools.Valves(max_chars="").max_chars == sf.DEFAULT_MAX_CHARS


def test_zero_argument_asks_for_the_ceiling():
    """``max_chars=0`` lifts the cap to 65,535, it does not inherit the valve."""
    tools = _RecordingTools()
    tools.valves.max_chars = 200

    # 0 -> nothing is cut (the page is 2,240 chars, well under the ceiling).
    for asked in (0, -1, "0"):
        out = _call(["https://example.com/a"], max_chars=asked, tools=tools)
        assert "(truncated" not in out, repr(asked)

    # Omitted/blank -> the valve (200) decides.
    for asked in (None, ""):
        out = _call(["https://example.com/a"], max_chars=asked, tools=tools)
        assert "> Size: 200 of " in out, repr(asked)

    # An explicit number still wins over the valve.
    out = _call(["https://example.com/a"], max_chars=50, tools=tools)
    assert "> Size: 50 of " in out


def test_valve_models_clamp_values_above_the_hard_ceiling():
    """Stored/API values above the ceiling are clamped, not accepted raw.

    Clamping (rather than rejecting) keeps an existing tool loadable when a
    pre-v0.11.7 valve already held e.g. 1,000,000 chars.
    """
    assert Tools.Valves(max_chars=sf.MAX_OUTPUT_CHARS + 1).max_chars == sf.MAX_OUTPUT_CHARS
    assert (
        Tools.Valves(max_batch_chars=sf.MAX_OUTPUT_CHARS + 1).max_batch_chars
        == sf.MAX_OUTPUT_CHARS
    )
    assert (
        Tools.UserValves(max_chars=sf.MAX_OUTPUT_CHARS + 1).max_chars
        == sf.MAX_OUTPUT_CHARS
    )

    assert Tools.UserValves(max_chars=None).max_chars is None
    assert Tools.UserValves(max_chars=sf.MAX_OUTPUT_CHARS).max_chars == sf.MAX_OUTPUT_CHARS
    assert Tools.Valves(max_chars="1000000").max_chars == sf.MAX_OUTPUT_CHARS


def test_base64_bytes_never_fake_a_truncation():
    content = "head ![i](data:image/png;base64," + "A" * 500 + ") tail"
    returned, total = Tools._prepare_content(content, 10_000)
    out = _out(content=returned, total_chars=total)
    assert "truncated" not in out
    assert f"> Size: {len(returned)}" in out


# ── the three truncation sites in _execute_fetch ──────────────────────


class _RecordingTools(Tools):
    """Fetches a canned response; nothing leaves the process."""

    def __init__(self, *, html=_LONG_TEXT, content_type="text/html; charset=utf-8",
                 status_code=200, raw_bytes=None):
        super().__init__()
        self._html = html
        self._content_type = content_type
        self._status_code = status_code
        self._raw_bytes = raw_bytes
        self._doc_content = None

    async def _fetch_with_fingerprint(self, **kwargs):
        return FetchResult(
            raw_html=self._html,
            final_url=kwargs["url"],
            status_code=self._status_code,
            content_type=self._content_type,
            resp_headers={},
            raw_bytes=self._raw_bytes,
        )

    async def _extract_document_content(self, url, content_type, raw_bytes):
        return {
            "content": self._doc_content or _LONG_TEXT,
            "title": "doc",
            "author": "",
            "language": "",
            "published": "",
            "word_count": 500,
        }


def _call(urls, fmt="markdown", max_chars=None, tools=None):
    async def scenario():
        t = tools or _RecordingTools()
        real_root = sf._cache_root
        sf._cache_root = lambda tool_id=None: Path(tempfile.mkdtemp()) / "cache"
        try:
            out = await t.smart_fetch_url(urls, format=fmt, max_chars=max_chars)
            await sf._drain_pending_writes()
            return out
        finally:
            sf._cache_root = real_root
            await t._aclose()
            await sf._cache_sweep_stop()

    return asyncio.run(scenario())


def test_text_path_marks_truncation():
    out = _call(["https://example.com/a"], max_chars=200)
    assert "> Size: 200 of " in out
    assert "(truncated" in out, out[:400]


def test_skimmd_path_marks_truncation():
    out = _call(["https://example.com/a"], fmt="skimmd", max_chars=120)
    assert "> Size: 120 of " in out
    assert "(truncated" in out


def test_document_path_marks_truncation():
    tools = _RecordingTools(
        html="", content_type="application/pdf", raw_bytes=b"%PDF-1.4"
    )
    tools._doc_content = "p" * 4000
    out = _call(["https://example.com/doc.pdf"], max_chars=100, tools=tools)
    assert "> Size: 100 of 4000 (truncated" in out


def test_no_marker_when_max_chars_is_generous():
    out = _call(["https://example.com/a"], max_chars=10_000_000)
    assert "(truncated" not in out


def test_raw_path_is_bounded_by_max_chars():
    """``raw`` used to bypass max_chars and return the whole body."""
    out = _call(["https://example.com/a"], fmt="raw", max_chars=200)
    assert "> Size: 200 of " in out
    assert "(truncated" in out
    assert len(out) < 1_000


def test_model_cannot_raise_the_hard_output_ceiling():
    """Asking for a million chars must still be capped."""
    tools = _RecordingTools(html=_LONG_TEXT * 100)
    out = _call(["https://example.com/a"], max_chars=1_000_000, tools=tools)
    assert len(out) <= sf.MAX_OUTPUT_CHARS + 1_000
    assert f"hard limit {sf.MAX_OUTPUT_CHARS:,} chars" in out


def test_format_output_is_a_final_safety_net():
    """Even a caller that forgets ``_prepare_content`` cannot exceed the cap.

    The agent only ever sees the string returned by ``_format_output``, so
    this is the boundary that matters — not how large the internal request or
    the extracted document was.
    """
    content = "x" * (sf.MAX_OUTPUT_CHARS + 10_000)
    out = _out(content=content)
    assert len(out) <= sf.MAX_OUTPUT_CHARS + 1_000
    assert "(truncated" in out
    assert f"hard limit {sf.MAX_OUTPUT_CHARS:,} chars" in out


def test_marker_never_recommends_more_than_the_hard_ceiling():
    out = _out(content="x" * 100, total_chars=sf.MAX_OUTPUT_CHARS + 1)
    assert f"max_chars={sf.MAX_OUTPUT_CHARS}" in out
    assert f"max_chars={sf.MAX_OUTPUT_CHARS + 1}" not in out
    assert "for the full text" not in out


def test_batch_truncation_names_the_omitted_urls():
    """The whole-result cap must say *which* results were dropped."""
    tools = _RecordingTools()
    tools.valves.max_batch_chars = 3000  # fits one ~2.2k result, not two
    out = _call(
        ["https://example.com/one", "https://example.com/two"], tools=tools
    )
    notice, _, results = out.partition("## [")
    assert "1 result(s) omitted" in notice
    assert "https://example.com/two" in notice, "the dropped URL is named"
    assert "https://example.com/one" not in notice
    assert "## [1/2] https://example.com/one" in "## [" + results, "kept"
