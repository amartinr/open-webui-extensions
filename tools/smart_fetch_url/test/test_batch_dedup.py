"""Batch dedupe — the same URL in one batch is fetched once.

Motivation (CACHE.md §D9): batch cache writes are fire-and-forget, so a
duplicate URL inside the same ``smart_fetch_url`` call can never be served
from the cache — without dedupe it is one upstream request per occurrence.
The output keeps a block per input slot (the ``[i/N]`` labels are how the
agent refers to results), but every occurrence after the first is a stub
pointing at the slot that actually fetched it, and it emits no citation.

The ``_fetch_with_fingerprint`` override keeps these tests off the network
and off curl_cffi: only the batch plumbing (dedupe, labels, truncation,
citations) is under test.
"""

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import smart_fetch_url as sf
from smart_fetch_url import FetchResult, Tools

_ARTICLE_HTML = (
    "<html><head><title>Dedupe fixture</title></head><body><article><p>"
    + "lorem ipsum dolor sit amet consectetur adipiscing elit " * 20
    + "</p></article></body></html>"
)


class _RecordingTools(Tools):
    """Tools whose fetch is recorded instead of performed."""

    def __init__(self, status_code: int = 200):
        super().__init__()
        self.fetched: list[str] = []
        self._status_code = status_code

    async def _fetch_with_fingerprint(self, **kwargs):
        url = kwargs["url"]
        self.fetched.append(url)
        return FetchResult(
            raw_html=_ARTICLE_HTML,
            final_url=url,
            status_code=self._status_code,
            content_type="text/html; charset=utf-8",
            resp_headers={},
            raw_bytes=None,
        )


class _Emitter:
    def __init__(self):
        self.events: list[dict] = []

    async def __call__(self, event):
        self.events.append(event)

    @property
    def sources(self) -> list[dict]:
        return [e for e in self.events if e.get("type") == "source"]


def _run(urls, fmt="markdown", emitter=None):
    """Run one batch against a recording tool; return (output, fetched URLs)."""

    async def scenario():
        tools = _RecordingTools()
        real_root = sf._cache_root
        sf._cache_root = lambda tool_id=None: Path(tempfile.mkdtemp()) / "cache"
        try:
            out = await tools.smart_fetch_url(
                urls, format=fmt, __event_emitter__=emitter
            )
            await sf._drain_pending_writes()
            return out, list(tools.fetched)
        finally:
            sf._cache_root = real_root
            await tools._aclose()
            await sf._cache_sweep_stop()

    return asyncio.run(scenario())


def test_duplicate_urls_fetched_once():
    url = "https://example.com/a"
    out, fetched = _run([url, url])
    assert fetched == [url], "the duplicate must not reach the network"
    assert out.count("## [") == 2, "one labeled block per input slot"
    assert "Duplicate of [1/2]" in out
    assert "> Status: HTTP 200 OK" in out


def test_duplicates_compare_after_url_normalization():
    """Fragment/`case` differences are the same page — dedupe them."""
    out, fetched = _run(
        ["https://example.com/a", "https://EXAMPLE.com/a#section"]
    )
    assert fetched == ["https://example.com/a"]
    assert "Duplicate of [1/2]" in out


def test_query_strings_are_not_deduped():
    """Different query strings are different resources."""
    _, fetched = _run(
        ["https://example.com/?page=1", "https://example.com/?page=2"]
    )
    assert len(fetched) == 2


def test_distinct_urls_are_both_fetched():
    out, fetched = _run(["https://example.com/a", "https://example.com/b"])
    assert fetched == ["https://example.com/a", "https://example.com/b"]
    assert "Duplicate" not in out


def test_third_copy_points_at_the_first_slot():
    url = "https://example.com/a"
    out, fetched = _run([url, "https://example.com/b", url])
    assert fetched == [url, "https://example.com/b"]
    assert "Duplicate of [1/3]" in out


def test_duplicates_emit_no_citation():
    url = "https://example.com/a"
    emitter = _Emitter()
    _run([url, url], emitter=emitter)
    assert len(emitter.sources) == 1, "one source, not one per occurrence"
    assert emitter.sources[0]["data"]["source"]["id"] == url


def test_duplicate_stub_is_json_for_json_format():
    url = "https://example.com/a"
    out, fetched = _run([url, url], fmt="json")
    assert fetched == [url]
    stub = out.split("## [2/2]")[1]
    assert '"Status": "Duplicate of [1/2]' in stub
