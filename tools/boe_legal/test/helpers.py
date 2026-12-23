"""Shared offline helpers: fake BOE API responses and index builders."""

import asyncio
from datetime import date
from xml.sax.saxutils import escape

import httpx

import boe_legal

TODAY = date(2026, 12, 23)

TEXTO_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<response><status><code>200</code><text>ok</text></status><data><texto>
  <bloque id="tpreliminar" tipo="encabezado" titulo="TITULO PRELIMINAR"/>
  <bloque id="a1" tipo="precepto" titulo="Articulo 1">
    <version fecha_vigencia="20000101"><p>La mayoria de edad y la capacidad juridica.</p></version>
  </bloque>
  <bloque id="ci" tipo="encabezado" titulo="CAPITULO I"/>
  <bloque id="a2" tipo="precepto" titulo="Articulo 2">
    <version fecha_vigencia="20000101"><p>El arrendamiento urbano y la vivienda.</p></version>
  </bloque>
</texto></data></response>"""


def meta_xml(boe_id, updated="20261104T091715Z", agotada="N", derog="N"):
    return f"""<?xml version="1.0" encoding="utf-8"?>
<response>
  <status><code>200</code><text>ok</text></status>
  <data><metadatos>
    <fecha_actualizacion>{updated}</fecha_actualizacion>
    <identificador>{boe_id}</identificador>
    <rango codigo="1300">Ley</rango>
    <titulo>Norma {boe_id}</titulo>
    <estatus_derogacion>{derog}</estatus_derogacion>
    <estatus_anulacion>N</estatus_anulacion>
    <vigencia_agotada>{agotada}</vigencia_agotada>
    <estado_consolidacion codigo="3">x</estado_consolidacion>
    <url_eli>https://www.boe.es/eli/x</url_eli>
    <url_html_consolidada>https://www.boe.es/buscar/act.php?id={boe_id}</url_html_consolidada>
  </metadatos></data>
</response>""".encode()


def listing_xml(items):
    """Build a listing response from ``(id, title)`` or dict entries."""
    parts = []
    for item in items:
        if isinstance(item, dict):
            boe_id = item["id"]
            title = item.get("title", f"Norma {boe_id}")
            agotada = item.get("agotada", "N")
            estado = item.get("estado", "3")
        else:
            boe_id, title = item
            agotada, estado = "N", "3"
        parts.append(
            f"""    <item>
      <fecha_actualizacion>20261223T123152Z</fecha_actualizacion>
      <identificador>{boe_id}</identificador>
      <ambito codigo="1">Estatal</ambito>
      <departamento codigo="1">Departamento</departamento>
      <rango codigo="1300">Ley</rango>
      <titulo>{escape(title)}</titulo>
      <vigencia_agotada>{agotada}</vigencia_agotada>
      <estado_consolidacion codigo="{estado}">x</estado_consolidacion>
      <url_html_consolidada>https://www.boe.es/buscar/act.php?id={boe_id}</url_html_consolidada>
    </item>"""
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<response><status><code>200</code><text>ok</text></status>"
        "<data>" + "".join(parts) + "</data></response>"
    ).encode()


INDICE_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<response><status><code>200</code><text>ok</text></status><data>
  <bloque><id>tpreliminar</id><titulo>TITULO PRELIMINAR</titulo></bloque>
  <bloque><id>a1</id><titulo>Articulo 1</titulo></bloque>
  <bloque><id>ci</id><titulo>CAPITULO I</titulo></bloque>
  <bloque><id>a2</id><titulo>Articulo 2</titulo></bloque>
</data></response>"""

