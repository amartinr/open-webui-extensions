#!/usr/bin/env python3
"""Build or refresh the boe_legal index at deployment time.

Run it once, inside the Open WebUI container (or any host with Python 3 and
httpx):

    python build_index.py --dest /app/backend/data/cache/tools/<tool_id>

It (re)builds ``boe_index.db`` from the BOE open-data API (one bundled request
per norm: metadatos + texto) using the corpus in ``boe_corpus.json``, and seeds
``boe_synonyms.json`` next to it when absent. With ``--refresh`` it keeps the
existing database in place and only checks the metadata endpoints, re-indexing
the norms whose consolidation date changed (cron-friendly).

``boe_legal.py`` is located automatically: ``--module`` if given, next to this
script, in ``--dest``, or in the Open WebUI tool cache directory
(``<DATA_DIR>/cache/tools/*/boe_legal.py``).
"""

import argparse
import asyncio
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Optional

MODULE_FILENAME = "boe_legal.py"
CORPUS_FILENAME = "boe_corpus.json"
SYNONYMS_FILENAME = "boe_synonyms.json"
DEFAULT_OPEN_WEBUI_DATA_DIR = Path("/app/backend/data")


def open_webui_data_dirs() -> list[Path]:
    """Candidate Open WebUI data directories (env, config, default)."""
    candidates: list[Path] = []
    env = os.environ.get("DATA_DIR")
    if env:
        candidates.append(Path(env))
    try:
        from open_webui.config import DATA_DIR  # inside the Open WebUI process
        candidates.append(Path(DATA_DIR))
    except Exception:
        pass
    candidates.append(DEFAULT_OPEN_WEBUI_DATA_DIR)
    unique: list[Path] = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return unique


def find_boe_legal_module(
    *,
    dest: Optional[Path] = None,
    explicit: Optional[Path] = None,
    data_dirs: Optional[list[Path]] = None,
    script_dir: Optional[Path] = None,
) -> Path:
    """Locate ``boe_legal.py`` in the supported deployment locations."""
    candidates: list[Path] = []

    def add(path: Path) -> None:
        path = path / MODULE_FILENAME if path.is_dir() or not path.suffix else path
        if path not in candidates:
            candidates.append(path)

    if explicit is not None:
        add(Path(explicit))
    add((script_dir or Path(__file__).resolve().parent))
    if dest is not None:
        add(Path(dest))
    add(Path.cwd())
    for data_dir in data_dirs if data_dirs is not None else open_webui_data_dirs():
        add(Path(data_dir) / "cache" / "tools" / "boe_legal")
        tools_dir = Path(data_dir) / "cache" / "tools"
        if tools_dir.is_dir():
            for match in sorted(tools_dir.glob(f"*/{MODULE_FILENAME}")):
                add(match)
    for path in candidates:
        if path.is_file():
            return path
    searched = "\n  ".join(str(path) for path in candidates)
    raise FileNotFoundError(
        "boe_legal.py not found; pass --module or place it next to "
        f"build_index.py. Searched:\n  {searched}"
    )


def load_boe_legal(
    *,
    dest: Optional[Path] = None,
    explicit: Optional[Path] = None,
    data_dirs: Optional[list[Path]] = None,
    script_dir: Optional[Path] = None,
):
    """Import ``boe_legal`` from the located file (or reuse an already
    imported module pointing at the same file, e.g. in tests)."""
    path = find_boe_legal_module(
        dest=dest, explicit=explicit, data_dirs=data_dirs, script_dir=script_dir
    ).resolve()
    existing = sys.modules.get("boe_legal")
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file and Path(existing_file).resolve() == path:
            return existing
    name = "boe_legal"
    if name in sys.modules:
        # Another copy is already imported: load this one under its own name
        # without replacing the existing module.
        name = f"boe_legal_ext_{abs(hash(str(path)))}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _corpus_path() -> Path:
    return Path(__file__).resolve().parent / CORPUS_FILENAME


def load_corpus(path: Optional[Path] = None) -> list[dict]:
    """Load and validate the corpus list (``boe_corpus.json``)."""
    corpus_path = path or _corpus_path()
    try:
        payload = json.loads(corpus_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read corpus {corpus_path}: {exc}") from exc
    entries = payload.get("norms") if isinstance(payload, dict) else payload
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"corpus {corpus_path} has no norms list")
    corpus: list[dict] = []
    seen_ids: set[str] = set()
    seen_abbrs: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError(f"invalid corpus entry: {item!r}")
        abbr = str(item.get("abbr", "")).strip()
        boe_id = str(item.get("id", "")).strip()
        name = str(item.get("name", "")).strip()
        if not abbr or not boe_id.startswith("BOE-A-") or not name:
            raise ValueError(f"invalid corpus entry: {item!r}")
        if boe_id in seen_ids or abbr in seen_abbrs:
            raise ValueError(f"duplicate corpus entry: {abbr} / {boe_id}")
        seen_ids.add(boe_id)
        seen_abbrs.add(abbr)
        corpus.append({"abbr": abbr, "id": boe_id, "name": name})
    return corpus


