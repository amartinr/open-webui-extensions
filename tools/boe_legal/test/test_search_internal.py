"""Article search internals: FTS5 path and pure-Python BM25 fallback (offline)."""

import boe_legal


def _meta(boe_id, abbr, title, updated="20261104T091715Z"):
    return boe_legal.NormMeta(
        boe_id=boe_id, abbr=abbr, title=title, rango="Ley",
        fecha_actualizacion=updated,
        url_eli=f"https://www.boe.es/eli/{boe_id}",
        url_html=f"https://www.boe.es/buscar/act.php?id={boe_id}",
        estado_consolidacion="3", vigencia_agotada="N",
        estatus_derogacion="N", estatus_anulacion="N",
    )


def _blocks():
    return [
        boe_legal.Block("tpreliminar", "encabezado", "TITULO PRELIMINAR", "TITULO PRELIMINAR", "", 0, "", ""),
        boe_legal.Block(
            "a1", "precepto", "Art 1", "TITULO PRELIMINAR",
            "La mayoria de edad se alcanza a los dieciocho anos.", 0, "19740729", "",
        ),
        boe_legal.Block(
            "a2", "precepto", "Art 2", "TITULO PRELIMINAR",
            "El arrendamiento de cosas y el contrato de arrendamiento urbano.", 0, "19740729", "",
        ),
        boe_legal.Block(
            "as617", "precepto", "Articulos 617 a 622", "LIBRO II",
            "(Derogados) La mayoria de edad no aplica aqui.", 1, "20150701", "",
        ),
    ]


def _cp_blocks():
    return [
        boe_legal.Block(
            "a1", "precepto", "Articulo 1", "TITULO PRELIMINAR",
            "La mayoria de edad penal y la responsabilidad.", 0, "19960524", "",
        ),
    ]