BLOQUES_XML = {
    "tpreliminar": b'<bloque id="tpreliminar" tipo="encabezado" titulo="TITULO PRELIMINAR"/>',
    "a1": (
        b'<bloque id="a1" tipo="precepto" titulo="Articulo 1">'
        b'<version fecha_vigencia="20000101">'
        b'<p>La mayoria de edad y la capacidad juridica.</p>'
        b"</version></bloque>"
    ),
    "ci": b'<bloque id="ci" tipo="encabezado" titulo="CAPITULO I"/>',
    "a2": (
        b'<bloque id="a2" tipo="precepto" titulo="Articulo 2">'
        b'<version fecha_vigencia="20000101">'
        b'<p>El arrendamiento urbano y la vivienda.</p>'
        b"</version></bloque>"
    ),
}


def bloque_response(block_id):
    inner = BLOQUES_XML.get(block_id)
    if inner is None:
        return None
    return (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b"<response><status><code>200</code><text>ok</text></status><data>"
        + inner
        + b"</data></response>"
    )


class FakeBOE:
    """Configurable BOE API stand-in with a request log."""

    def __init__(self):
        self.requests: list[str] = []
        self.updates: dict[str, str] = {}
        self.not_in_force: set[str] = set()
        self.fail_bundle: set[str] = set()
        self.fail_status: set[str] = set()
        self.listing_hits: list = []
        self.fail_listing = False
        self.indice_xml = None
        self.fail_indice = False
        self.fail_blocks: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        if "/id/" not in url:
            if self.fail_listing:
                return httpx.Response(503, text="unavailable")
            if url.startswith(boe_legal.BOE_API_BASE):
                return httpx.Response(200, content=listing_xml(self.listing_hits))
            return httpx.Response(404)
        rest = url.split("/id/", 1)[1]
        boe_id = rest.split("/")[0]
        if boe_id in self.fail_status:
            return httpx.Response(503, text="unavailable")
        if "/" not in rest:  # bundle: /id/{boe_id}
            if boe_id in self.fail_bundle:
                return httpx.Response(500, text="boom")
            body = meta_xml(
                boe_id,
                updated=self.updates.get(boe_id, "20261104T091715Z"),
                agotada="S" if boe_id in self.not_in_force else "N",
                derog="S" if boe_id in self.not_in_force else "N",
            )
            texto = TEXTO_XML.split(b"<texto>", 1)[1].split(b"</texto>", 1)[0]
            bundled = body.replace(
                b"</metadatos></data>",
                b"</metadatos><texto>" + texto + b"</texto></data>",
            )
            return httpx.Response(200, content=bundled)
        if url.endswith("/metadatos"):
            derog = boe_id in self.not_in_force
            return httpx.Response(
                200,
                content=meta_xml(
                    boe_id,
                    updated=self.updates.get(boe_id, "20261104T091715Z"),
                    agotada="S" if derog else "N",
                    derog="S" if derog else "N",
                ),
            )
        if url.endswith("/texto"):
            return httpx.Response(200, content=TEXTO_XML)
        if url.endswith("/texto/indice"):
            if self.fail_indice:
                return httpx.Response(503, text="unavailable")
            return httpx.Response(200, content=self.indice_xml or INDICE_XML)
        if "/texto/bloque/" in url:
            block_id = url.rsplit("/", 1)[1]
            if block_id in self.fail_blocks:
                return httpx.Response(503, text="unavailable")
            body = bloque_response(block_id)
            if body is None:
                return httpx.Response(404)
            return httpx.Response(200, content=body)
        return httpx.Response(404)


def build_index(tmp_path, monkeypatch, fake):
    """Build a full 27-norm fixture index with the deployment builder."""
    import build_index as builder

    db = tmp_path / "boe_index.db"
    monkeypatch.setattr(boe_legal, "_db_path", lambda tool_id=None: db)
    monkeypatch.setattr(
        boe_legal, "_http_client",
        lambda timeout_ms: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    builder.build(tmp_path, timeout_ms=1000)
    return db


class Emitter:
    def __init__(self, fail=False):
        self.events = []
        self.fail = fail

    async def __call__(self, event):
        if self.fail:
            raise RuntimeError("emitter down")
        self.events.append(event)
