"""Unit and real-PG lifecycle tests for dom_award_item_quotes."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json

from sqlalchemy import text

from miaoqia.domain_intelligence.application.award_item_quotes import (
    backfill_body_item_quotes,
    upsert_boq_item_quotes,
)
from miaoqia.domain_intelligence.application.award_line_sync import AwardLineProjectSyncService
from miaoqia.domain_intelligence.application.award_lines import sync_award_lines_for_notice
from miaoqia.domain_intelligence.application.clusters import cluster_notice
from miaoqia.domain_intelligence.application.facts import Materializer
from miaoqia.domain_intelligence.domain.award_item_quotes import (
    build_item_quote_row,
    evaluate_comparability,
    extract_body_item_quotes,
    is_discrete_unit,
    normalize_model,
    normalize_unit,
)
from miaoqia.kernel import ids, outbox, reqctx
from test_facts import plane  # noqa: F401


def test_unit_normalization_and_zero_fabrication_comparability() -> None:
    assert normalize_unit("台") == "台"
    assert normalize_unit("元/套") == "套"
    assert normalize_unit("㎡") == "平方米"
    assert normalize_unit("元") == "unknown"
    assert normalize_unit("万元") == "unknown"
    assert normalize_unit("%") == "unknown"
    assert normalize_unit("批") == "svc:批"
    assert is_discrete_unit("台")
    assert is_discrete_unit("盒")
    assert not is_discrete_unit("unknown")
    assert not is_discrete_unit("svc:批")
    assert not is_discrete_unit("arbitrary_unlisted_unit")
    assert normalize_model("m9 pro / rev-2") == "M9PROREV2"

    # 1. Explicit unit price + consistent total -> comparable
    ok = evaluate_comparability(
        item_name="彩超",
        brand_canonical="迈瑞",
        model_norm="M9PRO",
        spec_raw=None,
        quantity_value=Decimal("2"),
        quantity_unit_norm="台",
        raw_unit_price_cny=Decimal("500000"),
        unit_price_unit_norm="台",
        total_price_cny=Decimal("1000000"),
        unit_price_evidence_ref="ev_" + "A" * 26,
        total_price_evidence_ref="ev_" + "B" * 26,
    )
    assert ok["is_comparable_unit_price"] is True
    assert ok["arithmetic_consistent"] is True
    assert ok["unit_price_cny"] == Decimal("500000")

    # 2. Arithmetic mismatch (2 * 500000 != 2500000) -> NOT comparable
    bad_arith = evaluate_comparability(
        item_name="彩超",
        brand_canonical="迈瑞",
        model_norm="M9PRO",
        spec_raw=None,
        quantity_value=Decimal("2"),
        quantity_unit_norm="台",
        raw_unit_price_cny=Decimal("500000"),
        unit_price_unit_norm="台",
        total_price_cny=Decimal("2500000"),
        unit_price_evidence_ref="ev_" + "A" * 26,
        total_price_evidence_ref="ev_" + "B" * 26,
    )
    assert bad_arith["is_comparable_unit_price"] is False
    assert bad_arith["comparability_reason"] == "arithmetic_mismatch"

    # 3. Quantity == 1 with discrete unit + brand/model + total_price -> comparable
    qty1 = evaluate_comparability(
        item_name="多导睡眠呼吸监测系统",
        brand_canonical="神踪",
        model_norm="PSME",
        spec_raw=None,
        quantity_value=Decimal("1"),
        quantity_unit_norm="套",
        raw_unit_price_cny=None,
        unit_price_unit_norm="unknown",
        total_price_cny=Decimal("150000"),
        unit_price_evidence_ref=None,
        total_price_evidence_ref="ev_" + "C" * 26,
    )
    assert qty1["is_comparable_unit_price"] is True
    assert qty1["price_basis"] == "explicit_qty1_item_total"
    assert qty1["unit_price_cny"] == Decimal("150000")
    assert qty1["unit_price_unit_norm"] == "套"

    # 4. Quantity == 5 with line total ONLY -> NEVER divide total_price / quantity
    never_divide = evaluate_comparability(
        item_name="便携式彩超",
        brand_canonical="迈瑞",
        model_norm="M9PRO",
        spec_raw=None,
        quantity_value=Decimal("5"),
        quantity_unit_norm="台",
        raw_unit_price_cny=None,
        unit_price_unit_norm="unknown",
        total_price_cny=Decimal("2500000"),
        unit_price_evidence_ref=None,
        total_price_evidence_ref="ev_" + "D" * 26,
    )
    assert never_divide["is_comparable_unit_price"] is False
    assert never_divide["unit_price_cny"] is None
    assert never_divide["price_basis"] == "line_total_only"
    assert never_divide["comparability_reason"] == "no_explicit_unit_price_never_divide"

    # 5. Bundled lot scope -> NOT comparable
    bundled = evaluate_comparability(
        item_name="检验设备一批",
        brand_canonical="迈瑞",
        model_norm="BS800",
        spec_raw="一批打包",
        quantity_value=Decimal("1"),
        quantity_unit_norm="批",
        raw_unit_price_cny=Decimal("800000"),
        unit_price_unit_norm="批",
        total_price_cny=None,
        unit_price_evidence_ref="ev_" + "E" * 26,
        total_price_evidence_ref=None,
    )
    assert bundled["is_comparable_unit_price"] is False

    # 6. Mass/volume units on equipment categories are rejected unless consumable item
    fert = evaluate_comparability(
        item_name="45%氯化钾复合肥",
        brand_canonical=None,
        model_norm=None,
        spec_raw=None,
        quantity_value=Decimal("10"),
        quantity_unit_norm="吨",
        raw_unit_price_cny=Decimal("3320"),
        unit_price_unit_norm="吨",
        total_price_cny=Decimal("33200"),
        unit_price_evidence_ref="ev_" + "F" * 26,
        total_price_evidence_ref=None,
        categories=["industrial_equipment"],
    )
    assert fert["is_comparable_unit_price"] is False
    assert fert["comparability_reason"] == "equipment_mass_volume_unit_mismatch"

    oxygen = evaluate_comparability(
        item_name="萨迦县干部职工用氧项目采购",
        brand_canonical=None,
        model_norm=None,
        spec_raw=None,
        quantity_value=Decimal("100"),
        quantity_unit_norm="升",
        raw_unit_price_cny=Decimal("8.4"),
        unit_price_unit_norm="升",
        total_price_cny=Decimal("840"),
        unit_price_evidence_ref="ev_" + "G" * 26,
        total_price_evidence_ref=None,
        categories=["medical_equipment"],
    )
    assert oxygen["is_comparable_unit_price"] is False
    assert oxygen["comparability_reason"] == "equipment_mass_volume_unit_mismatch"

    reagent = evaluate_comparability(
        item_name="生化检测试剂",
        brand_canonical="迈瑞",
        model_norm="BS800",
        spec_raw=None,
        quantity_value=Decimal("2"),
        quantity_unit_norm="升",
        raw_unit_price_cny=Decimal("500"),
        unit_price_unit_norm="升",
        total_price_cny=Decimal("1000"),
        unit_price_evidence_ref="ev_" + "H" * 26,
        total_price_evidence_ref=None,
        categories=["medical_equipment"],
    )
    assert reagent["is_comparable_unit_price"] is True


def test_extract_body_item_quotes_handles_award_and_contract_items() -> None:
    fid_aw = ids.new("ntc")
    snp = ids.new("snp")
    exr = ids.new("exr")
    ev1, ev2, ev3, ev4 = ids.new("ev"), ids.new("ev"), ids.new("ev"), ids.new("ev")

    aw_fact = {
        "id": fid_aw,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某医院彩超中标公告", "prov": {"evidence_ref": ev1}},
        "buyer": {"name_raw": "某市人民医院", "org_id": ids.new("org"), "prov": {"evidence_ref": ev1}},
        "location": {"code": "330100", "prov": {"evidence_ref": ev1}},
        "subject_categories": [{"category": {"code": "medical_equipment", "scheme": "proc.cat", "version": "1"}}],
        "published_at": {"value": "2026-12-10T01:00:00Z", "prov": {"evidence_ref": ev1}},
        "observed_at": "2026-12-10T02:00:00Z",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": ids.new("bdr"),
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "杭州某器械公司", "org_id": ids.new("org"), "prov": {"evidence_ref": ev2}},
                "awarded_items": [{
                    "name": {"value": "便携式彩超", "prov": {"evidence_ref": ev3}},
                    "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev3}},
                    "model": {"value": "M9 Pro", "prov": {"evidence_ref": ev3}},
                    "quantity": {"value": "2", "unit_raw": "台", "prov": {"evidence_ref": ev3}},
                    "unit_price": {"value": "700000", "currency": "CNY", "prov": {"evidence_ref": ev4}},
                    "unit_price_unit": {"value": "台", "prov": {"evidence_ref": ev4}},
                    "total_price": {"value": "1400000", "currency": "CNY", "prov": {"evidence_ref": ev4}},
                }],
            }],
        }],
    }
    aw_rows = extract_body_item_quotes(
        aw_fact, source_id="zhejiang-gp", fact_version=1, snapshot_ref=snp, revision_ref=exr,
    )
    assert len(aw_rows) == 1
    assert aw_rows[0]["quote_source"] == "body_item"
    assert aw_rows[0]["brand_canonical"] == "迈瑞"
    assert aw_rows[0]["model_norm"] == "M9PRO"
    assert aw_rows[0]["region_code"] == "330100"
    assert aw_rows[0]["province_code"] == "330000"
    assert aw_rows[0]["is_comparable_unit_price"] is True
    assert aw_rows[0]["unit_price_cny"] == Decimal("700000.0000")
    assert aw_rows[0]["unit_price_evidence_ref"] == ev4

    fid_ctr = ids.new("ntc")
    ctr_fact = {
        "id": fid_ctr,
        "version": 1,
        "notice_type": "contract",
        "title": {"value": "某医院彩超合同公告", "prov": {"evidence_ref": ev1}},
        "buyer": {"name_raw": "某市人民医院", "prov": {"evidence_ref": ev1}},
        "published_at": {"value": "2026-12-12T01:00:00Z", "prov": {"evidence_ref": ev1}},
        "observed_at": "2026-12-12T02:00:00Z",
        "contract": {
            "id": ids.new("ctr"),
            "supplier": {"name_raw": "杭州某器械公司", "prov": {"evidence_ref": ev2}},
            "amount": {"value": "1400000", "currency": "CNY", "prov": {"evidence_ref": ev2}},
            "items": [{
                "name": {"value": "便携式彩超", "prov": {"evidence_ref": ev3}},
                "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev3}},
                "model": {"value": "M9 Pro", "prov": {"evidence_ref": ev3}},
                "quantity": {"value": "2", "unit_raw": "台", "prov": {"evidence_ref": ev3}},
                "total_price": {"value": "1400000", "currency": "CNY", "prov": {"evidence_ref": ev4}},
            }],
        },
    }
    ctr_rows = extract_body_item_quotes(
        ctr_fact, source_id="zhejiang-gp", fact_version=1, snapshot_ref=snp, revision_ref=exr,
    )
    assert len(ctr_rows) == 1
    assert ctr_rows[0]["quote_source"] == "contract_item"
    # No explicit unit_price and qty=2 -> NEVER divide 1400000 / 2!
    assert ctr_rows[0]["is_comparable_unit_price"] is False
    assert ctr_rows[0]["unit_price_cny"] is None
    assert ctr_rows[0]["total_price_cny"] == Decimal("1400000.0000")


def test_award_item_quotes_pg_lifecycle_supersession_retraction_and_inv01(plane) -> None:
    evd_db, dom_db, _, _, _ = plane
    from miaoqia.runtime_data.invariant_gate import check_inv01_evidence_integrity

    snp_aw, exr_aw = ids.new("snp"), ids.new("exr")
    snp_ctr, exr_ctr = ids.new("snp"), ids.new("exr")
    ev_aw1, ev_aw2 = ids.new("ev"), ids.new("ev")
    ev_ctr1, ev_ctr2 = ids.new("ev"), ids.new("ev")
    ev_boq = ids.new("ev")

    with reqctx.use(reqctx.service("test-aiq")), evd_db.tx() as econn:
        for seq_i, (sid, src) in enumerate(((snp_aw, "src-a"), (snp_ctr, "src-a")), start=1):
            econn.execute(
                text("""
                    INSERT INTO evd_snapshots (
                        id, source_id, source_key, seq, normalized_hash, raw_sha256,
                        artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at
                    )
                    VALUES (
                        :id, :src, :sk, :seq, :nh, :rh,
                        :aref, :dref, 'text/html', 'doc.html@1.0.0', jsonb_build_array('public:' || :src), now()
                    )
                """),
                {
                    "id": sid,
                    "src": src,
                    "sk": sid,
                    "seq": seq_i,
                    "nh": f"sha256:{'a' * 64}",
                    "rh": f"sha256:{'a' * 64}",
                    "aref": f"raw/{'a' * 64}",
                    "dref": f"normalized/doc/1/{sid}.json",
                },
            )
        for rid, sid in ((exr_aw, snp_aw), (exr_ctr, snp_ctr)):
            econn.execute(
                text("""
                    INSERT INTO evd_extraction_revisions (
                        id, snapshot_id, pack_id, pack_version, extractor, quality_status, facts, warnings
                    )
                    VALUES (:id, :sid, 'INF-PROC', '1.0.0', 'proc.result-notice@0.3.0', 'ok', '[]'::jsonb, '[]'::jsonb)
                """),
                {"id": rid, "sid": sid},
            )
        for eid, sid, qh in (
            (ev_aw1, snp_aw, "1" * 64),
            (ev_aw2, snp_aw, "2" * 64),
            (ev_ctr1, snp_ctr, "3" * 64),
            (ev_ctr2, snp_ctr, "4" * 64),
            (ev_boq, snp_aw, "5" * 64),
        ):
            econn.execute(
                text("""
                    INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                    VALUES (:id, :sid, 'doc.html@1.0.0', '{"block": 0}'::jsonb, :qh)
                """),
                {"id": eid, "sid": sid, "qh": f"sha256:{qh}"},
            )

    fid_aw = ids.new("ntc")
    fid_ctr = ids.new("ntc")
    cid = ids.new("pcl")
    pid = ids.new("pp")

    aw_content = {
        "id": fid_aw,
        "version": 1,
        "classification": "public",
        "rights_tags": ["public:src-a"],
        "notice_type": "award",
        "title": {"value": "某医院彩超采购中标公告", "prov": {"evidence_ref": ev_aw1}},
        "buyer": {"name_raw": "某医院", "prov": {"evidence_ref": ev_aw1}},
        "project_code": {"value": "P-2026-01", "prov": {"evidence_ref": ev_aw1}},
        "published_at": {"value": "2026-12-10T01:00:00Z", "prov": {"evidence_ref": ev_aw1}},
        "observed_at": "2026-12-10T02:00:00Z",
        "recorded_at": "2026-12-10T02:01:00Z",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": ids.new("bdr"),
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "中标公司", "prov": {"evidence_ref": ev_aw1}},
                "price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_aw1}},
                "price_kind": "total",
                "price_kind_prov": {"evidence_ref": ev_aw1},
                "awarded_items": [{
                    "name": {"value": "彩超", "prov": {"evidence_ref": ev_aw1}},
                    "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev_aw2}},
                    "model": {"value": "Resona R9", "prov": {"evidence_ref": ev_aw2}},
                    "quantity": {"value": "1", "unit_raw": "台", "prov": {"evidence_ref": ev_aw2}},
                    "unit_price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_aw2}},
                    "unit_price_unit": {"value": "台", "prov": {"evidence_ref": ev_aw2}},
                }],
            }],
        }],
    }
    ctr_content = {
        "id": fid_ctr,
        "version": 1,
        "classification": "public",
        "rights_tags": ["public:src-a"],
        "notice_type": "contract",
        "title": {"value": "某医院彩超采购合同公告", "prov": {"evidence_ref": ev_ctr1}},
        "buyer": {"name_raw": "某医院", "prov": {"evidence_ref": ev_ctr1}},
        "project_code": {"value": "P-2026-01", "prov": {"evidence_ref": ev_ctr1}},
        "published_at": {"value": "2026-12-15T01:00:00Z", "prov": {"evidence_ref": ev_ctr1}},
        "observed_at": "2026-12-15T02:00:00Z",
        "recorded_at": "2026-12-15T02:01:00Z",
        "contract": {
            "id": ids.new("ctr"),
            "supplier": {"name_raw": "中标公司", "prov": {"evidence_ref": ev_ctr1}},
            "amount": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_ctr1}},
            "items": [{
                "name": {"value": "彩超", "prov": {"evidence_ref": ev_ctr1}},
                "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev_ctr2}},
                "model": {"value": "Resona R9", "prov": {"evidence_ref": ev_ctr2}},
                "quantity": {"value": "1", "unit_raw": "台", "prov": {"evidence_ref": ev_ctr2}},
                "unit_price": {"value": "990000", "currency": "CNY", "prov": {"evidence_ref": ev_ctr2}},
                "unit_price_unit": {"value": "台", "prov": {"evidence_ref": ev_ctr2}},
            }],
        },
    }

    with reqctx.use(reqctx.service("test-aiq")), dom_db.tx() as dconn:
        for fid, sref, rref, nt, cnt in (
            (fid_aw, snp_aw, exr_aw, "award", aw_content),
            (fid_ctr, snp_ctr, exr_ctr, "contract", ctr_content),
        ):
            dconn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, current_version, source_id, source_key, ordinal)
                    VALUES (:id, 'INF-PROC', 'tendering.notice', 1, 'src-a', :id, 1)
                """),
                {"id": fid},
            )
            dconn.execute(
                text("""
                    INSERT INTO dom_fact_versions (fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at)
                    VALUES (:id, 1, CAST(:cnt AS jsonb), :vh, '1.0.0', :sref, :rref, '["/title"]'::jsonb, jsonb_build_array('public:src-a'), now())
                """),
                {"id": fid, "cnt": json.dumps(cnt, ensure_ascii=False), "vh": f"sha256:{'0' * 64}", "sref": sref, "rref": rref},
            )
            dconn.execute(
                text("""
                    INSERT INTO dom_proc_notices_current (
                        fact_id, current_version, source_id, notice_type, procurement_category,
                        title, buyer_name, region_code, published_at, observed_at, recorded_at,
                        first_observed_at, published_at_source, published_at_estimated
                    )
                    VALUES (
                        :id, 1, 'src-a', :nt, 'goods',
                        :title, '某医院', '330100', now(), now(), now(),
                        now(), 'notice_body', false
                    )
                """),
                {"id": fid, "nt": nt, "title": cnt["title"]["value"]},
            )
        c1 = cluster_notice(dconn, aw_content, source_id="src-a", source_key=fid_aw)
        c2 = cluster_notice(dconn, ctr_content, source_id="src-a", source_key=fid_ctr)
        cid = str(c2["cluster_id"] or c1["cluster_id"])
        sync_award_lines_for_notice(dconn, aw_content, source_id="src-a", cluster_id=cid, recompute_cluster=True)
        sync_award_lines_for_notice(dconn, ctr_content, source_id="src-a", cluster_id=cid, recompute_cluster=True)

        # Upsert an async BoQ attachment quote row on fid_aw and verify re-syncing body does NOT clobber it.
        boq_row = build_item_quote_row(
            fact_id=fid_aw,
            fact_version=1,
            snapshot_ref=snp_aw,
            revision_ref=exr_aw,
            source_id="src-a",
            notice_type="award",
            project_id=None,
            cluster_id=cid,
            lot_key_norm="1",
            quote_source="boq_attachment",
            row_ordinal=0,
            item_dict={
                "name": {"value": "探头", "prov": {"evidence_ref": ev_boq}},
                "unit_price": {"value": "50000", "currency": "CNY", "prov": {"evidence_ref": ev_boq}},
                "unit_price_unit": {"value": "把", "prov": {"evidence_ref": ev_boq}},
            },
            winner_name="中标公司",
            winner_org_id=None,
            winner_evidence_ref=ev_aw1,
            buyer_name="某医院",
            buyer_org_id=None,
            region_code=None,
            province_code=None,
            categories=[],
            published_at=datetime.now(timezone.utc),
            observed_at=datetime.now(timezone.utc),
            is_medical=True,
            attachment_sha256="b" * 64,
            attachment_name="boq.xlsx",
            parser_version="boq.v1.0",
        )
        assert boq_row is not None
        assert upsert_boq_item_quotes(dconn, fact_id=fid_aw, attachment_sha256="b" * 64, quote_rows=[boq_row]) == 1
        sync_award_lines_for_notice(dconn, aw_content, source_id="src-a", cluster_id=cid, recompute_cluster=True)
        q_rows = dconn.execute(
            text("SELECT quote_source, is_project_active, unit_price_cny FROM dom_award_item_quotes ORDER BY quote_source")
        ).all()
        by_src = {r[0]: (bool(r[1]), Decimal(str(r[2]))) for r in q_rows}
        # Contract supersedes award inside the cluster (`is_project_active = False` on award, `True` on contract); BoQ preserved.
        assert by_src["body_item"][0] is False
        assert by_src["boq_attachment"][1] == Decimal("50000.0000")
        assert by_src["contract_item"] == (True, Decimal("990000.0000"))

        # Project metadata sync propagates project_id
        dconn.execute(text("UPDATE dom_proc_notices_current SET project_id = :pid"), {"pid": pid})
        AwardLineProjectSyncService.sync_project_metadata_for_notices(
            dconn, notice_ids=[fid_aw, fid_ctr], project_id=pid, project_stage="contract",
        )
        pids = dconn.execute(text("SELECT DISTINCT project_id FROM dom_award_item_quotes")).scalars().all()
        assert pids == [pid]

    # INV-01 check passes with scanned quotes > 0 and 0 orphans
    with reqctx.use(reqctx.service("test-inv01")):
        inv01 = check_inv01_evidence_integrity(dom_db, evd_db)
    assert inv01["status"] == "PASS", inv01
    assert inv01["metrics"]["award_item_quotes_scanned"] == 3
    assert inv01["metrics"]["orphan_award_item_quote_ev_count"] == 0

    # Retraction removes dom_award_item_quotes rows cleanly
    with reqctx.use(reqctx.service("test-retract")), dom_db.tx() as dconn:
        Materializer(None).retract(
            dconn,
            pack_id="INF-PROC",
            source_id="src-a",
            source_key=fid_aw,
            snapshot_ref=snp_aw,
            revision_ref=exr_aw,
            reason_code="non_procurement",
        )
        aw_left = dconn.execute(
            text("SELECT count(*) FROM dom_award_item_quotes WHERE fact_id = :fid"),
            {"fid": fid_aw},
        ).scalar_one()
        assert aw_left == 0

    # Backfill runs idempotently over remaining contract notice
    with reqctx.use(reqctx.service("mq-award-item-quotes-backfill")):
        bf = backfill_body_item_quotes(dom_db, batch_size=50, dry_run=False)
    assert bf["notices_scanned"] == 1
    assert bf["quotes_written"] == 1