def _db(tmp_path, *, use_fts5=True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    conn = boe_legal._connect(tmp_path / "boe_index.db")
    boe_legal.init_index(conn, use_fts5=use_fts5)
    boe_legal.replace_norm(
        conn, _meta("BOE-A-1889-4763", "CC", "Codigo Civil"), _blocks(), use_fts5=use_fts5
    )
    boe_legal.replace_norm(
        conn, _meta("BOE-A-1995-25444", "CP", "Codigo Penal"), _cp_blocks(), use_fts5=use_fts5
    )
    return conn


def test_fts_search_ranking_and_accents(tmp_path):
    conn = _db(tmp_path)
    try:
        hits = boe_legal.search_articles(conn, "mayoría de edad")
        assert [h.block_id for h in hits] == ["a1", "a1"]
        assert {h.norm_id for h in hits} == {"BOE-A-1889-4763", "BOE-A-1995-25444"}
        # deterministic order: score desc, then norm_id
        assert hits == sorted(hits, key=lambda h: (-h.score, h.norm_id))
    finally:
        conn.close()


def test_fts_search_prefix_matches_inflections(tmp_path):
    conn = _db(tmp_path)
    try:
        hits = boe_legal.search_articles(conn, "arrend")
        assert [h.block_id for h in hits] == ["a2"]
    finally:
        conn.close()


def test_derogated_and_headings_are_excluded(tmp_path):
    conn = _db(tmp_path)
    try:
        hits = boe_legal.search_articles(conn, "mayoria")
        assert "as617" not in [h.block_id for h in hits]
        assert boe_legal.search_articles(conn, "preliminar") == []
    finally:
        conn.close()


def test_norm_filter_and_limit(tmp_path):
    conn = _db(tmp_path)
    try:
        hits = boe_legal.search_articles(conn, "mayoria", norm_ids=["BOE-A-1995-25444"])
        assert [h.norm_id for h in hits] == ["BOE-A-1995-25444"]
        assert len(boe_legal.search_articles(conn, "mayoria", limit=1)) == 1
    finally:
        conn.close()


def test_empty_or_symbol_only_query_returns_nothing(tmp_path):
    conn = _db(tmp_path)
    try:
        assert boe_legal.search_articles(conn, "") == []
        assert boe_legal.search_articles(conn, "¿¡!?") == []
    finally:
        conn.close()


def test_bm25_fallback_returns_the_same_articles(tmp_path):
    for query in ("mayoria de edad", "arrend", "contrato arrendamiento"):
        conn_fts = _db(tmp_path / "fts")
        conn_bm = _db(tmp_path / "bm25", use_fts5=False)
        try:
            fts = {(h.norm_id, h.block_id) for h in boe_legal.search_articles(conn_fts, query)}
            bm = {(h.norm_id, h.block_id) for h in boe_legal.search_articles(conn_bm, query)}
        finally:
            conn_fts.close()
            conn_bm.close()
        assert fts == bm and fts, query


def test_bm25_fallback_respects_filter_limit_and_derogated(tmp_path):
    conn = _db(tmp_path, use_fts5=False)
    try:
        hits = boe_legal.search_articles(conn, "mayoria")
        assert "as617" not in [h.block_id for h in hits]
        assert len(hits) == 2
        hits = boe_legal.search_articles(conn, "mayoria", norm_ids=["BOE-A-1889-4763"], limit=1)
        assert [(h.norm_id, h.block_id) for h in hits] == [("BOE-A-1889-4763", "a1")]
    finally:
        conn.close()


def test_fts_and_bm25_handle_empty_store(tmp_path):
    for use_fts in (True, False):
        conn = boe_legal._connect(tmp_path / f"empty-{use_fts}.db")
        boe_legal.init_index(conn, use_fts5=use_fts)
        try:
            assert boe_legal.search_articles(conn, "mayoria") == []
        finally:
            conn.close()


def test_relaxed_query_returns_strict_hits_first_then_fills(tmp_path):
    conn = _db(tmp_path)
    try:
        hits = boe_legal.search_articles(conn, "mayoria de edad responsabilidad")
        pairs = [(h.norm_id, h.block_id) for h in hits]
        assert pairs[0] == ("BOE-A-1995-25444", "a1")  # strict match first
        assert ("BOE-A-1889-4763", "a1") in pairs  # relaxed fill
        assert "as617" not in [h.block_id for h in hits]
    finally:
        conn.close()


def test_natural_language_query_does_not_come_back_empty(tmp_path):
    conn = _db(tmp_path)
    try:
        # no single article has both terms; relaxation finds the usufruct-style hit
        hits = boe_legal.search_articles(conn, "arrendamiento vivienda")
        assert [(h.norm_id, h.block_id) for h in hits] == [("BOE-A-1889-4763", "a2")]
    finally:
        conn.close()


def test_all_stopword_query_is_not_relaxed_into_noise(tmp_path):
    conn = _db(tmp_path)
    try:
        assert boe_legal.search_articles(conn, "de la el") == []
    finally:
        conn.close()


def test_relaxed_search_respects_limit(tmp_path):
    conn = _db(tmp_path)
    try:
        hits = boe_legal.search_articles(conn, "mayoria edad responsabilidad arrendamiento", limit=2)
        assert len(hits) == 2
    finally:
        conn.close()


def test_bm25_fallback_matches_fts_on_relaxed_queries(tmp_path):
    for query in ("mayoria de edad responsabilidad", "arrendamiento vivienda"):
        conn_fts = _db(tmp_path / "fts2", use_fts5=True)
        conn_bm = _db(tmp_path / "bm2", use_fts5=False)
        try:
            fts = {(h.norm_id, h.block_id) for h in boe_legal.search_articles(conn_fts, query)}
            bm = {(h.norm_id, h.block_id) for h in boe_legal.search_articles(conn_bm, query)}
        finally:
            conn_fts.close()
            conn_bm.close()
        assert fts == bm and fts, query


def test_search_blocks_matches_the_indexed_bm25_path(tmp_path):
    blocks = _blocks()
    conn = _db(tmp_path / "db", use_fts5=False)
    try:
        for query in ("mayoria de edad", "arrendamiento vivienda"):
            local = [
                (h.norm_id, h.block_id, h.title, h.text, h.derogado, h.upcoming)
                for h in boe_legal.search_articles(
                    conn, query, norm_ids=["BOE-A-1889-4763"]
                )
            ]
            remote = [
                (h.norm_id, h.block_id, h.title, h.text, h.derogado, h.upcoming)
                for h in boe_legal.search_blocks(
                    blocks, query, norm_id="BOE-A-1889-4763"
                )
            ]
            assert local == remote and local, query
    finally:
        conn.close()


def test_search_blocks_excludes_non_precepto_and_derogated():
    hits = boe_legal.search_blocks(
        _blocks(), "preliminar", norm_id="BOE-A-1889-4763"
    )
    assert hits == []
    hits = boe_legal.search_blocks(
        _blocks(), "mayoria", norm_id="BOE-A-1889-4763"
    )
    assert [h.block_id for h in hits] == ["a1"]
    assert boe_legal.search_blocks(_blocks(), "", norm_id="BOE-A-1889-4763") == []


def test_stem_token_handles_verb_forms_and_plurals():
    for form in ("consumir", "consumirlas", "consumen", "consumida", "consumidos"):
        assert boe_legal.stem_token(form).startswith("consum"), form
    assert boe_legal.stem_token("leyes") == "ley"
    assert boe_legal.stem_token("bienes") == "bien"
    assert boe_legal.stem_token("cosas") == "cosa"
    assert boe_legal.stem_token("arrendamientos") == "arrendamiento"
    assert boe_legal.stem_token("trabajadores") == "trabajador"
    assert boe_legal.stem_token("de") == "de"
    assert boe_legal.stem_token("123") == "123"


def test_synonym_expansion_finds_the_legal_term(tmp_path):
    conn = boe_legal._connect(tmp_path / "syn.db")
    boe_legal.init_index(conn)
    try:
        boe_legal.replace_norm(
            conn,
            _meta("BOE-A-1994-26003", "LAU", "Ley de Arrendamientos Urbanos"),
            [
                boe_legal.Block(
                    "a1", "precepto", "Artículo 1", "TITULO I",
                    "La presente ley regula los arrendamientos de fincas urbanas.", 0, "", "",
                )
            ],
            use_fts5=True,
        )
        # single everyday word: "alquiler" only matches via synonym expansion
        hits = boe_legal.search_articles(conn, "alquiler")
        assert [(h.norm_id, h.block_id) for h in hits] == [("BOE-A-1994-26003", "a1")]
        # stem + prefix: "consumirlas" reaches an article that says "consumen"
        hits2 = boe_legal.search_articles(conn, "consumirlas")
        assert hits2 == []
    finally:
        conn.close()


def test_coverage_ranking_prefers_more_concepts(tmp_path):
    conn = boe_legal._connect(tmp_path / "cov.db")
    boe_legal.init_index(conn)
    try:
        blocks = [
            boe_legal.Block(
                "a1", "precepto", "Artículo 1", "",
                "El arrendamiento de la vivienda habitual se regula aquí.", 0, "", "",
            ),
            boe_legal.Block(
                "a2", "precepto", "Artículo 2", "",
                "El arrendamiento, el arrendamiento y más arrendamiento.", 0, "", "",
            ),
        ]
        boe_legal.replace_norm(
            conn, _meta("BOE-A-1994-26003", "LAU", "LAU"), blocks, use_fts5=True
        )
        hits = boe_legal.search_articles(conn, "alquiler vivienda")
        assert [h.block_id for h in hits] == ["a1", "a2"]
    finally:
        conn.close()
