"""Corpus and scaffolding sanity tests (no network)."""

import boe_legal


def test_corpus_has_25_norms():
    assert len(boe_legal.CORPUS) == 25


def test_corpus_entries_are_unique():
    ids = [norm.boe_id for norm in boe_legal.CORPUS]
    abbrs = [norm.abbr for norm in boe_legal.CORPUS]
    assert len(set(ids)) == len(ids)
    assert len(set(abbrs)) == len(abbrs)


def test_corpus_ids_are_consolidated_legislation_refs():
    for norm in boe_legal.CORPUS:
        assert norm.boe_id.startswith("BOE-A-"), norm.boe_id
        assert norm.abbr


def test_valves_defaults():
    valves = boe_legal.Tools.Valves()
    assert valves.max_chars == boe_legal.DEFAULT_MAX_CHARS
    assert valves.refresh_ttl_hours == 0
    assert valves.verbose is True
    assert valves.timeout_ms == boe_legal.DEFAULT_TIMEOUT_MS