def test_search_award_items_pg_percentiles_filters_and_live_revocation(plane) -> None:
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.domain_intelligence.application.read_transport import routes

    evd_db, dom_db, _, _, _ = plane
    snp_a, exr_a = ids.new("snp"), ids.new("exr")
    snp_b, exr_b = ids.new("snp"), ids.new("exr")
    ev_a, ev_b = ids.new("ev"), ids.new("ev")

    with reqctx.use(reqctx.service("test-aiq-search")), evd_db.tx() as econn:
        for seq_i, (sid, src) in enumerate(((snp_a, "zhejiang-zfcg"), (snp_b, "src-revoked")), start=1):
            econn.execute(
                text("""
                    INSERT INTO evd_snapshots (
                        id, source_id, source_key, seq, normalized_hash, raw_sha256,
                        artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at
                    )
                    VALUES (
                        :id, :src, :sk, :seq, :nh, :rh,
                        :aref, :dref, 'text/html', 'doc.html@1.0.0', jsonb_build_array('public:' || :src), now()
                    )
                """),
                {
                    "id": sid,
                    "src": src,
                    "sk": sid,
                    "seq": seq_i,
                    "nh": f"sha256:{'b' * 64}",
                    "rh": f"sha256:{'b' * 64}",
                    "aref": f"raw/{'b' * 64}",
                    "dref": f"normalized/doc/1/{sid}.json",
                },
            )
        for rid, sid in ((exr_a, snp_a), (exr_b, snp_b)):
            econn.execute(
                text("""
                    INSERT INTO evd_extraction_revisions (
                        id, snapshot_id, pack_id, pack_version, extractor, quality_status, facts, warnings
                    )
                    VALUES (:id, :sid, 'INF-PROC', '1.0.0', 'proc.result-notice@0.3.0', 'ok', '[]'::jsonb, '[]'::jsonb)
                """),
                {"id": rid, "sid": sid},
            )
        for eid, sid, qh in ((ev_a, snp_a, "a" * 64), (ev_b, snp_b, "b" * 64)):
            econn.execute(
                text("""
                    INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                    VALUES (:id, :sid, 'doc.html@1.0.0', '{"block": 0}'::jsonb, :qh)
                """),
                {"id": eid, "sid": sid, "qh": f"sha256:{qh}"},
            )

    fids = [ids.new("ntc") for _ in range(4)]
    pids = [ids.new("pp") for _ in range(4)]
    with reqctx.use(reqctx.service("test-aiq-search")), dom_db.tx() as dconn:
        rows_spec = [
            (fids[0], pids[0], "zhejiang-zfcg", snp_a, exr_a, "330100", "330000", "body_item", Decimal("100000.0000"), Decimal("200000.0000"), "explicit_unit_price", True, "explicit_discrete_unit_price", ev_a),
            (fids[1], pids[1], "zhejiang-zfcg", snp_a, exr_a, "330200", "330000", "boq_attachment", Decimal("140000.0000"), Decimal("140000.0000"), "explicit_unit_price", True, "explicit_discrete_unit_price", ev_a),
            (fids[2], pids[2], "zhejiang-zfcg", snp_a, exr_a, "330100", "330000", "contract_item", None, Decimal("900000.0000"), "line_total_only", False, "missing_unit_price", ev_a),
            (fids[3], pids[3], "src-revoked", snp_b, exr_b, "330100", "330000", "body_item", Decimal("50000.0000"), Decimal("50000.0000"), "explicit_unit_price", True, "explicit_discrete_unit_price", ev_b),
        ]
        for idx, (fid, pid, src, snp, exr, reg, prov, qsrc, up, tp, pbasis, comp, reason, ev) in enumerate(rows_spec):
            dconn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                    VALUES (:fid, 'INF-PROC', 'tendering.notice', :src, :fid, :ord, 1)
                """),
                {"fid": fid, "src": src, "ord": idx + 1},
            )
            dconn.execute(
                text("""
                    INSERT INTO dom_fact_versions (
                        fact_id, version, content, value_hash, schema_version,
                        snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at
                    )
                    VALUES (
                        :fid, 1, '{"classification":"public"}'::jsonb, :vh, '1.0.0',
                        :snp, :exr, '["/title"]'::jsonb, jsonb_build_array('public:' || :src), now()
                    )
                """),
                {"fid": fid, "vh": f"sha256:{'0' * 64}", "snp": snp, "exr": exr, "src": src},
            )
            qid = ids.new("aiq")
            dconn.execute(
                text("""
                    INSERT INTO dom_award_item_quotes (
                        quote_id, fact_id, fact_version, snapshot_ref, revision_ref, source_id, notice_type,
                        project_id, cluster_id, lot_key_norm, quote_source, row_ordinal,
                        item_name, item_name_norm, brand_raw, brand_canonical, model_raw, model_norm,
                        buyer_name, winner_name, region_code, province_code, categories,
                        published_at, observed_at, quantity_value, quantity_unit_raw, quantity_unit_norm,
                        unit_price_cny, unit_price_unit_raw, unit_price_unit_norm, total_price_cny,
                        tax_regime, price_basis, is_comparable_unit_price, comparability_reason,
                        arithmetic_checked, arithmetic_consistent, is_stage_active, is_project_active, is_content_dup,
                        item_evidence_ref, unit_price_evidence_ref
                    )
                    VALUES (
                        :qid, :fid, 1, :snp, :exr, :src, 'award',
                        :pid, :fid, '1', :qsrc, :ord,
                        '多参数监护仪', '多参数监护仪', '迈瑞', '迈瑞', 'BeneVision N15', 'BENEVISIONN15',
                        '浙江某医院', '杭州供应商', :reg, :prov, ARRAY['medical_equipment']::text[],
                        now() - make_interval(days => :ord), now(), 1, '台', '台',
                        :up, :up_unit_raw, :up_unit_norm, :tp,
                        'tax_included', :pbasis, :comp, :reason,
                        true, true, true, true, false,
                        :ev, :up_ev
                    )
                """),
                {
                    "qid": qid,
                    "fid": fid,
                    "snp": snp,
                    "exr": exr,
                    "src": src,
                    "pid": pid,
                    "qsrc": qsrc,
                    "ord": idx,
                    "reg": reg,
                    "prov": prov,
                    "up": up,
                    "up_unit_raw": "台" if up is not None else None,
                    "up_unit_norm": "台" if up is not None else "unknown",
                    "tp": tp,
                    "pbasis": pbasis,
                    "comp": comp,
                    "reason": reason,
                    "ev": ev,
                    "up_ev": ev if up is not None else None,
                },
            )

    revoked_sources = {"src-revoked"}
    rights_down = False

    def _admit(op, dtos, _dl):
        assert op == "data.search_award_items"
        if rights_down:
            raise PermissionError("rights unavailable")
        for d in dtos:
            sid = d.get("source_id")
            if sid in revoked_sources:
                raise PermissionError(f"revoked: {sid}")
        return lambda _dl: None

    queries = Queries(dom_db, allowed=lambda *_: True)

    class _NoEvidence:
        pass

    route_map = routes(queries, _NoEvidence(), admit=_admit, evidence_groups=lambda *_: [])
    op, handler = route_map["/internal/v1/data/search-award-items"]
    assert op == "data.search_award_items"

    user_ctx = reqctx.Context(reqctx.Principal("usr_1", "user"), "tnt_1", "cn", "interactive")
    with reqctx.use(user_ctx):
        # Brand alias "Mindray" + model normalization "benevision-n15": revoked source excluded cleanly.
        prep = handler(
            {"brand": "Mindray", "model": "benevision-n15", "sort": "published_desc", "limit": 2, "offset": 0},
            deadline=None,
        )
        res = prep.payload
        assert res["total_quotes"] == 3
        assert res["comparable_quotes"] == 2
        assert res["distinct_project_count"] == 3
        assert res["has_more"] is True
        assert len(res["items"]) == 2
        assert len(res["price_groups"]) == 1
        pg = res["price_groups"][0]
        assert pg["brand_canonical"] == "迈瑞"
        assert pg["model_norm"] == "BENEVISIONN15"
        assert pg["unit"] == "台"
        assert pg["comparable_count"] == 2
        assert pg["min_unit_price_cny"] == 100000.0
        assert pg["p50_unit_price_cny"] == 120000.0
        assert pg["max_unit_price_cny"] == 140000.0

        # Zero inline evidence / snapshot_ref / revision_ref / source_id / rights_tags leak
        for item in res["items"]:
            for forbidden in ("snapshot_ref", "revision_ref", "source_id", "rights_tags", "inline_evidence", "snippet"):
                assert forbidden not in item
            assert item["evidence_refs"]["item"] == ev_a

        # Filter by region='330000' and verify region_bounds populated
        prep_reg = handler({"brand": "Mindray", "region": "330000", "comparable_only": True}, deadline=None)
        assert prep_reg.payload["total_quotes"] == 2
        assert prep_reg.payload["region_bounds"] == ["330000"]

        # Filter by quote_sources=['boq_attachment']
        prep_boq = handler({"quote_sources": ["boq_attachment"], "comparable_only": True}, deadline=None)
        assert prep_boq.payload["total_quotes"] == 1
        assert prep_boq.payload["items"][0]["unit_price_cny"] == 140000.0

        # Fail-closed when rights service rejects request-level admission
        rights_down = True
        try:
            handler({"brand": "迈瑞"}, deadline=None)
            raise AssertionError("expected PermissionError when rights denied")
        except PermissionError:
            pass


def test_stage21_model_brand_normalization_ordinal_filter_and_outliers() -> None:
    ev_a = ids.new("ev")
    snp = ids.new("snp")
    exr = ids.new("exr")
    fid = ids.new("ntc")
    now = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)

    # 1. Generic placeholders & attachment boilerplate normalization
    for generic in ("定制", "按需定制", "国标", "标准", "常规", "详见附件", "按招标文件要求提供"):
        assert normalize_model(generic) is None, f"expected None for placeholder {generic!r}"
    assert normalize_model("HOH-KF-900MAX（具体详见附件）") == "HOHKF900MAX"
    assert normalize_model("部分投标产品规格型号（Vivid 系列）") == "VIVID系列"

    def _row(name: str, *, brand: str | None, model: str | None, qty: str | None = "1", qty_u: str | None = "台", up: str | None = "10000", up_u: str | None = "台", tp: str | None = None):
        item = {"name": {"value": name, "prov": {"evidence_ref": ev_a}}}
        if brand is not None:
            item["brand"] = {"value": brand, "prov": {"evidence_ref": ev_a}}
        if model is not None:
            item["model"] = {"value": model, "prov": {"evidence_ref": ev_a}}
        if qty is not None:
            item["quantity"] = {"value": qty, **({"unit_raw": qty_u} if qty_u else {})}
        if up is not None:
            item["unit_price"] = {"value": up, "currency": "CNY", "prov": {"evidence_ref": ev_a}}
        if up_u is not None:
            item["unit_price_unit"] = {"value": up_u}
        if tp is not None:
            item["total_price"] = {"value": tp, "currency": "CNY", "prov": {"evidence_ref": ev_a}}
        return build_item_quote_row(
            fact_id=fid,
            fact_version=1,
            snapshot_ref=snp,
            revision_ref=exr,
            source_id="src-a",
            notice_type="award",
            project_id=None,
            cluster_id=None,
            lot_key_norm="1",
            quote_source="body_item",
            row_ordinal=0,
            item_dict=item,
            winner_name="某供应商",
            winner_org_id=None,
            winner_evidence_ref=ev_a,
            buyer_name="某医院",
            buyer_org_id=None,
            region_code="330100",
            province_code="330000",
            categories=["medical_equipment"],
            published_at=now,
            observed_at=now,
            is_medical=True,
        )

    # 2. Pure ordinal item_name skipped completely
    assert _row("1", brand=None, model=None, up=None, up_u=None) is None
    assert _row("（二）", brand=None, model=None, up=None, up_u=None) is None

    # 3. Combined brand+model split & brand prefix stripping
    r_dji = _row("无人机", brand="大疆", model="大疆、DJI Avata 360", up="5886", up_u="套", qty_u="套")
    assert r_dji is not None and r_dji["brand_canonical"] == "大疆" and r_dji["model_norm"] == "DJIAVATA360"

    r_xt = _row("测量仪", brand="兴泰、XT5582A", model="兴泰、XT5582A", up="420", up_u="件", qty_u="件")
    assert r_xt is not None and r_xt["brand_canonical"] == "兴泰" and r_xt["model_norm"] == "XT5582A"

    r_gt = _row("风速仪", brand="戈泰 FBT-G01", model="戈泰 FBT-G01", up="5550", up_u="套", qty_u="套")
    assert r_gt is not None and r_gt["brand_canonical"] == "戈泰" and r_gt["model_norm"] == "FBTG01"

    r_midea = _row("空调", brand="美的", model="美的1.5匹变频冷暖挂机KFR35GWG31A", up="2990", up_u="台")
    assert r_midea is not None and r_midea["brand_canonical"] == "美的" and r_midea["model_norm"] == "1.5匹变频冷暖挂机KFR35GWG31A"

    r_eq = _row("支架", brand="Renova", model="Renova", up="5000", up_u="个", qty_u="个")
    assert r_eq is not None and r_eq["brand_canonical"] == "Renova" and r_eq["model_norm"] is None

    # 4. Multi-brand, bundled rental text, and unverified small consumable ceiling -> non-comparable
    r_14m = _row(
        "生化免疫类试剂集中采购配送及相关设备租赁项目",
        brand="强盛生物、贝克曼",
        model="",
        qty="3",
        qty_u=None,
        up="14000000",
        up_u="盒",
    )
    assert r_14m is not None
    assert r_14m["brand_canonical"] is None
    assert r_14m["is_comparable_unit_price"] is False
    assert r_14m["comparability_reason"] == "bundled_or_pro_rata_scope"

    r_multi3 = _row(
        "药房设备及器具",
        brand="海尔生物医疗、天罗Suma、深圳诺博",
        model="HOH-KF-900MAX（具体详见附件）",
        qty="1",
        qty_u="套",
        up="4390000",
        up_u="套",
    )
    assert r_multi3 is not None
    assert r_multi3["brand_canonical"] is None
    assert r_multi3["model_norm"] == "HOHKF900MAX"
    assert r_multi3["is_comparable_unit_price"] is False
    assert r_multi3["comparability_reason"] == "bundled_or_pro_rata_scope"

    r_vial_600k = _row(
        "柑橘木虱防治药剂",
        brand="江苏克胜",
        model="",
        qty="1",
        qty_u=None,
        up="600000",
        up_u="瓶",
    )
    assert r_vial_600k is not None
    assert r_vial_600k["is_comparable_unit_price"] is False
    assert r_vial_600k["comparability_reason"] == "bundled_or_pro_rata_scope"

    # Genuine <= 100k consumable box & arithmetic-verified high-value pack remain comparable
    r_box_30k = _row("STR 扩增试剂盒", brand="AB", model="VFP", qty="3", qty_u="盒", up="30380", up_u="盒")
    assert r_box_30k is not None and r_box_30k["is_comparable_unit_price"] is True

    r_box_arith = _row(
        "高精度核素校准源",
        brand="标准源",
        model="SRC-100",
        qty="2",
        qty_u="盒",
        up="150000",
        up_u="盒",
        tp="300000",
    )
    assert r_box_arith is not None and r_box_arith["is_comparable_unit_price"] is True


def test_stage21_staged_source_exclusion_and_price_groups_sql_guard(plane) -> None:
    """Real PG: staged sources & (NULL,NULL)/(brand,NULL) buckets cannot leak via /search-award-items or backfill."""
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.domain_intelligence.application.read_transport import routes

    _, dom_db, _, _, _ = plane
    ev_a = ids.new("ev")

    with reqctx.use(reqctx.service("test-stage21-aiq")), dom_db.tx() as conn:
        for idx, (src, item_name, brand, model, unit_p) in enumerate((
            ("shaanxi-government-procurement", "staged彩超", "迈瑞", "N15", 115000),
            ("src-a", "某无型号设备", None, None, 999999),
            ("src-a", "试剂卡A", "维德维康", None, 40),
            ("src-a", "试剂卡B", "维德维康", None, 2380),
            ("src-a", "真实监护仪", "迈瑞", "N15", 120000),
        )):
            fid = ids.new("ntc")
            snp = ids.new("snp")
            exr = ids.new("exr")
            qid = ids.new("aiq")
            conn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                    VALUES (:fid, 'INF-PROC', 'tendering.proc_notice', :src, :sk, :ord, 1)
                """),
                {"fid": fid, "src": src, "sk": f"sk-{fid}", "ord": idx + 100},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_versions (
                        fact_id, version, content, value_hash, schema_version,
                        snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at
                    )
                    VALUES (
                        :fid, 1, '{"classification":"public"}'::jsonb, :vh, '1.0.0',
                        :snp, :exr, '["/title"]'::jsonb, jsonb_build_array('public:' || :src), now()
                    )
                """),
                {"fid": fid, "vh": f"sha256:{'0' * 64}", "snp": snp, "exr": exr, "src": src},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_award_item_quotes (
                        quote_id, fact_id, fact_version, snapshot_ref, revision_ref, source_id, notice_type,
                        lot_key_norm, quote_source, row_ordinal, item_name, item_name_norm,
                        brand_canonical, model_norm, region_code, province_code, categories,
                        observed_at, quantity_value, quantity_unit_norm, unit_price_cny,
                        unit_price_unit_raw, unit_price_unit_norm, tax_regime, price_basis,
                        is_comparable_unit_price, comparability_reason, arithmetic_checked,
                        is_stage_active, is_project_active, is_content_dup, item_evidence_ref
                    )
                    VALUES (
                        :qid, :fid, 1, :snp, :exr, :src, 'award',
                        '1', 'body_item', 0, :iname, :inorm,
                        :brand, :model, '330100', '330000', ARRAY['medical_equipment']::text[],
                        now(), 1, '台', :up, '台', '台', 'unknown', 'explicit_unit_price',
                        true, 'explicit_discrete_unit_price', false,
                        true, true, false, :ev
                    )
                """),
                {
                    "qid": qid, "fid": fid, "snp": snp, "exr": exr, "src": src,
                    "iname": item_name, "inorm": item_name.strip().lower(),
                    "brand": brand, "model": model, "up": unit_p, "ev": ev_a,
                },
            )

    admitted_checked: list[str] = []

    def _admit(_op, dtos, _dl):
        for d in dtos:
            if d.get("source_id"):
                admitted_checked.append(d["source_id"])
        return lambda _dl: None

    class _NoEv:
        pass

    route_map = routes(Queries(dom_db, allowed=lambda *_: True), _NoEv(), admit=_admit, evidence_groups=lambda *_: [])
    _, handler = route_map["/internal/v1/data/search-award-items"]
    with reqctx.use(reqctx.Context(reqctx.Principal("usr_1", "user"), "tnt_1", "cn", "interactive")):
        res = handler({"comparable_only": True, "limit": 20}, deadline=None).payload
        assert "shaanxi-government-procurement" not in admitted_checked
        # Only ("迈瑞", "N15", "台") forms a price group; (None, None) and ("维德维康", None) are excluded!
        assert len(res["price_groups"]) == 1
        assert res["price_groups"][0]["brand_canonical"] == "迈瑞"
        assert res["price_groups"][0]["model_norm"] == "N15"
        assert res["total_quotes"] == 4

    # Backfill deletes any pre-existing staged rows cleanly
    with reqctx.use(reqctx.service("test-stage21-backfill")):
        summary = backfill_body_item_quotes(dom_db, excluded_sources=frozenset({"shaanxi-government-procurement"}))
        assert summary["excluded_quotes_deleted"] == 1
        with dom_db.tx() as conn:
            rem = conn.execute(
                text("SELECT COUNT(*) FROM dom_award_item_quotes WHERE source_id = 'shaanxi-government-procurement'")
            ).scalar_one()
            assert rem == 0


