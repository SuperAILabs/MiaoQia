"""Unit tests for W1 Wave C1 pure domain modules (ProjectLotLedger & brand_attribution)."""
from __future__ import annotations

from decimal import Decimal

from pathlib import Path as _LegacyPath
import importlib.util as _legacy_ilu

def _load_legacy_resolve_cluster_line_activity():
    _spec = _legacy_ilu.spec_from_file_location("_legacy_line_activity", _LegacyPath(__file__).resolve().parent / "_legacy_line_activity.py")
    assert _spec is not None and _spec.loader is not None
    _mod = _legacy_ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    return _mod.resolve_cluster_line_activity

resolve_cluster_line_activity = _load_legacy_resolve_cluster_line_activity()
from miaoqia.domain_intelligence.domain.clustering import evaluate_cluster_match
from miaoqia.domain_intelligence.domain.brand_attribution import (
    classify_brand_attribution_scope,
    resolve_exact_brands_for_winner,
)
from miaoqia.domain_intelligence.domain.project_lot_ledger import ProjectLotLedger
from miaoqia.domain_intelligence.domain.project_lots import LotKeyCanonicalizer


def test_project_lot_ledger_absorbs_same_supplier_multi_lot_contract():
    # Mirrors pp_01M9S65FS33C6350PW1B0AYV3A (1,498,000 + 1,471,200 == 2,969,200)
    absorbed = ProjectLotLedger.match_unnumbered_contract_to_lots(
        notice_type="contract",
        notice_amount=Decimal("2969200"),
        candidate_lot_keys=["k:超声设备", "k:中频治疗仪"],
        lot_award_amounts={"k:超声设备": "1498000", "k:中频治疗仪": "1471200"},
    )
    assert absorbed == ["k:超声设备", "k:中频治疗仪"]


def test_project_lot_ledger_absorbs_unique_subset_sum_contract():
    # Mirrors pp_01M9DW80AESM2DEYS32HMCMHPM (subset of awarded lots matches contract total)
    absorbed = ProjectLotLedger.match_unnumbered_contract_to_lots(
        notice_type="contract",
        notice_amount=Decimal("11437700"),
        candidate_lot_keys=["k:1", "k:2", "k:3"],
        lot_award_amounts={"k:1": "5000000", "k:2": "6437700", "k:3": "1199000"},
    )
    assert absorbed == ["k:1", "k:2"]


def test_project_lot_ledger_does_not_absorb_unmatched_amount():
    absorbed = ProjectLotLedger.match_unnumbered_contract_to_lots(
        notice_type="contract",
        notice_amount=Decimal("999999"),
        candidate_lot_keys=["k:1", "k:2"],
        lot_award_amounts={"k:1": "1498000", "k:2": "1471200"},
    )
    assert absorbed == []


def test_project_lot_ledger_flags_redundant_synthetic_lot1_contract():
    lots = [
        {"lot_key": "超声设备", "status": "awarded", "award_amount": {"value": "1498000", "currency": "CNY"}},
        {"lot_key": "中频治疗仪", "status": "awarded", "award_amount": {"value": "1471200", "currency": "CNY"}},
        {"lot_key": "1", "status": "contracted", "award_amount": {"value": "2969200", "currency": "CNY"}},
    ]
    redundant = ProjectLotLedger.find_redundant_unpartitioned_contract_keys(
        lots,
        unpartitioned_keys=LotKeyCanonicalizer.UNPARTITIONED_LOT_KEYS,
    )
    assert redundant == [2]


def test_project_lot_ledger_suppresses_partial_max_price():
    assert ProjectLotLedger.should_suppress_partial_project_money(lots_with_money_count=1, total_confirmed_lots=5) is True
    assert ProjectLotLedger.should_suppress_partial_project_money(lots_with_money_count=5, total_confirmed_lots=5) is False
    assert ProjectLotLedger.should_suppress_partial_project_money(lots_with_money_count=1, total_confirmed_lots=1) is False


