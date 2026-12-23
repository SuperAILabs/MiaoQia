"""Wave W5 unit regression tests (zero DB required)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from miaoqia.domain_intelligence.domain.award_item_quotes import (
    _is_invalid_item_name,
    _is_multi_model,
    _resolve_brand_and_model,
    build_item_quote_row,
    extract_body_item_quotes,
)
from miaoqia.domain_intelligence.domain.award_lines import (
    extract_award_lines,
    resolve_cluster_line_activity,
)
from miaoqia.domain_intelligence.domain.clustering import (
    _same_he_project_sibling_lots,
    elect_cluster_representatives,
)
from miaoqia.domain_intelligence.domain.notice_projection import (
    derive_project_effective_amount_cny,
    extract_search_metadata_fields,
)
from miaoqia.domain_intelligence.domain.project_lot_ledger import ProjectLotLedger
from miaoqia.sdk import Document, ExtractionContext, verify_quote_span_lenient
from miaoqia.sdk.canon.brands import owner_brands_for_org
from miaoqia_pack_procurement.extractors.notice_title import classify_title_text
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor


def test_w5_owner_org_subsidiaries_registered():
    assert "飞利浦" in owner_brands_for_org("飞利浦医疗(苏州)有限公司")
    assert "戴尔" in owner_brands_for_org("戴尔(中国)有限公司")


def test_w5_cross_block_pdf_wrap_verify_lenient():
    doc = Document({
        "blocks": [
            {"index": 0, "kind": "paragraph", "page": 1, "text": "无线蓝牙多"},
            {"index": 1, "kind": "paragraph", "page": 1, "text": "导生理记录"},
            {"index": 2, "kind": "paragraph", "page": 1, "text": "系统"},
        ]
    })
    sp = verify_quote_span_lenient(doc, "无线蓝牙多导生理记录系统")
    assert sp is not None
    assert sp.block == 0
    assert sp.block_end == 2
    assert sp.text.replace("\n", "") == "无线蓝牙多导生理记录系统"


def test_w5_degenerate_title_rejected():
    doc = Document({
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "1"},
            {"index": 1, "kind": "paragraph", "text": "项目名称：上海交通大学高性能计算平台采购项目"},
        ]
    })
    ext = ResultNoticeExtractor()
    sp = ext._title(doc)
    assert sp is not None
    assert sp.text == "上海交通大学高性能计算平台采购项目"


def test_w5_pause_notice_routed_to_amendment():
    assert classify_title_text("大化瑶族自治县第三小学改扩建工程项目暂停公告") == "amendment"
    assert classify_title_text("某某医院设备采购项目终止公告") == "termination"


def test_w5_deterministic_evaluation_method():
    doc = Document({
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "某某医院信息化建设招标公告"},
            {"index": 1, "kind": "paragraph", "text": "评标方法：综合评分法"},
        ]
    })
    assert TenderNoticeExtractor._evaluation_method(doc) == "comprehensive_scoring"


def test_w5_ppp_concession_tag_and_eval_fallback():
    fact = {
        "id": "ntc_01J00000000000000000000001",
        "notice_type": "tender",
        "classification": "public",
        "title": {"value": "G4223高速公路项目特许经营投资人招标公告"},
        "semantic_tags": [{"tag": "综合评分法"}],
        "lots": [{"lot_key": "1"}],
    }
    meta = extract_search_metadata_fields(fact, source_id="hubei-ggzy-construction")
    assert "特许经营/投资人" in meta["semantic_tags"]
    assert "comprehensive_scoring" in meta["evaluation_methods"]


def test_w5_project_lot_ledger_gt12_exact_winner_amount():
    lots = [
        {"lot_key": f"lot_{i}", "status": "awarded", "award_amount": {"value": "100000"}, "winners": [{"name_raw": f"公司{i}"}]}
        for i in range(15)
    ]
    lots.append(
        {"lot_key": "all", "status": "contracted", "award_amount": {"value": "100000"}, "winners": [{"name_raw": "公司7"}]}
    )
    redundant = ProjectLotLedger.find_redundant_unpartitioned_contract_keys(
        lots, unpartitioned_keys=frozenset({"1", "all"})
    )
    assert redundant == [15]


def test_w5_partial_lot_failure_keeps_cluster_awarded():
    approved = [
        {
            "fact_id": "ntc_01A",
            "source_id": "beijing-ccgp",
            "notice_type": "award",
            "project_stage": "awarded",
            "effective_pub_at": "2026-12-11T00:00:00Z",
            "title": "北京老年医院医用设备购置采购项目第13包中标结果公告",
            "lot0_key": "13",
        },
        {
            "fact_id": "ntc_01B",
            "source_id": "beijing-ccgp",
            "notice_type": "failure",
            "project_stage": "failed",
            "effective_pub_at": "2026-12-22T00:00:00Z",
            "title": "北京老年医院医用设备购置采购项目第12包废标公告",
            "lot0_key": "12",
        },
    ]
    res = elect_cluster_representatives(approved, {"beijing-ccgp"})
    assert res["cluster_stage"] == "awarded"


def test_w5_same_he_sibling_lots_seg_only():
    a = {
        "code_high_entropy": True,
        "code_norm": "SDCT2026001-01",
        "code_base_norm": "SDCT2026001",
        "subproject_token": "seg:1",
        "core_title_norm": "中国电信山东分公司ai算力智能一体机集中招标项目",
    }
    b = {
        "code_high_entropy": True,
        "code_norm": "SDCT2026001-02",
        "code_base_norm": "SDCT2026001",
        "subproject_token": "seg:2",
        "core_title_norm": "中国电信山东分公司ai算力智能一体机集中招标项目",
    }
    assert _same_he_project_sibling_lots(a, b) is True
    assert _same_he_project_sibling_lots({**a, "subproject_token": "XM001"}, {**b, "subproject_token": "XM002"}) is False


def test_w5_explicit_lot1_beats_unlabelled_same_bucket():
    lines = [
        {
            "line_id": "awl_unlab",
            "fact_id": "ntc_01UNLAB",
            "stage": "award",
            "stage_rank": 3,
            "notice_type": "award",
            "lot_key_norm": "1",
            "lot_name": None,
            "title": "政务平台运维项目中标公告",
            "winner_name": "中国移动河北",
            "effective_amount_cny": Decimal("680000"),
            "pro_rata_amount_cny": Decimal("680000"),
            "published_at": datetime(2026, 12, 10, tzinfo=timezone.utc),
            "fact_lot_count": 1,
        },
        {
            "line_id": "awl_lot1",
            "fact_id": "ntc_01LOT1",
            "stage": "award",
            "stage_rank": 3,
            "notice_type": "award",
            "lot_key_norm": "1",
            "lot_name": "1包",
            "title": "政务平台运维项目1包中标公告",
            "winner_name": "中国联通河北",
            "effective_amount_cny": Decimal("527000"),
            "pro_rata_amount_cny": Decimal("527000"),
            "published_at": datetime(2026, 12, 10, tzinfo=timezone.utc),
            "fact_lot_count": 1,
        },
    ]
    out_lines = resolve_cluster_line_activity(lines)
    by_id = {r["line_id"]: r for r in out_lines}
    assert by_id["awl_lot1"]["is_stage_active"] is True
    # Distinct-winner umbrella sub-bucketing preserves both parallel package winners (1::w:*),
    # and neither suppresses explicit Lot 1.
    assert by_id["awl_lot1"]["lot_key_norm"] != by_id["awl_unlab"]["lot_key_norm"]
    assert by_id["awl_unlab"]["is_stage_active"] is True


def test_w5_contract_award_line_precedence_matches_notice():
    fact = {
        "id": "ntc_01M94NG6A3PJK41ENTFBRC9C95",
        "version": 1,
        "notice_type": "contract",
        "classification": "public",
        "observed_at": "2026-12-10T00:00:00Z",
        "recorded_at": "2026-12-10T00:00:00Z",
        "title": {"value": "市政人行道日常维护劳务外包项目合同公告"},
        "award_amount": {"value": "5677519.76", "currency": "CNY", "raw": "5677519.76 元"},
        "contract": {
            "amount": {"value": "11355039.52", "currency": "CNY", "raw": "人民币11355039.52元"},
            "supplier": {"name_raw": "湖南汇海建设工程有限公司"},
        },
        "lots": [{"lot_key": "1"}],
    }
    rows = extract_award_lines(fact, source_id="hunan-government-procurement", cluster_id="pcl_1")
    assert len(rows) == 1
    assert rows[0]["effective_amount_cny"] == Decimal("5677519.76")


def test_w5_sku_hygiene_bundle_brand_model_category_tax():
    assert _is_invalid_item_name("上海交通大学工会 2027-2028 年生日蛋糕采购项目") is True
    assert _is_multi_model("主机:YZYT74094显示器:YZYD24009") is True
    bc, mn, _ = _resolve_brand_and_model(
        brand_raw="按采购文件要求及现场情况定制施工",
        model_raw="深海弱光潜标系统",
        item_name="深海弱光潜标系统",
        is_medical=False,
    )
    assert bc is None
    assert mn is None
    bc2, _, _ = _resolve_brand_and_model(
        brand_raw="UINO优锘数字孪生实训平台",
        model_raw="V1.0",
        item_name="实训平台",
        is_medical=False,
    )
    assert bc2 is None
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    row = build_item_quote_row(
        fact_id="ntc_01X",
        fact_version=1,
        snapshot_ref="snp_01X",
        revision_ref="exr_01X",
        source_id="src-a",
        notice_type="award",
        project_id=None,
        cluster_id=None,
        lot_key_norm="1",
        quote_source="body_item",
        row_ordinal=0,
        item_dict={
            "name": {"value": "有机肥", "prov": {"evidence_ref": "ev_01X"}},
            "unit_price": {"value": "800", "currency": "CNY", "raw": "800元/吨（含税）", "prov": {"evidence_ref": "ev_01X"}},
            "unit_price_unit": {"value": "吨"},
        },
        winner_name="某农资公司",
        winner_org_id=None,
        winner_evidence_ref="ev_01X",
        buyer_name="某局",
        buyer_org_id=None,
        region_code="330100",
        province_code="330000",
        categories=["building_materials", "water_conservancy_agriculture"],
        published_at=now,
        observed_at=now,
        is_medical=False,
    )
    assert row is not None
    assert "building_materials" not in row["categories"]
    assert row["tax_regime"] == "tax_included"


def test_w5_derive_project_effective_amount_accepted():
    pdoc = {"notice_type": None, "stage": "accepted", "award_amount": {"value": "123456", "currency": "CNY"}}
    assert derive_project_effective_amount_cny(pdoc) == 123456.0