def test_r30_sku_hygiene_unit_inheritance_multimodel_and_org_ids() -> None:
    # 1. Junk/truncated units collapse to 'unknown'; qualifiers stripped.
    assert normalize_unit("元/台(含税)") == "台"
    assert normalize_unit("每瓶液不小于") == "unknown"
    assert normalize_unit("二级能效或以") == "unknown"
    assert normalize_unit("/把") == "把"

    # 2. Invalid ordinal lot-label item names rejected.
    ev = "ev_" + "A" * 26
    obs = datetime(2026, 12, 18, 1, 0, tzinfo=timezone.utc)
    lot_lbl = build_item_quote_row(
        fact_id="ntc_" + "1" * 26,
        fact_version=1,
        snapshot_ref="snp_" + "1" * 26,
        revision_ref="rev_" + "1" * 26,
        source_id="zhejiang-government-procurement",
        notice_type="award",
        project_id=None,
        cluster_id=None,
        lot_key_norm="1",
        quote_source="body_item",
        row_ordinal=0,
        item_dict={"name": {"value": "标项二", "prov": {"evidence_ref": ev}}},
        winner_name=None,
        winner_org_id=None,
        winner_evidence_ref=None,
        buyer_name=None,
        buyer_org_id=None,
        region_code="330000",
        province_code="330000",
        categories=["medical_equipment"],
        published_at=obs,
        observed_at=obs,
        is_medical=True,
    )
    assert lot_lbl is None

    # 3. Multi-model & multi-brand rows are NOT comparable; glued ASCII prefix DJI stripped; qty unit inherited.
    multi_model_row = build_item_quote_row(
        fact_id="ntc_" + "2" * 26,
        fact_version=1,
        snapshot_ref="snp_" + "1" * 26,
        revision_ref="rev_" + "1" * 26,
        source_id="zhejiang-government-procurement",
        notice_type="award",
        project_id=None,
        cluster_id=None,
        lot_key_norm="1",
        quote_source="body_item",
        row_ordinal=0,
        item_dict={
            "name": {"value": "彩色多普勒超声", "prov": {"evidence_ref": ev}},
            "brand": {"value": "GE", "prov": {"evidence_ref": ev}},
            "model": {"value": "Voluson Expert 20 Premium 、Vivid E95 Aurora", "prov": {"evidence_ref": ev}},
            "quantity": {"value": "2", "unit_raw": "套", "prov": {"evidence_ref": ev}},
            "unit_price": {"value": "2090000", "currency": "CNY", "prov": {"evidence_ref": ev}},
            "unit_price_unit": {"value": "套", "prov": {"evidence_ref": ev}},
        },
        winner_name="杭州测试医疗有限公司",
        winner_org_id=None,
        winner_evidence_ref=ev,
        buyer_name="浙江大学医学院附属第一医院",
        buyer_org_id=None,
        region_code="330100",
        province_code="330000",
        categories=["medical_equipment"],
        published_at=obs,
        observed_at=obs,
        is_medical=True,
    )
    assert multi_model_row is not None
    assert multi_model_row["is_comparable_unit_price"] is False
    assert multi_model_row["comparability_reason"] == "bundled_or_pro_rata_scope"

    multi_brand_row = build_item_quote_row(
        fact_id="ntc_" + "3" * 26,
        fact_version=1,
        snapshot_ref="snp_" + "1" * 26,
        revision_ref="rev_" + "1" * 26,
        source_id="zhejiang-government-procurement",
        notice_type="award",
        project_id=None,
        cluster_id=None,
        lot_key_norm="1",
        quote_source="body_item",
        row_ordinal=0,
        item_dict={
            "name": {"value": "监护仪", "prov": {"evidence_ref": ev}},
            "brand": {"value": "迈瑞/飞利浦", "prov": {"evidence_ref": ev}},
            "model": {"value": "N15", "prov": {"evidence_ref": ev}},
            "quantity": {"value": "1", "unit_raw": "台", "prov": {"evidence_ref": ev}},
            "unit_price": {"value": "50000", "currency": "CNY", "prov": {"evidence_ref": ev}},
            "unit_price_unit": {"value": "台", "prov": {"evidence_ref": ev}},
        },
        winner_name=None,
        winner_org_id=None,
        winner_evidence_ref=None,
        buyer_name=None,
        buyer_org_id=None,
        region_code="330100",
        province_code="330000",
        categories=["medical_equipment"],
        published_at=obs,
        observed_at=obs,
        is_medical=True,
    )
    assert multi_brand_row is not None
    assert multi_brand_row["is_comparable_unit_price"] is False
    assert multi_brand_row["brand_canonical"] is None

    # 4. Glued ASCII brand prefix stripping + qty_unit_norm inheritance + company-name junk brand guard.
    dji_row = build_item_quote_row(
        fact_id="ntc_" + "4" * 26,
        fact_version=1,
        snapshot_ref="snp_" + "1" * 26,
        revision_ref="rev_" + "1" * 26,
        source_id="zhejiang-government-procurement",
        notice_type="award",
        project_id=None,
        cluster_id=None,
        lot_key_norm="1",
        quote_source="body_item",
        row_ordinal=0,
        item_dict={
            "name": {"value": "无人机", "prov": {"evidence_ref": ev}},
            "brand": {"value": "大疆", "prov": {"evidence_ref": ev}},
            "model": {"value": "DJIAIR3S", "prov": {"evidence_ref": ev}},
            "quantity": {"value": "2", "unit_raw": "架", "prov": {"evidence_ref": ev}},
            "unit_price": {"value": "12500", "currency": "CNY", "prov": {"evidence_ref": ev}},
            "unit_price_unit": {"value": "元", "prov": {"evidence_ref": ev}},
            "manufacturer": {"name_raw": "深圳市大疆创新科技有限公司"},
        },
        winner_name="杭州测试科技有限公司",
        winner_org_id=None,
        winner_evidence_ref=ev,
        buyer_name="杭州市测试局",
        buyer_org_id=None,
        region_code="330100",
        province_code="330000",
        categories=["it_software"],
        published_at=obs,
        observed_at=obs,
        is_medical=False,
    )
    assert dji_row is not None
    assert dji_row["brand_canonical"] == "大疆"
    assert dji_row["model_norm"] == "AIR3S"
    assert dji_row["unit_price_unit_norm"] == "架"
    assert dji_row["is_comparable_unit_price"] is True
    assert dji_row["manufacturer_org_id"] is not None

    # 5. Deterministic org_id derivation inside extract_body_item_quotes.
    fact = {
        "id": "ntc_" + "5" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "医院设备采购中标公告", "prov": {"evidence_ref": ev}},
        "buyer": {"name_raw": "浙江大学医学院附属第一医院", "prov": {"evidence_ref": ev}},
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "杭州测试医疗有限公司", "prov": {"evidence_ref": ev}},
                        "awarded_items": [
                            {
                                "name": {"value": "农药", "prov": {"evidence_ref": ev}},
                                "brand": {"value": "曲阜市尔福农药厂(有限责任公司)", "prov": {"evidence_ref": ev}},
                                "quantity": {"value": "10", "unit_raw": "箱", "prov": {"evidence_ref": ev}},
                                "unit_price": {"value": "200", "currency": "CNY", "prov": {"evidence_ref": ev}},
                            }
                        ],
                    }
                ],
            }
        ],
        "observed_at": obs.isoformat(),
    }
    extracted = extract_body_item_quotes(
        fact,
        source_id="zhejiang-government-procurement",
        fact_version=1,
        snapshot_ref="snp_" + "1" * 26,
        revision_ref="rev_" + "1" * 26,
    )
    assert len(extracted) == 1
    assert extracted[0]["brand_canonical"] is None
    assert extracted[0]["unit_price_unit_norm"] == "箱"
    assert extracted[0]["buyer_org_id"] is not None and extracted[0]["buyer_org_id"].startswith("org_")
    assert extracted[0]["winner_org_id"] is not None and extracted[0]["winner_org_id"].startswith("org_")


