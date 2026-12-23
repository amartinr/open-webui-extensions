"""Live BOE smoke tests. Skipped unless BOE_LIVE=1; at most 3 HTTP requests."""

import asyncio
import os
from datetime import date

import httpx
import pytest

import boe_legal

pytestmark = pytest.mark.skipif(
    os.environ.get("BOE_LIVE") != "1",
    reason="set BOE_LIVE=1 to run the live BOE checks",
)

CE_ID = "BOE-A-1978-31229"


def _run(coro):
    return asyncio.run(coro)


def test_live_ce_metadatos_is_in_force():
    async def main():
        async with boe_legal._http_client(20000) as client:
            return await boe_legal._get_xml(client, boe_legal.metadatos_url(CE_ID))

    xml = _run(main())
    meta = boe_legal.parse_metadatos(xml, "CE")
    assert meta.boe_id == CE_ID
    assert meta.in_force is True
    assert meta.updated_iso


def test_live_ce_article_12_block():
    async def main():
        async with boe_legal._http_client(20000) as client:
            return await boe_legal._get_xml(
                client, boe_legal.bloque_url(CE_ID, "a12")
            )

    blocks = boe_legal.parse_texto(_run(main()), today=date.today())
    assert len(blocks) == 1
    assert "dieciocho" in blocks[0].text
    assert blocks[0].title.lower().startswith("art")


def test_live_ce_full_text_parses_into_blocks():
    async def main():
        async with boe_legal._http_client(30000) as client:
            return await boe_legal._get_xml(client, boe_legal.texto_url(CE_ID))

    blocks = boe_legal.parse_texto(_run(main()), today=date.today())
    assert len(blocks) > 150
    assert any(b.block_id == "a12" for b in blocks)