async def _build(bl, db_path: Path, timeout_ms: int, corpus: list[dict]) -> dict:
    async with bl._http_client(timeout_ms) as client:
        conn = bl._connect(db_path)
        try:
            bl.reset_index(conn)
            bl.init_index(conn)
            use_fts5 = bl.uses_fts5(conn)
            sem = asyncio.Semaphore(bl.METADATA_CONCURRENCY)
            fetched = list(
                await asyncio.gather(
                    *(
                        bl.fetch_norm_bundle(
                            client, entry["id"], entry["abbr"],
                            sem=sem, name=entry["name"],
                        )
                        for entry in corpus
                    )
                )
            )
            indexed = 0
            for item, (meta, blocks) in zip(corpus, fetched):
                bl.replace_norm(conn, meta, blocks, use_fts5=use_fts5)
                if meta.in_force:
                    indexed += 1
            bl.set_meta(conn, "last_metadata_check_at", bl._now_iso())
            return {
                "built": len(fetched),
                "indexed": indexed,
                "not_in_force": len(fetched) - indexed,
            }
        finally:
            conn.close()


def build(
    dest: Path,
    *,
    timeout_ms: Optional[int] = None,
    corpus: Optional[list[dict]] = None,
    module_path: Optional[Path] = None,
) -> dict:
    """(Re)build the index into ``dest``: database + synonym lexicon."""
    dest = Path(dest)
    bl = load_boe_legal(dest=dest, explicit=module_path)
    timeout_ms = timeout_ms or bl.DEFAULT_TIMEOUT_MS
    corpus = corpus if corpus is not None else load_corpus()
    dest.mkdir(parents=True, exist_ok=True)
    db_path = dest / bl.INDEX_FILENAME
    bl._remove_db_files(db_path)
    try:
        summary = asyncio.run(_build(bl, db_path, timeout_ms, corpus))
    except Exception:
        bl._remove_db_files(db_path)
        raise
    synonyms_src = Path(__file__).resolve().parent / SYNONYMS_FILENAME
    synonyms_dst = dest / SYNONYMS_FILENAME
    # Seed the lexicon only when it is absent: never overwrite local edits.
    if synonyms_src.exists() and not synonyms_dst.exists():
        shutil.copyfile(synonyms_src, synonyms_dst)
    return summary


async def _refresh(bl, db_path: Path, timeout_ms: int) -> dict:
    async with bl._http_client(timeout_ms) as client:
        return await bl.refresh_index_data(db_path, client)


def refresh(
    dest: Path,
    *,
    timeout_ms: Optional[int] = None,
    module_path: Optional[Path] = None,
) -> dict:
    """Incremental freshness check of an existing index (metadata only)."""
    dest = Path(dest)
    bl = load_boe_legal(dest=dest, explicit=module_path)
    timeout_ms = timeout_ms or bl.DEFAULT_TIMEOUT_MS
    db_path = dest / bl.INDEX_FILENAME
    if not db_path.exists():
        raise FileNotFoundError(
            f"{db_path} not found; run the deployment build first"
        )
    return asyncio.run(_refresh(bl, db_path, timeout_ms))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dest",
        required=True,
        type=Path,
        help="cache directory, e.g. <DATA_DIR>/cache/tools/<tool_id>",
    )
    parser.add_argument(
        "--module",
        type=Path,
        default=None,
        help="path to boe_legal.py (default: auto-detected)",
    )
    parser.add_argument("--timeout-ms", type=int, default=None)
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="only check BOE metadata and re-index changed norms "
        "(keeps an existing database in place; cron-friendly)",
    )
    args = parser.parse_args(argv)
    if args.refresh:
        summary = refresh(
            args.dest, timeout_ms=args.timeout_ms, module_path=args.module
        )
        print(
            f"checked {summary['checked']} norms: {summary['updated']} updated, "
            f"{summary['dropped']} dropped, {summary['unchanged']} unchanged"
            + (f", {len(summary['errors'])} metadata checks failed"
               if summary["errors"] else "")
        )
        return 0
    summary = build(args.dest, timeout_ms=args.timeout_ms, module_path=args.module)
    print(
        f"built {summary['built']} norms ({summary['indexed']} in force) "
        f"into {args.dest}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