def test_r30_brand_split_preserves_single_chinese_brands_with_he_ji_yu():
    """R30 E5: bare 和/及/与 must not split legitimate single Chinese brands into is_multi_brand=True."""
    from miaoqia.domain_intelligence.domain.award_item_quotes import _resolve_brand_and_model

    for single in ("万和", "协和", "泰和", "仁和", "与光"):
        _bc, _mn, is_multi = _resolve_brand_and_model(
            brand_raw=single, model_raw="M-100", item_name="测试设备", is_medical=False
        )
        assert is_multi is False, f"{single} was falsely flagged multi-brand"

    for multi in ("迈瑞、飞利浦", "迈瑞 及 飞利浦", "迈瑞及飞利浦"):
        _bc, _mn, is_multi = _resolve_brand_and_model(
            brand_raw=multi, model_raw=None, item_name="彩超", is_medical=True
        )
        assert is_multi is True, f"{multi} should be multi-brand"


def test_ws5_glued_brands_custom_placeholder_oxygen_fertilizer_and_project_suffix():
    """WS5: glued product-series prefixes, placeholder '定制' non-comparable, oxygen/fertilizer allowed, project-title suffix rejected."""
    from miaoqia.domain_intelligence.domain.award_item_quotes import (
        _is_invalid_item_name,
        _resolve_brand_and_model,
        build_item_quote_row,
    )

    ev_a = ids.new("ev")
    snp = ids.new("snp")
    exr = ids.new("exr")
    fid = ids.new("ntc")
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)

    bc_hw, mn_hw, multi_hw = _resolve_brand_and_model(
        brand_raw=None, model_raw="CLOUDENGINES87004", item_name="交换机", is_medical=False
    )
    assert bc_hw == "华为" and mn_hw == "S87004" and multi_hw is False

    bc_dj, mn_dj, multi_dj = _resolve_brand_and_model(
        brand_raw=None, model_raw="MATRICE400", item_name="无人机", is_medical=False
    )
    assert bc_dj == "大疆" and mn_dj == "400" and multi_dj is False

    assert _is_invalid_item_name("某医院数字化系统采购项目") is True
    assert _is_invalid_item_name("彩色多普勒超声诊断仪") is False

    r_custom = build_item_quote_row(
        fact_id=fid, fact_version=1, snapshot_ref=snp, revision_ref=exr,
        source_id="src-a", notice_type="award", project_id=None, cluster_id=None,
        lot_key_norm="1", quote_source="body_item", row_ordinal=0,
        item_dict={
            "name": {"value": "办公桌", "prov": {"evidence_ref": ev_a}},
            "model": {"value": "定制", "prov": {"evidence_ref": ev_a}},
            "unit_price": {"value": "1200", "currency": "CNY", "prov": {"evidence_ref": ev_a}},
            "unit_price_unit": {"value": "套"},
        },
        winner_name="甲公司", winner_org_id=None, winner_evidence_ref=ev_a,
        buyer_name="乙单位", buyer_org_id=None, region_code="330100", province_code="330000",
        categories=["office_equipment"], published_at=now, observed_at=now, is_medical=False,
    )
    assert r_custom is not None and r_custom["is_comparable_unit_price"] is False
    assert r_custom["comparability_reason"] == "placeholder_model_custom"

    r_oxy = build_item_quote_row(
        fact_id=fid, fact_version=1, snapshot_ref=snp, revision_ref=exr,
        source_id="src-a", notice_type="award", project_id=None, cluster_id=None,
        lot_key_norm="1", quote_source="body_item", row_ordinal=1,
        item_dict={
            "name": {"value": "医用氧气", "prov": {"evidence_ref": ev_a}},
            "model": {"value": "99.5%医用级", "prov": {"evidence_ref": ev_a}},
            "unit_price": {"value": "1200", "currency": "CNY", "prov": {"evidence_ref": ev_a}},
            "unit_price_unit": {"value": "吨"},
        },
        winner_name="甲气体公司", winner_org_id=None, winner_evidence_ref=ev_a,
        buyer_name="乙医院", buyer_org_id=None, region_code="330100", province_code="330000",
        categories=["medical_equipment"], published_at=now, observed_at=now, is_medical=True,
    )
    assert r_oxy is not None and r_oxy["is_comparable_unit_price"] is True

    r_fert = build_item_quote_row(
        fact_id=fid, fact_version=1, snapshot_ref=snp, revision_ref=exr,
        source_id="src-a", notice_type="award", project_id=None, cluster_id=None,
        lot_key_norm="1", quote_source="body_item", row_ordinal=2,
        item_dict={
            "name": {"value": "化肥", "prov": {"evidence_ref": ev_a}},
            "model": {"value": "NPK15-15-15", "prov": {"evidence_ref": ev_a}},
            "unit_price": {"value": "3100", "currency": "CNY", "prov": {"evidence_ref": ev_a}},
            "unit_price_unit": {"value": "吨"},
        },
        winner_name="甲农资公司", winner_org_id=None, winner_evidence_ref=ev_a,
        buyer_name="乙农场", buyer_org_id=None, region_code="330100", province_code="330000",
        categories=["goods"], published_at=now, observed_at=now, is_medical=False,
    )
    assert r_fert is not None and r_fert["is_comparable_unit_price"] is True

    # Embedded OCR space inside glued brand series (e.g. "CloudEn gine S8700-4") still maps to 华为.
    r_ce_space = build_item_quote_row(
        fact_id=fid, fact_version=1, snapshot_ref=snp, revision_ref=exr,
        source_id="src-a", notice_type="award", project_id=None, cluster_id=None,
        lot_key_norm="1", quote_source="body_item", row_ordinal=3,
        item_dict={
            "name": {"value": "支持IPv6/IPv4双栈的三层核心交换机", "prov": {"evidence_ref": ev_a}},
            "model": {"value": "CloudEn gine S8700-4", "prov": {"evidence_ref": ev_a}},
            "unit_price": {"value": "30000", "currency": "CNY", "prov": {"evidence_ref": ev_a}},
            "unit_price_unit": {"value": "台"},
        },
        winner_name="甲网络公司", winner_org_id=None, winner_evidence_ref=ev_a,
        buyer_name="乙单位", buyer_org_id=None, region_code="330100", province_code="330000",
        categories=["it_software"], published_at=now, observed_at=now, is_medical=False,
    )
    assert r_ce_space is not None and r_ce_space["brand_canonical"] == "华为"


