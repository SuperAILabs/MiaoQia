"""Milestone C1 (M1.3) real-PG regression suite: deterministic decision_brief + dom_notice_search_enrichments sidecar."""
from __future__ import annotations

import copy
import dataclasses
import types

import pytest
from sqlalchemy import text

from miaoqia import domain_intelligence
from miaoqia.domain_intelligence import MIGRATIONS as DOM_MIGRATIONS
from miaoqia.domain_intelligence.api import Basis
from miaoqia.domain_intelligence.domain.notice_projection import synthesize_deterministic_decision_brief
from miaoqia.kernel import db, ids, reqctx

from test_facts import _events, plane  # noqa: F401
from test_search_projection import _mutations, export  # noqa: F401


def test_synthesize_deterministic_decision_brief_unit():
    fact = {
        "notice_type": "award",
        "title": {"value": "某园区市政道路工程中标结果公告"},
        "buyer": {"name_raw": "某市城建集团"},
        "location": {"code": "340100", "name_raw": "合肥市"},
        "award_amount": {"value": "56000000", "currency": "CNY"},
        "lots": [{
            "lot_key": "1",
            "sme_reserved": True,
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "甲建设集团有限公司"},
                "consortium_members": [{"name_raw": "乙设计院有限公司"}],
            }],
        }],
    }
    brief = synthesize_deterministic_decision_brief(fact)
    assert brief is not None
    assert "某市城建集团" in brief
    assert "甲建设集团有限公司等2家联合体" in brief
    assert "5600万元" in brief
    assert "专门面向中小企业" in brief

    # Sparse title-only fact without substantive fields produces None (never fabricates).
    assert synthesize_deterministic_decision_brief({"notice_type": "tender", "title": {"value": "仅标题"}}) is None