def test_brand_attribution_blocks_cross_lot_spillover():
    # Winner A won Philips DSA (lot 1); Winner B won Mindray DR (lot 2).
    brand_lines = [
        {
            "lot_key_norm": "1",
            "brand": "飞利浦",
            "winner_org_ids": ["org_A"],
            "attribution_basis": "direct",
            "attribution_scope": "lot_exact",
            "is_project_active": True,
            "is_stage_active": True,
            "is_content_dup": False,
        },
        {
            "lot_key_norm": "2",
            "brand": "迈瑞",
            "winner_org_ids": ["org_B"],
            "attribution_basis": "direct",
            "attribution_scope": "lot_exact",
            "is_project_active": True,
            "is_stage_active": True,
            "is_content_dup": False,
        },
    ]
    w_a = {"lot_key_norm": "1", "winner_org_id": "org_A", "is_project_active": True, "is_stage_active": True}
    w_b = {"lot_key_norm": "2", "winner_org_id": "org_B", "is_project_active": True, "is_stage_active": True}
    assert resolve_exact_brands_for_winner(w_a, brand_lines) == ["飞利浦"]
    assert resolve_exact_brands_for_winner(w_b, brand_lines) == ["迈瑞"]
    assert classify_brand_attribution_scope(lot_key_norm="1", winner_count_in_lot=1, brand_count_in_lot=1) == "lot_exact"
    assert classify_brand_attribution_scope(lot_key_norm="all", winner_count_in_lot=2, brand_count_in_lot=2) == "notice_unscoped"


def test_project_lot_ledger_absorbs_unique_size_one_subset_and_rejects_tie():
    absorbed = ProjectLotLedger.match_unnumbered_contract_to_lots(
        notice_type="contract",
        notice_amount=Decimal("1498000"),
        candidate_lot_keys=["k:中频治疗仪", "k:超声设备"],
        lot_award_amounts={"k:中频治疗仪": "1471200", "k:超声设备": "1498000"},
    )
    assert absorbed == ["k:超声设备"]

    tie = ProjectLotLedger.match_unnumbered_contract_to_lots(
        notice_type="contract",
        notice_amount=Decimal("100"),
        candidate_lot_keys=["k:1", "k:2"],
        lot_award_amounts={"k:1": "100", "k:2": "100"},
    )
    assert tie == []