def test_price_groups_equal_weight_per_project_and_deduped_comparable_quotes(plane) -> None:
    """5-lot VBP project at 793,700 + 1 standalone project at 180,000 yields p50=486,850 (1 project = 1 weight)."""
    from miaoqia.domain_intelligence.application.read_transport import routes
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.kernel import ids, reqctx

    _, dom_db, _, _, _ = plane
    now = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    ev = ids.new("ev")
    snp = ids.new("snp")
    exr = ids.new("exr")
    fid_vbp = ids.new("ntc")
    pid_vbp = ids.new("pp")
    fid_std = ids.new("ntc")
    pid_std = ids.new("pp")
    fid_dup = ids.new("ntc")

    insert_sql = text("""
        INSERT INTO dom_award_item_quotes (
            quote_id, fact_id, fact_version, snapshot_ref, revision_ref, source_id, notice_type,
            project_id, cluster_id, lot_key_norm, quote_source, row_ordinal,
            item_name, item_name_norm, brand_raw, brand_canonical, model_raw, model_norm,
            winner_name, winner_org_id, buyer_name, region_code, province_code,
            categories, published_at, observed_at,
            unit_price_cny, unit_price_unit_raw, unit_price_unit_norm,
            tax_regime, delivery_scope, price_basis, is_comparable_unit_price, comparability_reason,
            item_evidence_ref, unit_price_evidence_ref, winner_evidence_ref
        ) VALUES (
            :qid, :fid, 1, :snp, :exr, 'src-eq', 'award',
            :pid, NULL, :lot, :qsrc, :ord,
            '全自动生化分析仪', '全自动生化分析仪', '贝克曼', '贝克曼', 'DXC700AU', 'DXC700AU',
            '甲公司', 'org_W1', '乙医院', '330100', '330000',
            ARRAY['medical_equipment']::text[], :now, :now,
            :up, '台', '台',
            'unknown', 'unknown', 'explicit_unit_price', true, 'explicit_discrete_unit_price',
            :ev, :ev, :ev
        )
    """)
    with reqctx.use(reqctx.service("test-eq-weight")):
        with dom_db.tx() as conn:
            for ord_idx, fid in enumerate((fid_vbp, fid_std, fid_dup), start=1):
                conn.execute(
                    text("""
                        INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                        VALUES (:fid, 'INF-PROC', 'tendering.proc_notice', 'src-eq', :sk, :ord, 1)
                    """),
                    {"fid": fid, "sk": f"sk-{fid}", "ord": ord_idx},
                )
                conn.execute(
                    text("""
                        INSERT INTO dom_fact_versions (
                            fact_id, version, content, value_hash, schema_version,
                            snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at
                        )
                        VALUES (
                            :fid, 1, '{"classification":"public"}'::jsonb, :vh, '1.0.0',
                            :snp, :exr, '["/title"]'::jsonb, '["public:src-eq"]'::jsonb, :now
                        )
                    """),
                    {"fid": fid, "vh": f"sha256:{ord_idx:064x}", "snp": snp, "exr": exr, "now": now},
                )
            for lot_idx in range(1, 6):
                conn.execute(insert_sql, {
                    "qid": ids.new("aiq"), "fid": fid_vbp, "snp": snp, "exr": exr,
                    "pid": pid_vbp, "lot": str(lot_idx), "qsrc": "body_item", "ord": lot_idx,
                    "now": now, "up": Decimal("793700"), "ev": ev,
                })
            # Duplicate quote for same (project, lot='1', winner, item, model, unit) must NOT inflate comparable_quotes.
            conn.execute(insert_sql, {
                "qid": ids.new("aiq"), "fid": fid_dup, "snp": snp, "exr": exr,
                "pid": pid_vbp, "lot": "1", "qsrc": "contract_item", "ord": 1,
                "now": now, "up": Decimal("793700"), "ev": ev,
            })
            conn.execute(insert_sql, {
                "qid": ids.new("aiq"), "fid": fid_std, "snp": snp, "exr": exr,
                "pid": pid_std, "lot": "1", "qsrc": "body_item", "ord": 1,
                "now": now, "up": Decimal("180000"), "ev": ev,
            })

    queries = Queries(dom_db, allowed=lambda *_: True)

    class _NoEv:
        pass

    _, handler = routes(
        queries, _NoEv(),
        admit=lambda *_: (lambda _dl: None),
        evidence_groups=lambda *_: [],
    )["/internal/v1/data/search-award-items"]
    with reqctx.use(reqctx.Context(reqctx.Principal("usr_eq", "user"), "tnt_eq", "cn", "interactive")):
        res = handler({"brand": "贝克曼", "model": "DXC700AU"}, deadline=None).payload
        assert res["comparable_quotes"] == 6
        assert len(res["items"]) == 6
        assert res["distinct_project_count"] == 2
        assert len(res["price_groups"]) == 1
        pg = res["price_groups"][0]
        assert pg["distinct_project_count"] == 2
        assert pg["comparable_count"] == 6
        assert pg["min_unit_price_cny"] == 180000.0
        assert pg["max_unit_price_cny"] == 793700.0
        assert pg["p50_unit_price_cny"] == 486850.0


