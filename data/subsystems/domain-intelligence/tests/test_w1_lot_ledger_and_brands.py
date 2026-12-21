"""Unit tests for W1 Wave C1 pure domain modules (ProjectLotLedger & brand_attribution)."""
from __future__ import annotations

from decimal import Decimal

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
