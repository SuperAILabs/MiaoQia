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
from miaoqia.domain_intelligence.domain.award_lines import extract_award_lines
from pathlib import Path as _LegacyPath
import importlib.util as _legacy_ilu

def _load_legacy_resolve_cluster_line_activity():
    _spec = _legacy_ilu.spec_from_file_location("_legacy_line_activity", _LegacyPath(__file__).resolve().parent / "_legacy_line_activity.py")
    assert _spec is not None and _spec.loader is not None
    _mod = _legacy_ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    return _mod.resolve_cluster_line_activity

resolve_cluster_line_activity = _load_legacy_resolve_cluster_line_activity()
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


def test_w5_single_lot_same_day_rebid_reopens_prior_award():
    t_awd = datetime(2026, 12, 9, 11, 39, tzinfo=timezone.utc)
    t_reb = datetime(2026, 12, 9, 13, 9, tzinfo=timezone.utc)
    rows = [
        {
            "line_id": "awl_01",
            "fact_id": "ntc_01E0",
            "notice_type": "award",
            "stage": "award",
            "stage_rank": 3,
            "lot_key_norm": "1",
            "lot_name": "算力及智能体租赁开发服务项目（二次）",
            "title": "庆阳市公安局算力及智能体租赁开发服务项目（二次）中标公告",
            "published_at": t_awd,
            "observed_at": t_awd,
            "is_content_dup": False,
            "is_stage_active": False,
            "is_project_active": False,
            "is_budget_active": False,
            "effective_amount_cny": None,
            "lot_amount_cny": None,
            "budget_cny": None,
        },
        {
            "line_id": "awl_02",
            "fact_id": "ntc_01EC",
            "notice_type": "tender",
            "stage": "tender",
            "stage_rank": 1,
            "lot_key_norm": "1",
            "lot_name": "算力及智能体租赁开发服务",
            "title": "庆阳市公安局算力及智能体租赁开发服务项目（三次）招标公告",
            "published_at": t_reb,
            "observed_at": t_reb,
            "is_content_dup": False,
            "is_stage_active": False,
            "is_project_active": False,
            "is_budget_active": False,
            "effective_amount_cny": Decimal("2200000.00"),
            "lot_amount_cny": Decimal("2200000.00"),
            "budget_cny": Decimal("2200000.00"),
        },
    ]
    out = resolve_cluster_line_activity(rows)
    by_id = {r["line_id"]: r for r in out}
    assert by_id["awl_01"]["is_project_active"] is False
    assert by_id["awl_01"]["superseded_reason"] == "reopened_next_round"
    assert by_id["awl_02"]["is_project_active"] is True


def test_w5_contract_notice_prefers_award_amount_over_doubled_contract_amount():
    from miaoqia.domain_intelligence.application.projects import (
        _merge_lot_member_fields,
        _pick_project_award_amount,
    )

    m = {
        "id": "ntc_01M94NG6A3PJK41ENTFBRC9C95",
        "notice_type": "contract",
        "title": {"value": "某项目合同公告"},
        "award_amount": {"value": "5677519.76", "currency": "CNY", "prov": {"evidence_ref": "ev_A"}},
        "contract": {
            "amount": {"value": "11355039.52", "currency": "CNY", "prov": {"evidence_ref": "ev_C"}},
            "supplier": {"name_raw": "湖南汇海建设工程有限公司"},
        },
        "lots": [{"lot_key": "1"}],
    }
    assert ProjectLotLedger.extract_notice_money_amount(m) == Decimal("5677519.76")
    picked = _pick_project_award_amount([m], [])
    assert picked is not None and picked["value"] == "5677519.76"
    entry = {
        "id": "lot_01",
        "lot_key": "1",
        "name": None,
        "status": None,
        "budget": None,
        "max_price": None,
        "award_amount": None,
        "_notice_award": None,
        "_contract_amts": [],
        "_contract_amt_seen": set(),
        "_winners": [],
        "_win_by_name": {},
        "_win_seen": set(),
        "bid_results": [],
        "items": [],
        "brands": [],
        "deadlines": [],
        "source_notice_ids": [],
    }
    _merge_lot_member_fields(entry, [], m, {"lot_key": "1"})
    assert len(entry["_contract_amts"]) == 1
    assert entry["_contract_amts"][0][0]["value"] == "5677519.76"
    assert entry["_contract_amts"][0][1] == Decimal("5677519.76")
    assert entry["_winners"][0]["price"]["value"] == "5677519.76"