def test_ws_r32_6_collapsed_count_and_sku_hygiene():
    from miaoqia.domain_intelligence.domain.award_item_quotes import (
        _BUNDLED_OR_SERVICE_RE,
        _strip_brand_prefix_from_model,
        build_item_quote_row,
    )
    from miaoqia.domain_intelligence.domain.notice_projection import collapsed_project_notice_count

    # 1) collapsed_project_notice_count collapses 72h near-dup mirrors & is_content_dup
    assert collapsed_project_notice_count([
        {"notice_type": "award", "title": {"value": "某医院彩超采购中标结果公告"}, "published_at": "2026-12-10T08:00:00Z"},
        {"notice_type": "award", "title": {"value": "某医院彩超采购中标结果公告"}, "published_at": "2026-12-11T08:00:00Z"},
        {"notice_type": "tender", "title": {"value": "某医院彩超采购招标公告"}, "published_at": "2026-12-01T08:00:00Z"},
    ]) == 2
    assert collapsed_project_notice_count([
        {"notice_type": "award", "title": {"value": "某医院彩超采购中标结果公告"}, "cluster_id": "pcl_1"},
        {"notice_type": "award", "title": {"value": "某医院彩超采购中标结果公告（转载）"}, "cluster_id": "pcl_1", "is_content_dup": True},
    ]) == 1

    # 2) H3C alphanumeric brand prefix stripped from model
    assert _strip_brand_prefix_from_model("H3CS5560X-30C-EI", brand_raw="H3C", brand_canonical="H3C", is_medical=False) == "S5560X-30C-EI"

    # 3) Vehicle bundle rejected from unit-price benchmarking
    assert _BUNDLED_OR_SERVICE_RE.search("移动体检车") is not None
    assert _BUNDLED_OR_SERVICE_RE.search("核酸检测车") is not None

    # 4) delivery_scope deterministic fallback
    ev = "ev_" + "0" * 26
    row = build_item_quote_row(
        fact_id="ntc_" + "0" * 26,
        fact_version=1,
        snapshot_ref="snp_" + "0" * 26,
        revision_ref="exr_" + "0" * 26,
        source_id="zhejiang-ggzy",
        notice_type="award",
        project_id="pp_" + "0" * 26,
        cluster_id="pcl_" + "0" * 26,
        lot_key_norm="1",
        quote_source="body_item",
        row_ordinal=0,
        item_dict={
            "name": {"value": "数字化彩超", "prov": {"evidence_ref": ev}},
            "spec": {"value": "含安装调试及培训", "prov": {"evidence_ref": ev}},
            "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev}},
            "model": {"value": "Resona 7", "prov": {"evidence_ref": ev}},
            "quantity": 1,
            "unit_price": {"value": "500000", "currency": "CNY", "prov": {"evidence_ref": ev}},
        },
        winner_name="甲公司",
        winner_org_id=None,
        winner_evidence_ref=ev,
        buyer_name="某医院",
        buyer_org_id=None,
        region_code="330100",
        province_code="330000",
        categories=["medical_equipment"],
        published_at=None,
        observed_at=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
        is_medical=True,
        is_content_dup=False,
    )
    assert row is not None and row["delivery_scope"] == "delivered_and_installed"


