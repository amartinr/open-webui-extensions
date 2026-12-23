"""Corpus file and tool scaffolding tests (offline)."""

import json
from pathlib import Path

import pytest

import boe_legal
import build_index

CORPUS_PATH = Path(build_index.__file__).resolve().parent / "boe_corpus.json"


def test_corpus_file_has_25_unique_norms():
    corpus = build_index.load_corpus()
    assert len(corpus) == 27
    ids = [entry["id"] for entry in corpus]
    abbrs = [entry["abbr"] for entry in corpus]
    assert len(set(ids)) == len(ids)
    assert len(set(abbrs)) == len(abbrs)
    for entry in corpus:
        assert entry["id"].startswith("BOE-A-")
        assert entry["abbr"] and entry["name"]


def test_corpus_json_is_structured_and_versioned():
    payload = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert isinstance(payload["norms"], list)


def test_load_corpus_rejects_invalid_entries(tmp_path):
    def write(payload):
        path = tmp_path / "boe_corpus.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    with pytest.raises(ValueError):
        build_index.load_corpus(write({"version": 1, "norms": []}))
    with pytest.raises(ValueError):
        build_index.load_corpus(write({"norms": [{"abbr": "X", "id": "BAD", "name": "N"}]}))
    with pytest.raises(ValueError):
        build_index.load_corpus(write({"norms": [{"abbr": "", "id": "BOE-A-1", "name": "N"}]}))
    with pytest.raises(ValueError):
        build_index.load_corpus(write({"norms": [
            {"abbr": "A", "id": "BOE-A-1", "name": "N"},
            {"abbr": "A", "id": "BOE-A-2", "name": "N"},
        ]}))
    with pytest.raises(ValueError):
        build_index.load_corpus(tmp_path / "missing.json")


def test_the_runtime_module_has_no_hardcoded_corpus():
    source = Path(boe_legal.__file__).read_text(encoding="utf-8")
    assert "BOE-A-1889-4763" not in source
    assert "CORPUS" not in source


def test_valves_defaults():
    valves = boe_legal.Tools.Valves()
    assert valves.max_chars == boe_legal.DEFAULT_MAX_CHARS
    assert valves.refresh_ttl_hours == 0
    assert valves.verbose is True
    assert valves.timeout_ms == boe_legal.DEFAULT_TIMEOUT_MS
