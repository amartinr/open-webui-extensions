#!/usr/bin/env python3
"""Build the boe_legal index at deployment time.

Run it once, inside the Open WebUI container (or any host with Python 3 and
httpx), pointing at the tool cache directory:

    python build_index.py --dest /app/backend/data/cache/tools/<tool_id>

It (re)builds ``boe_index.db`` from the BOE open-data API (one bundled request
per norm: metadatos + texto) and seeds ``boe_synonyms.json`` next to it when
absent. With ``--refresh`` it keeps the existing database in place and only
checks the 25 metadata endpoints, re-indexing the norms whose consolidation
date changed (cron-friendly). The tool itself never creates the database: it
presumes the deployment built it and fails with a clear message when the file
is missing.
"""

import argparse
import asyncio
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import boe_legal


async def _build(db_path: Path, timeout_ms: int) -> dict:
    async with boe_legal._http_client(timeout_ms) as client:
        conn = boe_legal._connect(db_path)
        try:
            boe_legal.reset_index(conn)
            boe_legal.init_index(conn)
            use_fts5 = boe_legal.uses_fts5(conn)
            sem = asyncio.Semaphore(boe_legal.METADATA_CONCURRENCY)
            fetched = list(
                await asyncio.gather(
                    *(
                        boe_legal.fetch_norm_bundle(client, norm, sem=sem)
                        for norm in boe_legal.CORPUS
                    )
                )
            )
            indexed = 0
            for norm, (meta, blocks) in zip(boe_legal.CORPUS, fetched):
                boe_legal.replace_norm(conn, meta, blocks, use_fts5=use_fts5)
                if meta.in_force:
                    indexed += 1
            boe_legal.set_meta(conn, "last_metadata_check_at", boe_legal._now_iso())
            return {
                "built": len(fetched),
                "indexed": indexed,
                "not_in_force": len(fetched) - indexed,
            }
        finally:
            conn.close()


def build(dest: Path, *, timeout_ms: int = boe_legal.DEFAULT_TIMEOUT_MS) -> dict:
    """(Re)build the index into ``dest``: database + synonym lexicon."""
    dest.mkdir(parents=True, exist_ok=True)
    db_path = dest / boe_legal.INDEX_FILENAME
    boe_legal._remove_db_files(db_path)
    try:
        summary = asyncio.run(_build(db_path, timeout_ms))
    except Exception:
        boe_legal._remove_db_files(db_path)
        raise
    synonyms_src = Path(__file__).resolve().parent / boe_legal.SYNONYMS_FILENAME
    synonyms_dst = dest / boe_legal.SYNONYMS_FILENAME
    # Seed the lexicon only when it is absent: never overwrite local edits.
    if synonyms_src.exists() and not synonyms_dst.exists():
        shutil.copyfile(synonyms_src, synonyms_dst)
    return summary


async def _refresh(db_path: Path, timeout_ms: int) -> dict:
    async with boe_legal._http_client(timeout_ms) as client:
        return await boe_legal.refresh_index_data(db_path, client)


def refresh(dest: Path, *, timeout_ms: int = boe_legal.DEFAULT_TIMEOUT_MS) -> dict:
    """Incremental freshness check of an existing index (25 metadata requests)."""
    db_path = dest / boe_legal.INDEX_FILENAME
    if not db_path.exists():
        raise FileNotFoundError(
            f"{db_path} not found; run the deployment build first"
        )
    return asyncio.run(_refresh(db_path, timeout_ms))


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
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="only check BOE metadata and re-index changed norms "
        "(keeps an existing database in place; cron-friendly)",
    )
    args = parser.parse_args(argv)
    if args.refresh:
        summary = refresh(args.dest, timeout_ms=args.timeout_ms)
        print(
            f"checked {summary['checked']} norms: {summary['updated']} updated, "
            f"{summary['dropped']} dropped, {summary['unchanged']} unchanged"
            + (f", {len(summary['errors'])} metadata checks failed"
               if summary["errors"] else "")
        )
        return 0
    summary = build(args.dest, timeout_ms=args.timeout_ms)
    print(
        f"built {summary['built']} norms ({summary['indexed']} in force) "
        f"into {args.dest}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
