"""Metadata parsing and the in-force predicate (offline fixtures)."""

import boe_legal

CE_META = b"""<?xml version="1.0" encoding="utf-8"?>
<response>
  <status><code>200</code><text>ok</text></status>
  <data>
    <metadatos>
      <fecha_actualizacion>20261104T091715Z</fecha_actualizacion>
      <identificador>BOE-A-1978-31229</identificador>
      <rango codigo="1070">Constituci\xc3\xb3n</rango>
      <titulo>Constituci\xc3\xb3n Espa\xc3\xb1ola.</titulo>
      <fecha_vigencia>19781229</fecha_vigencia>
      <estatus_derogacion>N</estatus_derogacion>
      <estatus_anulacion>N</estatus_anulacion>
      <vigencia_agotada>N</vigencia_agotada>
      <estado_consolidacion codigo="3">Finalizado</estado_consolidacion>
      <url_eli>https://www.boe.es/eli/es/c/1978/12/27/(1)</url_eli>
      <url_html_consolidada>https://www.boe.es/buscar/act.php?id=BOE-A-1978-31229</url_html_consolidada>
    </metadatos>
  </data>
</response>
"""


def _meta(estado="3", agotada="N", derogacion="N", anulacion="N"):
    xml = CE_META
    xml = xml.replace(b'codigo="3"', f'codigo="{estado}"'.encode())
    xml = xml.replace(b"<vigencia_agotada>N<", f"<vigencia_agotada>{agotada}<".encode())
    xml = xml.replace(b"<estatus_derogacion>N<", f"<estatus_derogacion>{derogacion}<".encode())
    xml = xml.replace(b"<estatus_anulacion>N<", f"<estatus_anulacion>{anulacion}<".encode())
    return boe_legal.parse_metadatos(xml, "CE")


def test_parse_metadatos_fields():
    meta = boe_legal.parse_metadatos(CE_META, "CE")
    assert meta.boe_id == "BOE-A-1978-31229"
    assert meta.abbr == "CE"
    assert meta.title == "Constitución Española."
    assert meta.rango == "Constitución"
    assert meta.fecha_actualizacion == "20261104T091715Z"
    assert meta.updated_iso == "2026-11-04"
    assert meta.estado_consolidacion == "3"
    assert meta.url_eli.endswith("(1)")
    assert meta.url_html.endswith("BOE-A-1978-31229")


def test_in_force_requires_all_four_conditions():
    assert _meta().in_force is True
    assert _meta(estado="4").in_force is False
    assert _meta(estado="0").in_force is False
    assert _meta(agotada="S").in_force is False
    assert _meta(derogacion="S").in_force is False
    assert _meta(anulacion="S").in_force is False


def test_derogated_norm_can_still_be_consolidated():
    # Ley 30/1992: estado_consolidacion=3 but vigencia_agotada/derogacion=S
    meta = _meta(estado="3", agotada="S", derogacion="S")
    assert meta.estado_consolidacion == "3"
    assert meta.in_force is False


def test_parse_metadatos_rejects_error_status_and_garbage():
    bad = CE_META.replace(b"<code>200</code>", b"<code>404</code>")
    try:
        boe_legal.parse_metadatos(bad, "CE")
    except boe_legal.BOEError as exc:
        assert "404" in str(exc)
    else:
        raise AssertionError("expected BOEError")
    try:
        boe_legal.parse_metadatos(b"<not xml", "CE")
    except boe_legal.BOEError:
        pass
    else:
        raise AssertionError("expected BOEError")
