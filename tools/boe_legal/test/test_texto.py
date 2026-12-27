"""XML block parsing: versions, hierarchy, derogated articles (offline)."""

from datetime import date

import boe_legal

SAMPLE = b"""<?xml version="1.0" encoding="utf-8"?>
<response>
  <status><code>200</code><text>ok</text></status>
  <data>
    <texto>
      <bloque id="preambulo" tipo="preambulo">
        <version fecha_vigencia="19781229"><p>Exposicion de motivos</p></version>
      </bloque>
      <bloque id="tpreliminar" tipo="encabezado" titulo="TITULO PRELIMINAR"/>
      <bloque id="ci" tipo="encabezado" titulo="CAPITULO PRIMERO"/>
      <bloque id="a1" tipo="precepto" titulo="Articulo 1">
        <version id_norma="BOE-A-1" fecha_vigencia="19781229">
          <p class="articulo">Articulo 1.</p>
          <p class="parrafo">Texto original.</p>
        </version>
        <version id_norma="BOE-A-2" fecha_vigencia="20150701">
          <p class="articulo">Articulo 1.</p>
          <p class="parrafo">Texto vigente.</p>
          <blockquote><p class="nota_pie">Se modifica por la LO 1/2015.</p></blockquote>
        </version>
      </bloque>
      <bloque id="a2" tipo="precepto" titulo="Articulo 2">
        <version fecha_vigencia="20200101">
          <p class="articulo">Articulo 2.</p>
          <p class="parrafo">Version anterior.</p>
        </version>
        <version fecha_vigencia="20990101">
          <p class="articulo">Articulo 2.</p>
          <p class="parrafo">Reforma aun no vigente.</p>
        </version>
      </bloque>
      <bloque id="as617a622" tipo="precepto" titulo="Articulos 617 a 622">
        <version fecha_vigencia="20150701">
          <p class="articulo">Articulos 617 a 622.</p>
          <p class="parrafo"><strong>(Derogados)</strong></p>
        </version>
      </bloque>
      <bloque id="encabezado-2" tipo="Encabezado" titulo="CAPITULO SEGUNDO"/>
      <bloque id="a3" tipo="precepto" titulo="Articulo 3">
        <version fecha_vigencia="20000101">
          <p class="articulo">Articulo 3.</p>
          <p class="parrafo">Tres.</p>
        </version>
      </bloque>
      <bloque id="firma" tipo="firma"/>
    </texto>
  </data>
</response>
"""


def _blocks():
    return {b.block_id: b for b in boe_legal.parse_texto(SAMPLE, today=date(2026, 12, 23))}


def test_keeps_the_latest_version_and_drops_the_nota_pie():
    b = _blocks()["a1"]
    assert b.fecha_vigencia == "20150701"
    assert "Texto vigente." in b.text
    assert "Texto original." not in b.text
    assert "Se modifica" not in b.text
    assert b.upcoming == ""


def test_vacatio_legis_keeps_the_version_in_force_and_announces_the_new_one():
    b = _blocks()["a2"]
    assert b.fecha_vigencia == "20200101"
    assert "Version anterior." in b.text
    assert b.upcoming == "20990101"


def test_derogated_article_is_flagged():
    b = _blocks()["as617a622"]
    assert b.derogado == 1
    assert "(Derogados)" in b.text


def test_hierarchy_is_inherited_and_updated_by_headings():
    blocks = _blocks()
    assert blocks["a1"].hierarchy == "TITULO PRELIMINAR › CAPITULO PRIMERO"
    assert blocks["a3"].hierarchy == "TITULO PRELIMINAR › CAPITULO SEGUNDO"
    # heading blocks carry their own context and no text
    assert blocks["ci"].hierarchy == "TITULO PRELIMINAR › CAPITULO PRIMERO"
    assert blocks["ci"].text == ""


def test_non_precepto_blocks_store_no_text():
    blocks = _blocks()
    assert blocks["preambulo"].text == ""
    assert blocks["firma"].text == ""


def test_parse_texto_rejects_garbage():
    try:
        boe_legal.parse_texto(b"<not xml")
    except boe_legal.BOEError:
        pass
    else:
        raise AssertionError("expected BOEError")
    try:
        boe_legal.parse_texto(b"<response><status><code>200</code></status></response>")
    except boe_legal.BOEError:
        pass
    else:
        raise AssertionError("expected BOEError")