def test_w5_5_boq_snapshot_excluded_from_replay_and_cleaning_sql(monkeypatch):
    import pathlib
    import pytest
    from miaoqia.evidence.application import cleaning

    class _DummyCtx:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    class _DummyDB:
        def tx(self):
            return _DummyCtx()

    monkeypatch.setattr(
        cleaning,
        "_load_snapshot_context",
        lambda _conn, sid: {
            "snapshot": {
                "id": sid,
                "source_id": "sjtu-cg",
                "source_key": "boq:abc123",
                "document_ref": "normalized/boq.att/1.0.0/x.json",
                "media_type": "application/pdf",
                "rights_tags": ["public:sjtu-cg"],
                "observed_at": datetime(2026, 12, 20, tzinfo=timezone.utc),
                "pipeline_version": "boq.att@1.0.0",
            },
            "latest_revision": None,
            "latest_rule_revision": None,
            "attachments": [],
        },
    )
    with pytest.raises(ValueError, match="auxiliary BoQ attachment snapshot"):
        cleaning.replay_snapshot(_DummyDB(), None, "packs", snapshot_id="snp_01TESTBOQ00000000000000000")

    cleaning_src = pathlib.Path(cleaning.__file__).read_text()
    assert cleaning_src.count("source_key NOT LIKE 'boq:%'") >= 5
    assert cleaning_src.count("NOT LIKE 'boq.att%'") >= 5

    ovl_src = (pathlib.Path(cleaning.__file__).parent / "overlay_composer.py").read_text()
    assert "source_key NOT LIKE 'boq:%'" in ovl_src
    assert "NOT LIKE 'boq.att%'" in ovl_src
    assert "startswith(\"boq.att\")" in ovl_src


def test_w5_5_pause_notice_ignores_boilerplate_termination_heading():
    from miaoqia_pack_procurement.extractors.amendment_notice import AmendmentNoticeExtractor
    from miaoqia_pack_procurement.extractors.termination_notice import TerminationNoticeExtractor

    pause_doc = Document({
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "滦南县水利局滦南县2026年农村供水水质检测项目（第六次）竞争性谈判暂停公告"},
            {"index": 1, "kind": "paragraph", "text": "二、项目终止的原因"},
            {"index": 2, "kind": "paragraph", "text": "采购人采购需求发生变化，现暂停本次采购活动，待后续重新开展采购活动时将发布采购公告。"},
        ]
    })
    assert TerminationNoticeExtractor().applies(pause_doc, {}) is False
    assert AmendmentNoticeExtractor().applies(pause_doc, {}) is True

    real_term_doc = Document({
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "某项目竞争性谈判暂停及变更公告"},
            {"index": 1, "kind": "paragraph", "text": "二、项目终止的原因"},
            {"index": 2, "kind": "paragraph", "text": "有效投标人不足三家，本项目终止。"},
        ]
    })
    assert TerminationNoticeExtractor().applies(real_term_doc, {}) is True


def test_w5_5_inv01_checks_boq_phantom_notices():
    import pathlib

    inv_path = (
        pathlib.Path(__file__).resolve().parents[3]
        / "runtimes"
        / "data"
        / "src"
        / "miaoqia"
        / "runtime_data"
        / "invariant_gate.py"
    )
    src = inv_path.read_text()
    assert "boq_phantom_notices_count" in src
    assert "f.source_key LIKE 'boq:%'" in src
    assert "and boq_phantom_count == 0" in src