def test_migration_0015_and_sidecar_avoids_version_bloat_and_preserves_closure(plane, export, pg_factory):
    from alembic import command
    from alembic.config import Config
    import psycopg

    # 1. Verify clean upgrade -> downgrade (0014) -> upgrade (head) on dom_notice_search_enrichments.
    pg = pg_factory()
    db.migrate(pg["owner"], DOM_MIGRATIONS)
    cfg = Config()
    cfg.set_main_option("script_location", str(DOM_MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", pg["owner"])
    command.downgrade(cfg, "0014")
    with psycopg.connect(pg["owner"]) as conn:
        exists_14 = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='dom_notice_search_enrichments')"
        ).fetchone()[0]
        assert exists_14 is False
    command.upgrade(cfg, "head")
    with psycopg.connect(pg["owner"]) as conn:
        exists_15 = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='dom_notice_search_enrichments')"
        ).fetchone()[0]
        assert exists_15 is True

    # 2. Materialize core rule revision v1, then enrichment-only revision v2 on the SAME notice.
    evd_db, dom_db, pipeline, materializer, _ = plane
    proj_handler, _, _ = export

    from miaoqia.evidence.replay import corpus_artifact
    from test_facts import CORPUS

    art1 = dataclasses.replace(
        corpus_artifact(CORPUS / "official-award-20261014"),
        source_id="official-qzygjy",
        source_key="notice:m13-sidecar-1",
        rights_tags=("public:official-qzygjy",),
    )
    with reqctx.use(reqctx.service("test")), evd_db.tx() as conn:
        ing1 = pipeline.ingest(conn, art1)
    rev1_id = ing1.revisions[0]
    rev1 = materializer.extractions.revision(rev1_id)

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        pub1 = materializer.materialize(conn, rev1)
    assert len(pub1) == 1
    fid = pub1[0]["id"]

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        v_count_1 = conn.execute(
            text("SELECT count(*) FROM dom_fact_versions WHERE fact_id = :f"), {"f": fid}
        ).scalar_one()
        cur_ver_1 = conn.execute(
            text("SELECT current_version FROM dom_facts WHERE id = :f"), {"f": fid}
        ).scalar_one()
        req_count_1 = conn.execute(
            text("SELECT count(*) FROM dom_version_requirements WHERE fact_id = :f"), {"f": fid}
        ).scalar_one()
    assert (v_count_1, cur_ver_1, req_count_1) == (1, 1, 1)

    # Create revision v2 updating ONLY search_keywords, flexible_attributes, decision_brief, semantic_tags.
    f1_base = copy.deepcopy(rev1.facts[0])
    t_prov = copy.deepcopy(f1_base["title"]["prov"])
    f2_enriched = copy.deepcopy(f1_base)
    f2_enriched["search_keywords"] = [{"keyword": "软通台式机", "prov": {**t_prov, "method": "model"}}]
    f2_enriched["flexible_attributes"] = [{"key": "维保期", "value": "三年原厂维保", "prov": {**t_prov, "method": "model"}}]
    f2_enriched["semantic_tags"] = [{"tag": "信创采购", "prov": {**t_prov, "method": "model"}}]
    f2_enriched["decision_brief"] = {"summary": "四包台式计算机采购结果，预算充足。", "prov": {**t_prov, "method": "model"}}
    rev2 = dataclasses.replace(rev1, id=ids.new("exr"), facts=(f2_enriched,))

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        pub2 = materializer.materialize(conn, rev2)
    assert len(pub2) == 1
    assert pub2[0]["decision_brief"]["summary"] == "四包台式计算机采购结果，预算充足。"

    # Critical assertion: ZERO new dom_fact_versions or dom_version_requirements rows, ZERO version bump!
    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        v_count_2 = conn.execute(
            text("SELECT count(*) FROM dom_fact_versions WHERE fact_id = :f"), {"f": fid}
        ).scalar_one()
        cur_ver_2 = conn.execute(
            text("SELECT current_version FROM dom_facts WHERE id = :f"), {"f": fid}
        ).scalar_one()
        req_count_2 = conn.execute(
            text("SELECT count(*) FROM dom_version_requirements WHERE fact_id = :f"), {"f": fid}
        ).scalar_one()
        sidecar_row = conn.execute(
            text("SELECT fact_version, search_keywords, decision_brief FROM dom_notice_search_enrichments WHERE fact_id = :f"),
            {"f": fid},
        ).first()
    assert (v_count_2, cur_ver_2, req_count_2) == (1, 1, 1)
    assert sidecar_row is not None
    assert sidecar_row[0] == 1
    assert sidecar_row[1][0]["keyword"] == "软通台式机"
    assert sidecar_row[2]["summary"] == "四包台式计算机采购结果，预算充足。"

    # Verify queries (get_fact + prepare_facts_batch_bundle) AND search_projection read sidecar cleanly with closure PASS.
    class _StubProv:
        def resolve(self, closure, *, deadline=None):
            return [types.SimpleNamespace(dto=lambda: {"source_id": "official-qzygjy", "tags": ["public:official-qzygjy"]})]

    q = domain_intelligence.queries(dom_db, provenance=_StubProv(), allowed=lambda *_: True)
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        got = q.get_fact(fid, Basis("current")).fact
        assert got["decision_brief"]["summary"] == "四包台式计算机采购结果，预算充足。"
        assert [k["keyword"] for k in got["search_keywords"]] == ["软通台式机"]
        assert got["flexible_attributes"][0]["value"] == "三年原厂维保"
        prepared, _, _, _ = q.prepare_facts_batch_bundle([(fid, 1)])
        assert prepared[0][0]["decision_brief"]["summary"] == "四包台式计算机采购结果，预算充足。"
        assert [u["display"]["decision_brief"] for u in q.bid_result_units(fid, Basis("current")).items][0] == "四包台式计算机采购结果，预算充足。"

    # Emitted FACT_UPSERTED event triggers search_projection refresh cleanly with updated enrichment fields!
    ev_last = _events(dom_db, "domain.fact.upserted.v1")[-1]
    assert ev_last["data"]["fact_id"] == fid and ev_last["data"]["fact_version"] == 1
    muts = _mutations(proj_handler, ev_last)
    notice_mut = next(m for m in muts if m["ref"]["id"] == fid)
    assert "软通台式机" in (notice_mut.get("search_keywords") or [])
    assert notice_mut.get("decision_brief") == "四包台式计算机采购结果，预算充足。"

    # 3. Core-field revision v3 advancing current_version to 2 MUST update fact_version=2 on sidecar
    #    and historical fixed-version reads (fid, 1) MUST NOT leak v2 enrichments across closure!
    f3_core_v2 = copy.deepcopy(f2_enriched)
    t2_prov = {**t_prov, "method": "rule"}
    f3_core_v2["title"] = {**f3_core_v2["title"], "value": f3_core_v2["title"]["value"] + "（更新）"}
    f3_core_v2["search_keywords"] = [{"keyword": "新版本医疗工作站", "prov": {**t_prov, "method": "model"}}]
    f3_core_v2["decision_brief"] = {"summary": "v2核心版本变更后更新的摘要。", "prov": {**t2_prov, "method": "model"}}
    rev3 = dataclasses.replace(
        rev1,
        id=ids.new("exr"),
        facts=(f3_core_v2,),
    )
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        pub3 = materializer.materialize(conn, rev3)
    assert len(pub3) == 1 and pub3[0]["version"] == 2
    assert pub3[0]["decision_brief"]["summary"] == "v2核心版本变更后更新的摘要。"

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        sidecar_v2 = conn.execute(
            text("SELECT fact_version, search_keywords, decision_brief FROM dom_notice_search_enrichments WHERE fact_id = :f"),
            {"f": fid},
        ).first()
    assert sidecar_v2 is not None and sidecar_v2[0] == 2
    assert sidecar_v2[1][0]["keyword"] == "新版本医疗工作站"

    from miaoqia.domain_intelligence.application.search_enrichments import (
        fetch_notice_search_enrichments,
        overlay_notice_enrichments,
    )
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        hist_v1 = q.get_fact(fid, Basis("current"), version=1).fact
        assert "decision_brief" not in hist_v1
        assert "search_keywords" not in hist_v1
        with dom_db.tx() as rconn:
            v2_enrich = fetch_notice_search_enrichments(rconn, [fid]).get(fid)
        # Overlay fails closed whenever sidecar.fact_version != fact["version"] (even for prepare_facts_batch_bundle).
        hist_overlaid = overlay_notice_enrichments(hist_v1, v2_enrich)
        assert "decision_brief" not in hist_overlaid
        assert "search_keywords" not in hist_overlaid
        cur_bundle, _, _, _ = q.prepare_facts_batch_bundle([(fid, 2)])
        assert cur_bundle[0][0]["decision_brief"]["summary"] == "v2核心版本变更后更新的摘要。"
        assert q.get_fact(fid, Basis("current")).fact["decision_brief"]["summary"] == "v2核心版本变更后更新的摘要。"

    # 4. Core-field revision advancing current_version to 3 with UNCHANGED enrichments MUST advance sidecar.fact_version -> 3!
    f4_core_v3 = copy.deepcopy(f3_core_v2)
    f4_core_v3["title"] = {**f4_core_v3["title"], "value": f4_core_v3["title"]["value"] + "（二次）"}
    rev4 = dataclasses.replace(rev3, id=ids.new("exr"), facts=(f4_core_v3,))
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        pub4 = materializer.materialize(conn, rev4)
    assert len(pub4) == 1 and pub4[0]["version"] == 3
    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        fv3 = conn.execute(
            text("SELECT fact_version FROM dom_notice_search_enrichments WHERE fact_id = :f"),
            {"f": fid},
        ).scalar_one()
    assert fv3 == 3
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        assert q.get_fact(fid, Basis("current")).fact["decision_brief"]["summary"] == "v2核心版本变更后更新的摘要。"
