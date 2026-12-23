"""Deployment helper: pre-building the index outside the agent flow."""

import httpx

import boe_legal
import build_index
from helpers import FakeBOE


def test_build_writes_database_and_synonyms(tmp_path, monkeypatch):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "cache" / "tools" / "boe_legal"
    summary = build_index.build(dest)
    assert summary["indexed"] == 25
    assert sorted(p.name for p in dest.iterdir()) == [
        "boe_index.db", "boe_synonyms.json",
    ]
    conn = boe_legal._connect(dest / "boe_index.db")
    try:
        assert conn.execute("SELECT count(*) FROM norms WHERE vigente = 1").fetchone()[0] == 25
        assert conn.execute("SELECT count(*) FROM blocks").fetchone()[0] == 25 * 4
    finally:
        conn.close()
    # running it again rebuilds the database from scratch
    fake.requests.clear()
    summary2 = build_index.build(dest)
    assert summary2["built"] == 25
    assert len(fake.requests) == 25


def test_cli_main_prints_summary(tmp_path, monkeypatch, capsys):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "dest"
    assert build_index.main(["--dest", str(dest)]) == 0
    out = capsys.readouterr().out
    assert "built 25 norms (25 in force)" in out
    assert (dest / "boe_index.db").exists()



def test_rebuild_preserves_local_synonym_edits(tmp_path, monkeypatch):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "dest"
    build_index.build(dest)
    custom = dest / "boe_synonyms.json"
    custom.write_text('{"version": 1, "synonyms": {"x": ["y"]}}', encoding="utf-8")
    build_index.build(dest)
    assert "custom" not in custom.read_text(encoding="utf-8")
    assert '"x"' in custom.read_text(encoding="utf-8")


def test_refresh_mode_checks_metadata_and_updates_changed(tmp_path, monkeypatch):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "dest"
    build_index.build(dest)
    fake.requests.clear()
    summary = build_index.refresh(dest)
    assert summary["checked"] == 25 and summary["unchanged"] == 25
    assert all(u.endswith("/metadatos") for u in fake.requests)
    fake.updates["BOE-A-1889-4763"] = "20261201T000000Z"
    fake.requests.clear()
    summary = build_index.refresh(dest)
    assert summary["updated"] == 1
    assert [u for u in fake.requests if u.endswith("/texto")] == [
        boe_legal.texto_url("BOE-A-1889-4763")
    ]


def test_refresh_mode_requires_an_existing_index(tmp_path, monkeypatch):
    import pytest

    with pytest.raises(FileNotFoundError):
        build_index.refresh(tmp_path / "missing")


def test_cli_refresh_prints_summary(tmp_path, monkeypatch, capsys):
    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "dest"
    build_index.build(dest)
    assert build_index.main(["--dest", str(dest), "--refresh"]) == 0
    out = capsys.readouterr().out
    assert "checked 25 norms: 0 updated, 0 dropped, 25 unchanged" in out

def test_module_discovery_finds_installed_tool_in_open_webui_cache(tmp_path):
    import shutil
    from pathlib import Path

    source = Path(boe_legal.__file__).resolve()
    data_dir = tmp_path / "data"
    tool_dir = data_dir / "cache" / "tools" / "boe_legal"
    tool_dir.mkdir(parents=True)
    shutil.copyfile(source, tool_dir / "boe_legal.py")
    script_dir = tmp_path / "deploy"
    script_dir.mkdir()
    found = build_index.find_boe_legal_module(
        dest=tmp_path / "dest", data_dirs=[data_dir], script_dir=script_dir
    )
    assert found == tool_dir / "boe_legal.py"
    module = build_index.load_boe_legal(
        dest=tmp_path / "dest", data_dirs=[data_dir], script_dir=script_dir
    )
    assert hasattr(module, "Tools")
    # the imported tool module is not replaced in sys.modules
    import sys
    assert sys.modules["boe_legal"] is boe_legal


def test_module_discovery_order_and_fallbacks(tmp_path):
    from pathlib import Path

    source = Path(boe_legal.__file__).read_text(encoding="utf-8")
    script_dir = tmp_path / "deploy"
    script_dir.mkdir()
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "boe_legal.py").write_text(source, encoding="utf-8")
    (script_dir / "boe_legal.py").write_text("x = 1\n", encoding="utf-8")
    assert build_index.find_boe_legal_module(
        dest=dest, data_dirs=[], script_dir=script_dir
    ) == script_dir / "boe_legal.py"
    (script_dir / "boe_legal.py").unlink()
    assert build_index.find_boe_legal_module(
        dest=dest, data_dirs=[], script_dir=script_dir
    ) == dest / "boe_legal.py"
    explicit = tmp_path / "elsewhere" / "boe_legal.py"
    explicit.parent.mkdir()
    explicit.write_text("x = 1\n", encoding="utf-8")
    assert build_index.find_boe_legal_module(
        dest=dest, explicit=explicit, data_dirs=[], script_dir=script_dir
    ) == explicit


def test_module_discovery_error_lists_searched_paths(tmp_path):
    import pytest

    with pytest.raises(FileNotFoundError) as excinfo:
        build_index.find_boe_legal_module(
            dest=tmp_path / "dest", data_dirs=[], script_dir=tmp_path / "empty"
        )
    assert "boe_legal.py not found" in str(excinfo.value)


def test_build_uses_the_tool_module_found_in_dest(tmp_path, monkeypatch):
    """build_index.py elsewhere; boe_legal.py in --dest (Open WebUI cache)."""
    import shutil
    from pathlib import Path

    dest = tmp_path / "cache" / "boe_legal"
    dest.mkdir(parents=True)
    shutil.copyfile(Path(boe_legal.__file__).resolve(), dest / "boe_legal.py")
    fake = FakeBOE()
    loaded = build_index.load_boe_legal(
        dest=dest, data_dirs=[], script_dir=tmp_path / "empty"
    )
    loaded._http_client = lambda timeout_ms: httpx.AsyncClient(
        transport=httpx.MockTransport(fake)
    )
    original_load = build_index.load_boe_legal
    monkeypatch.setattr(
        build_index,
        "load_boe_legal",
        lambda **kwargs: loaded if kwargs.get("dest") == dest else original_load(**kwargs),
    )
    summary = build_index.build(dest, corpus=build_index.load_corpus())
    assert summary["indexed"] == 25
    assert (dest / "boe_index.db").exists()


def test_cli_accepts_explicit_module_path(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    fake = FakeBOE()
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    dest = tmp_path / "dest"
    module = Path(boe_legal.__file__).resolve()
    assert build_index.main(["--dest", str(dest), "--module", str(module)]) == 0
    assert "built 25 norms (25 in force)" in capsys.readouterr().out