def test_canonicalize_delivery_scope_closed_enum_and_noise_rejection() -> None:
    from miaoqia.domain_intelligence.domain.award_item_quotes import canonicalize_delivery_scope

    assert canonicalize_delivery_scope("含安装）项目（第一包）中标结果公告") is None
    assert canonicalize_delivery_scope("裸机不含安装") == "equipment_only"
    assert canonicalize_delivery_scope("安装调试及培训") == "delivered_and_installed"
    assert canonicalize_delivery_scope("免费质保5年") == "delivered_with_warranty"
    assert canonicalize_delivery_scope("送货上门") == "delivered_only"
    assert canonicalize_delivery_scope("交货期：30天") is None
    assert canonicalize_delivery_scope("含安装）项目（第一包）中标结果公告", spec_raw="含安装调试") == "delivered_and_installed"


def test_batch_b_macro_taxonomy_future_date_and_sku_units() -> None:
    from datetime import datetime, timezone
    from decimal import Decimal
    from miaoqia.sdk import canon as _canon
    from miaoqia.sdk.canon.amount_policy import (
        is_macro_total_investment_context,
        is_specialty_subpackage_title,
    )
    from miaoqia.domain_intelligence.domain.award_item_quotes import (
        _DISCRETE_UNIT_ALIASES,
        evaluate_comparability,
    )
    from miaoqia.domain_intelligence.domain.notice_projection import (
        extract_search_metadata_fields,
        resolve_effective_published_at,
    )

    # 1) Macro capex last-match offset & specialty subpackage guard
    assert is_macro_total_investment_context("", "本次招标控制价1000万元，项目总投资", "9.11亿元") is True
    assert is_macro_total_investment_context("", "项目总投资9.11亿元，其中本次招标预算", "1000万元") is False
    assert is_specialty_subpackage_title("某某大厦幕墙专业分包施工招标公告") is True
    assert is_specialty_subpackage_title("某某医疗中心电梯采购标段") is True

    # 2) Taxonomy FPs & EPC material parenthetical spec
    assert "it_software" not in _canon.classify_title_subject_categories("安徽省应急管理系统制式服装采购项目")
    assert "security_weak_current" not in _canon.classify_title_subject_categories("某医院卡尔史托斯4K摄像头采购")
    assert _canon.is_epc_material_goods_title("某某铁路物资（铸钢件）采购中标结果") is True
    assert "medical_equipment" in _canon.classify_title_subject_categories("某县医院医学装备提升建设项目")

    # 3) Empty categories fallback via medical Tier-A brand (Mindray)
    meta = extract_search_metadata_fields({
        "id": "ntc_01TESTMINDRAY0000000000001",
        "notice_type": "award",
        "title": {"value": "某院采购结果公告"},
        "observed_at": "2026-12-20T01:00:00Z",
        "recorded_at": "2026-12-20T01:00:00Z",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "某医疗科技公司"},
                "awarded_items": [{"name": {"value": "设备"}, "brand": {"value": "迈瑞"}}],
            }],
        }],
    })
    assert "medical_equipment" in (meta.get("categories") or [])

    # 4) CST calendar-day future rejection for notice_body
    obs = datetime(2026, 12, 21, 9, 8, 24, tzinfo=timezone.utc)  # 2026-12-21 17:08:24 CST
    fut_body = datetime(2026, 12, 21, 16, 0, 0, tzinfo=timezone.utc)  # 2026-12-22 00:00:00 CST (next CST day!)
    eff_dt, eff_src, eff_est = resolve_effective_published_at(fut_body, None, obs, obs)
    assert eff_dt == obs and eff_src == "observed_fallback" and eff_est is True

    # 5) Expanded discrete units & lump-sum '批' -> line_total_only
    assert _DISCRETE_UNIT_ALIASES.get("人份") == "人份"
    assert _DISCRETE_UNIT_ALIASES.get("测试") == "测试"
    res = evaluate_comparability(
        item_name="检验设备一批",
        brand_canonical=None,
        model_norm=None,
        spec_raw=None,
        raw_unit_price_cny=Decimal("50000"),
        unit_price_unit_norm="批",
        unit_price_evidence_ref="ev_1",
        total_price_cny=Decimal("50000"),
        total_price_evidence_ref="ev_1",
        quantity_value=Decimal("1"),
        quantity_unit_norm="批",
        categories=[],
    )
    assert res["price_basis"] == "line_total_only"
    assert res["is_comparable_unit_price"] is False