def test_resolve_cluster_line_activity_absorbs_unnumbered_contract_matching_subset():
    # Shape 1: pp_01M9S65F (award 1,471,200 + award 1,498,000 + contract|1 1,498,000 -> total 2,969,200)
    rows_s65f = [
        {
            "line_id": "al_1",
            "fact_id": "f_awd",
            "stage": "award",
            "stage_rank": 2,
            "notice_type": "award",
            "lot_key_norm": "中频治疗仪",
            "winner_name": "上海申卫医疗器械有限公司",
            "pro_rata_amount_cny": Decimal("1471200"),
            "is_content_dup": False,
        },
        {
            "line_id": "al_2",
            "fact_id": "f_awd",
            "stage": "award",
            "stage_rank": 2,
            "notice_type": "award",
            "lot_key_norm": "超声设备",
            "winner_name": "上海申卫医疗器械有限公司",
            "pro_rata_amount_cny": Decimal("1498000"),
            "is_content_dup": False,
        },
        {
            "line_id": "al_3",
            "fact_id": "f_ctr",
            "stage": "contract",
            "stage_rank": 3,
            "notice_type": "contract",
            "lot_key_norm": "1",
            "winner_name": "上海申卫医疗器械有限公司",
            "pro_rata_amount_cny": Decimal("1498000"),
            "is_content_dup": False,
        },
    ]
    out_s65f = resolve_cluster_line_activity(rows_s65f)
    by_id = {r["line_id"]: r for r in out_s65f}
    assert by_id["al_1"]["is_project_active"] is True
    assert by_id["al_2"]["is_project_active"] is True
    assert by_id["al_3"]["is_project_active"] is False
    assert by_id["al_3"]["superseded_reason"] == "absorbed_by_named_lot"
    assert by_id["al_3"]["superseded_by_line_id"] == "al_2"
    active_sum = sum(r["pro_rata_amount_cny"] for r in out_s65f if r["is_project_active"])
    assert active_sum == Decimal("2969200")

    # Shape 2: pp_01M9DW80 (named lots incl. 包2 2,898,800 + 包4 1,199,000 + contract|1 2,898,800)
    rows_dw80 = [
        {
            "line_id": "al_a",
            "fact_id": "f_awd",
            "stage": "award",
            "stage_rank": 2,
            "notice_type": "award",
            "lot_key_norm": "2",
            "winner_name": "上海海弗",
            "pro_rata_amount_cny": Decimal("2898800"),
            "is_content_dup": False,
        },
        {
            "line_id": "al_b",
            "fact_id": "f_awd",
            "stage": "award",
            "stage_rank": 2,
            "notice_type": "award",
            "lot_key_norm": "4",
            "winner_name": "上海海弗",
            "pro_rata_amount_cny": Decimal("1199000"),
            "is_content_dup": False,
        },
        {
            "line_id": "al_c",
            "fact_id": "f_awd",
            "stage": "award",
            "stage_rank": 2,
            "notice_type": "award",
            "lot_key_norm": "3",
            "winner_name": "其他供应商",
            "pro_rata_amount_cny": Decimal("8538900"),
            "is_content_dup": False,
        },
        {
            "line_id": "al_d",
            "fact_id": "f_ctr",
            "stage": "contract",
            "stage_rank": 3,
            "notice_type": "contract",
            "lot_key_norm": "1",
            "winner_name": "上海海弗",
            "pro_rata_amount_cny": Decimal("2898800"),
            "is_content_dup": False,
        },
    ]
    out_dw80 = resolve_cluster_line_activity(rows_dw80)
    by_id_dw = {r["line_id"]: r for r in out_dw80}
    assert by_id_dw["al_d"]["is_project_active"] is False
    assert by_id_dw["al_d"]["superseded_reason"] == "absorbed_by_named_lot"
    assert by_id_dw["al_d"]["superseded_by_line_id"] == "al_a"
    assert sum(r["pro_rata_amount_cny"] for r in out_dw80 if r["is_project_active"]) == Decimal("12636700")

    # Single named award with DIFFERENT amount must NOT absorb unpartitioned contract|1
    rows_diff = [
        {
            "line_id": "al_1",
            "fact_id": "f_awd",
            "stage": "award",
            "stage_rank": 2,
            "notice_type": "award",
            "lot_key_norm": "2",
            "winner_name": "某公司",
            "pro_rata_amount_cny": Decimal("100000"),
            "is_content_dup": False,
        },
        {
            "line_id": "al_2",
            "fact_id": "f_ctr",
            "stage": "contract",
            "stage_rank": 3,
            "notice_type": "contract",
            "lot_key_norm": "1",
            "winner_name": "某公司",
            "pro_rata_amount_cny": Decimal("500000"),
            "is_content_dup": False,
        },
    ]
    out_diff = resolve_cluster_line_activity(rows_diff)
    assert all(r["is_project_active"] for r in out_diff)


