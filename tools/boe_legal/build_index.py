#!/usr/bin/env python3
"""Pre-build the boe_legal index for deployment.

Run it once, inside the Open WebUI container (or any host with Python 3 and
httpx), pointing at the tool cache directory:

    python build_index.py --dest /app/backend/data/cache/tools/<tool_id>

It writes ``boe_index.db`` and ``boe_synonyms.json`` into ``--dest``. With the
index already there, the tool starts warm: the first agent call reads the local
database instead of triggering the one-time download (~5 s, 25 requests).
"""

import argparse
import asyncio
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import boe_legal


def build(dest: Path, *, timeout_ms: int = boe_legal.DEFAULT_TIMEOUT_MS) -> dict:
    """Build the index into ``dest`` (database + synonym lexicon)."""
    dest.mkdir(parents=True, exist_ok=True)
    db_path = dest / boe_legal.INDEX_FILENAME

    async def run() -> dict:
        async with boe_legal._http_client(timeout_ms) as client:
            return await boe_legal.ensure_index(db_path, client)

    summary = asyncio.run(run())
    synonyms_src = Path(__file__).resolve().parent / boe_legal.SYNONYMS_FILENAME
    if synonyms_src.exists():
        shutil.copyfile(synonyms_src, dest / boe_legal.SYNONYMS_FILENAME)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dest",
        required=True,
        type=Path,
        help="cache directory, e.g. <DATA_DIR>/cache/tools/<tool_id>",
    )
    parser.add_argument(
        "--timeout-ms", type=int, default=boe_legal.DEFAULT_TIMEOUT_MS
    )
    args = parser.parse_args(argv)
    summary = build(args.dest, timeout_ms=args.timeout_ms)
    if summary.get("built"):
        print(
            f"built {summary['built']} norms "
            f"({summary.get('indexed', 0)} in force) into {args.dest}"
        )
    else:
        print(f"index already up to date in {args.dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