def test_stage_f5_unitless_equipment_guards_never_fabricate_over_stated_or_proxy_rows() -> None:
    from miaoqia.domain_intelligence.domain.award_item_quotes import build_item_quote_row, normalize_unit

    ev = ids.new("ev")
    snp = ids.new("snp")
    exr = ids.new("exr")
    fid = ids.new("ntc")
    now = datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc)

    def _mk(name: str, *, brand: str | None, model: str | None, qty: str = "1", qty_u: str | None = None, up: str = "5000000", up_u: str | None = "元", tp: str = "5000000"):
        item: dict = {
            "name": {"value": name, "prov": {"evidence_ref": ev}},
            "quantity": {"value": qty, **({"unit_raw": qty_u} if qty_u else {})},
            "unit_price": {"value": up, "currency": "CNY", "prov": {"evidence_ref": ev}},
            "total_price": {"value": tp, "currency": "CNY", "prov": {"evidence_ref": ev}},
        }
        if brand is not None:
            item["brand"] = {"value": brand, "prov": {"evidence_ref": ev}}
        if model is not None:
            item["model"] = {"value": model, "prov": {"evidence_ref": ev}}
        if up_u is not None:
            item["unit_price_unit"] = {"value": up_u}
        return build_item_quote_row(
            fact_id=fid, fact_version=1, snapshot_ref=snp, revision_ref=exr,
            source_id="src-a", notice_type="award", project_id=None, cluster_id=None,
            lot_key_norm="1", quote_source="body_item", row_ordinal=0,
            item_dict=item, winner_name="某医疗器械公司", winner_org_id=None, winner_evidence_ref=ev,
            buyer_name="某医院", buyer_org_id=None, region_code="330100", province_code="330000",
            categories=["medical_equipment"], published_at=now, observed_at=now, is_medical=True,
        )

    assert normalize_unit("台/套") == "台"
    assert normalize_unit("台、套") == "台"
    assert normalize_unit("单价(元)") == "unknown"

    # 1. Explicit non-comparable '批' MUST NOT be overwritten to '台'
    r_batch = _mk("医用磁共振成像设备", brand="飞利浦", model="Ingenia Elition", qty="1", qty_u="批", up="15885000", tp="15885000")
    assert r_batch is not None
    assert r_batch["is_comparable_unit_price"] is False
    assert r_batch["unit_price_unit_norm"] != "台"

    # 2. CCGP '(核心产品)' multi-item proxy MUST NOT become comparable '台'
    r_core = _mk("交通管理设备", brand="海康威视", model="IDS-TCEC00(核心产品)", qty="1", qty_u=None, up="3056073", tp="3056073")
    assert r_core is not None
    assert r_core["is_comparable_unit_price"] is False

    # 3. Engineering/repair item name MUST NOT become comparable '台'
    r_repair = _mk("病房电梯更换及维修", brand="蒂森克虏伯", model="MATE200MR", qty="1", qty_u=None, up="2563600", tp="2563600")
    assert r_repair is not None
    assert r_repair["is_comparable_unit_price"] is False

    # 4. Product family '系列' MUST NOT become comparable '台' without disclosed unit
    r_series = _mk("CT系统", brand="GE", model="Revolution系列", qty="1", qty_u=None, up="9685000", tp="9685000")
    assert r_series is not None
    assert r_series["is_comparable_unit_price"] is False

    # 5. Genuine unitless discrete medical device with exact arithmetic & concrete brand+model normalizes unit without fabricating raw text
    r_mri = _mk("放疗模拟定位3.0T磁共振成像系统", brand="联影", model="uMR Omega", qty="1", qty_u=None, up="24500000", up_u="单价(元)", tp="24500000")
    assert r_mri is not None
    assert r_mri["quantity_unit_raw"] is None
    assert r_mri["unit_price_unit_norm"] == "台"
    assert r_mri["is_comparable_unit_price"] is True