def test_evaluate_cluster_match_blocks_distinct_numeric_and_sibling_suffix_codes():
    base = {
        "source_id": "national-public-resources",
        "source_tier": 4,
        "scope": "main",
        "region_code": "320200",
        "province_prefix": "32",
        "buyer_equiv_key": "name:中国电信股份有限公司无锡分公司",
        "buyer_name_norm": "中国电信股份有限公司无锡分公司",
        "stage_bucket": "opportunity",
        "effective_pub_at": "2026-11-10T00:00:00Z",
        "body_sha256": "a" * 64,
        "body_simhash": 0x1111111111111111,
    }
    a = {
        **base,
        "fact_id": "ntc_01W1B0000000000000000001",
        "code_norm": "260900200",
        "code_base_norm": "260900200",
        "code_high_entropy": False,
        "core_title_norm": "中国电信股份有限公司无锡分公司梁溪区数字化集成项目260900200",
        "title_stem_len": 34,
    }
    b = {
        **base,
        "fact_id": "ntc_01W1B0000000000000000002",
        "code_norm": "260900201",
        "code_base_norm": "260900201",
        "code_high_entropy": False,
        "core_title_norm": "中国电信股份有限公司无锡分公司梁溪区数字化集成项目260900201",
        "title_stem_len": 34,
        "body_sha256": "b" * 64,
        "body_simhash": 0xF0F0F0F0F0F0F0F0,
    }
    assert evaluate_cluster_match(a, b) is None

    c = {
        **a,
        "fact_id": "ntc_01W1B0000000000000000003",
        "region_code": "110000",
        "province_prefix": "11",
        "code_norm": "202604",
        "code_base_norm": "202604",
        "core_title_norm": "北京市某单位2026年度医疗设备采购项目202604",
        "title_stem_len": 25,
    }
    d = {
        **b,
        "fact_id": "ntc_01W1B0000000000000000004",
        "region_code": "110000",
        "province_prefix": "11",
        "code_norm": "202605",
        "code_base_norm": "202605",
        "core_title_norm": "北京市某单位2026年度医疗设备采购项目202605",
        "title_stem_len": 25,
    }
    assert evaluate_cluster_match(c, d) is None

    # Sibling suffix codes without a bare parent must NOT fuse via buyer_code_base
    s1 = {
        **base,
        "fact_id": "ntc_01W1B0000000000000000005",
        "code_norm": "CGRW-2026-003745-02",
        "code_base_norm": "CGRW-2026-003745",
        "code_high_entropy": True,
        "core_title_norm": "新疆三利建筑有限责任公司国省道养护工程土工布采购项目",
        "title_stem_len": 26,
    }
    s2 = {
        **base,
        "fact_id": "ntc_01W1B0000000000000000006",
        "code_norm": "CGRW-2026-003745-03",
        "code_base_norm": "CGRW-2026-003745",
        "code_high_entropy": True,
        "core_title_norm": "新疆三利建筑有限责任公司国省道养护工程玻纤布采购项目",
        "title_stem_len": 26,
        "body_sha256": "c" * 64,
        "body_simhash": 0xF0F0F0F0F0F0F0F0,
    }
    assert evaluate_cluster_match(s1, s2) is None

    # Bare parent + child suffix with coherent titles still matches buyer_code_base
    parent = {
        **s1,
        "fact_id": "ntc_01W1B0000000000000000007",
        "code_norm": "CGRW-2026-003745",
        "code_base_norm": "CGRW-2026-003745",
        "stage_bucket": "opportunity",
    }
    child = {
        **s1,
        "fact_id": "ntc_01W1B0000000000000000008",
        "stage_bucket": "award",
        "body_sha256": "d" * 64,
        "body_simhash": 0xF0F0F0F0F0F0F0F0,
    }
    assert evaluate_cluster_match(parent, child) == (1, "high_entropy_code_base", 0.96)
    # Non-HE bare parent + child suffix matches Tier 2 buyer_code_base
    parent_non_he = {**parent, "code_high_entropy": False}
    child_non_he = {**child, "code_high_entropy": False}
    assert evaluate_cluster_match(parent_non_he, child_non_he) == (2, "buyer_code_base", 0.94)


def test_subjects_coherent_blocks_disjoint_embedded_title_codes():
    from miaoqia.sdk.fingerprint import ProjectCodeEntropyAndCoherencePolicy

    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "光互联核心基础元件研发及生产中心建设项目纯水系统采购(HBSJ-202611FJ-228003001)招标公告",
        "光互联核心基础元件研发及生产中心建设项目柴油发电机组采购(HBSJ-202611FJ-228002001)招标公告",
    ) is False
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "中盐化工wrj202612080076防坠器/洗手液（3项）中选结果公告",
        "中盐化工wrj202612080074螺栓（3项）中选结果公告",
    ) is False
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "2026年扬州市普通国省道桥梁结构健康监测项目JKJC-2026-Q2标段中标结果公告",
        "2026年扬州市普通国省道桥梁结构健康监测项目JKJC-2026-Q1标段中标结果公告",
    ) is False
    # Same embedded code or prefix relationship stays coherent
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "光互联核心基础元件研发及生产中心建设项目纯水系统采购(HBSJ-202611FJ-228003001)招标公告",
        "光互联核心基础元件研发及生产中心建设项目纯水系统采购(HBSJ-202611FJ-228003001)中标公告",
    ) is True
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "中国铁塔湘潭市分公司2026年通信基站打击偷盗电服务项目TC269F0KJ失败公告",
        "中国铁塔湘潭市分公司2026年通信基站打击偷盗电服务项目TC269F0KJ-2公开询比公告",
    ) is True
