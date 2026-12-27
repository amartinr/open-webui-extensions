"""Synonym lexicon file: parsing, location rules and graceful failure."""

import json
from pathlib import Path

import boe_legal

MODULE_DIR = Path(boe_legal.__file__).resolve().parent


def _meta(boe_id, abbr, name):
    return boe_legal.NormMeta(
        boe_id=boe_id, abbr=abbr, title=name, rango="Ley",
        fecha_actualizacion="20261104T091715Z",
        url_eli="https://www.boe.es/eli/x", url_html="https://www.boe.es/x",
        estado_consolidacion="3", vigencia_agotada="N",
        estatus_derogacion="N", estatus_anulacion="N",
    )


def _db_with_text(tmp_path, text):
    conn = boe_legal._connect(tmp_path / "boe_index.db")
    boe_legal.init_index(conn)
    boe_legal.replace_norm(
        conn,
        _meta("BOE-A-1889-4763", "CC", "Codigo Civil"),
        [boe_legal.Block("a1", "precepto", "Art 1", "", text, 0, "", "")],
        use_fts5=True,
    )
    return conn


def test_repo_lexicon_file_parses():
    raw = (MODULE_DIR / "boe_synonyms.json").read_text(encoding="utf-8")
    payload = json.loads(raw)
    assert payload["version"] == 1
    synonyms = boe_legal.parse_synonyms(raw)
    assert synonyms["alquiler"] == ("arrendamiento", "arrendar")
    assert "salario" in synonyms["sueldo"]
    assert all(isinstance(v, tuple) and v for v in synonyms.values())


def test_repo_lexicon_covers_cadastre_and_colloquial_terms(tmp_path):
    raw = (MODULE_DIR / "boe_synonyms.json").read_text(encoding="utf-8")
    synonyms = boe_legal.parse_synonyms(raw)
    assert "vivienda" in synonyms["casa"]
    assert "propietario" in synonyms["dueno"]
    assert "parcela" in synonyms["terreno"]
    assert "catastral" in synonyms["catastro"]
    conn = _db_with_text(tmp_path, "La vivienda y la parcela catastral.")
    try:
        hits = boe_legal.search_articles(conn, "casa")
        assert [h.block_id for h in hits] == ["a1"]
    finally:
        conn.close()


def test_parse_synonyms_accepts_wrapper_and_flat_shapes():
    wrapped = json.dumps({"version": 1, "synonyms": {"Alquiler": ["Arrendamiento"]}})
    assert boe_legal.parse_synonyms(wrapped) == {"alquiler": ("arrendamiento",)}
    flat = json.dumps({"coche": "vehiculo"})
    assert boe_legal.parse_synonyms(flat) == {"coche": ("vehiculo",)}


def test_parse_synonyms_normalizes_and_skips_junk():
    payload = json.dumps({
        "version": 1,
        "synonyms": {
            "protección": ["daño", "daño", "proteccion"],  # accents + dedupe + self
            "dos palabras": ["ignorado"],                   # multi-word key
            "vacio": [],                                    # no alternatives
            "numero": 5,                                    # bad value type
        },
    })
    parsed = boe_legal.parse_synonyms(payload)
    assert parsed == {"proteccion": ("dano",)}


def test_parse_synonyms_rejects_malformed_json():
    for bad in ("{not json", "[1, 2]", '"text"', '{"synonyms": []}'):
        try:
            boe_legal.parse_synonyms(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {bad!r}")


def test_db_dir_file_overrides_the_module_lexicon(tmp_path):
    synonyms_file = tmp_path / "boe_synonyms.json"
    synonyms_file.write_text(
        json.dumps({"version": 1, "synonyms": {"coche": ["automotor"]}}),
        encoding="utf-8",
    )
    conn = _db_with_text(tmp_path, "El automotor de traccion mecanica.")
    try:
        # the custom entry works
        hits = boe_legal.search_articles(conn, "coche")
        assert [h.block_id for h in hits] == ["a1"]
        # the module default (alquiler -> arrendamiento) is NOT applied
        assert boe_legal.search_articles(conn, "alquiler") == []
    finally:
        conn.close()
    assert json.loads(synonyms_file.read_text(encoding="utf-8"))["synonyms"] == {
        "coche": ["automotor"]
    }


def test_missing_file_everywhere_means_no_synonyms(tmp_path):
    db_dir = tmp_path / "db"
    module_dir = tmp_path / "module"
    db_dir.mkdir()
    module_dir.mkdir()
    assert boe_legal.load_synonyms(db_dir, module_dir) == {}
    # no file was created out of thin air
    assert list(db_dir.iterdir()) == []


def test_module_file_is_seeded_next_to_the_database(tmp_path):
    db_dir = tmp_path / "boe"
    synonyms = boe_legal.load_synonyms(db_dir, MODULE_DIR)
    seeded = db_dir / "boe_synonyms.json"
    assert seeded.exists()
    assert seeded.read_text(encoding="utf-8") == (
        MODULE_DIR / "boe_synonyms.json"
    ).read_text(encoding="utf-8")
    assert synonyms["alquiler"] == ("arrendamiento", "arrendar")


def test_cold_build_seeds_the_lexicon_next_to_the_database(tmp_path, monkeypatch):
    from helpers import FakeBOE, build_index

    db = build_index(tmp_path, monkeypatch, FakeBOE())
    assert (db.parent / "boe_synonyms.json").exists()


def test_malformed_file_does_not_break_search(tmp_path):
    (tmp_path / "boe_synonyms.json").write_text("{broken", encoding="utf-8")
    conn = _db_with_text(tmp_path, "La mayoria de edad se alcanza a los dieciocho anos.")
    try:
        hits = boe_legal.search_articles(conn, "mayoria de edad")
        assert [h.block_id for h in hits] == ["a1"]
        assert boe_legal.load_synonyms(tmp_path, MODULE_DIR) == {}
    finally:
        conn.close()
