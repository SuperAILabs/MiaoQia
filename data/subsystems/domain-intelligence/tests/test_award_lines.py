"""Unit, cross-package parity, and real-PostgreSQL tests for normalized dom_award_lines."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import importlib.util
import json
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import text

from miaoqia import domain_intelligence
from miaoqia.domain_intelligence.application.award_lines import (
    _load_default_excluded_sources,
    backfill_award_lines,
    recompute_cluster_award_lines,
    recompute_excluded_clusters,
    repair_b2_award_lines,
    sync_award_lines_for_notice,
)
from miaoqia.domain_intelligence.domain.award_lines import (
    award_line_id_for,
    canonical_lot_key,
    extract_award_brand_lines,
    extract_award_lines,
    stage_for_notice_type,
)

def _load_legacy_resolve_cluster_line_activity():
    spec = importlib.util.spec_from_file_location(
        "_legacy_line_activity",
        Path(__file__).resolve().parent / "_legacy_line_activity.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.resolve_cluster_line_activity

resolve_cluster_line_activity = _load_legacy_resolve_cluster_line_activity()
from miaoqia.domain_intelligence.domain.project_lots import LotKeyCanonicalizer
from miaoqia.entity_graph.domain.procurement_mentions import (
    profile_key_for,
    public_org_id_for as ent_public_org_id_for,
)
from miaoqia.kernel import db, ids, reqctx
from miaoqia.sdk.canon import org_profile_key, public_org_id_for as sdk_public_org_id_for

NOW_ISO = "2026-12-10T03:00:00Z"


def _base_fact(
    *,
    notice_type: str = "award",
    title: str = "某项目采购公告",
    buyer_name: str = "深圳市某采购中心",
    budget: str | None = None,
    award_amount: str | None = None,
    lots: list[dict] | None = None,
    contract: dict | None = None,
    fact_id: str | None = None,
) -> dict:
    ev_t = ids.new("ev")
    ev_b = ids.new("ev")
    fact: dict = {
        "id": fact_id or ids.new("ntc"),
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "classification": "public",
        "notice_type": notice_type,
        "procurement_category": "goods",
        "title": {"value": title, "prov": {"evidence_ref": ev_t}},
        "buyer": {"name_raw": buyer_name, "prov": {"evidence_ref": ev_b}},
        "location": {"region_code": "440305", "raw": "深圳市南山区", "prov": {"evidence_ref": ev_t}},
        "published_at": {"value": "2026-12-10T01:00:00Z", "prov": {"evidence_ref": ev_t}},
        "observed_at": NOW_ISO,
        "recorded_at": "2026-12-10T03:01:00Z",
    }
    if budget is not None:
        fact["budget"] = {"value": budget, "currency": "CNY", "raw": f"{budget}元", "prov": {"evidence_ref": ev_t}}
    if award_amount is not None:
        fact["award_amount"] = {"value": award_amount, "currency": "CNY", "raw": f"{award_amount}元", "prov": {"evidence_ref": ev_t}}
    if lots is not None:
        fact["lots"] = lots
    if contract is not None:
        fact["contract"] = contract
    return fact


def test_canonical_lot_key_and_stage_mapping():
    cases = [
        (None, "1"),
        ("01", "1"),
        ("第2标段", "2"),
        ("标包三", "3"),
        ("lot:B", "B"),
        ("phase:02", "phase:2"),
        ("采购包1", "1"),
        ("采购包2", "2"),
        ("合同包3", "3"),
        ("品目包1", "1"),
        ("子包2", "2"),
        ("整包", "1"),
        ("默认", "1"),
        ("不分包", "1"),
        ("A-1标段", "A-1"),
    ]
    for raw, expected in cases:
        assert canonical_lot_key(raw) == expected
        assert canonical_lot_key(raw) == LotKeyCanonicalizer.canonical_lot_key(raw)

    assert stage_for_notice_type("contract") == ("contract", 3)
    assert stage_for_notice_type("award") == ("award", 2)
    assert stage_for_notice_type("candidate") == ("candidate", 1)
    assert stage_for_notice_type("tender") == ("tender", 0)
    assert stage_for_notice_type("framework") == ("tender", 0)
    assert stage_for_notice_type("amendment") == ("other", -1)
    assert stage_for_notice_type("failure") == ("other", -1)


def test_cluster_supersession_canonicalizes_purchase_pack_lots():
    ev_w = ids.new("ev")
    award_fact = _base_fact(
        notice_type="award",
        lots=[
            {
                "lot_key": "采购包1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "深圳市甲公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "5980000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                }],
            },
            {
                "lot_key": "采购包2",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "深圳市乙公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "3439600", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                }],
            },
        ],
    )
    contract_fact_1 = _base_fact(
        notice_type="contract",
        lots=[{"lot_key": "1"}],
        contract={
            "suppliers": [{"name_raw": "深圳市甲公司", "prov": {"evidence_ref": ev_w}}],
            "amount": {"value": "5980000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
        },
    )
    contract_fact_2 = _base_fact(
        notice_type="contract",
        lots=[{"lot_key": "2"}],
        contract={
            "suppliers": [{"name_raw": "深圳市乙公司", "prov": {"evidence_ref": ev_w}}],
            "amount": {"value": "3439600", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
        },
    )
    cid = "pcl_pack_supersede"
    rows = (
        extract_award_lines(award_fact, source_id="guangdong-ggzy", cluster_id=cid)
        + extract_award_lines(contract_fact_1, source_id="guangdong-ggzy", cluster_id=cid)
        + extract_award_lines(contract_fact_2, source_id="guangdong-ggzy", cluster_id=cid)
    )
    resolved = resolve_cluster_line_activity(rows)
    active = [r for r in resolved if r["is_project_active"]]
    assert len(active) == 2
    assert sorted(r["lot_key_norm"] for r in active) == ["1", "2"]
    assert all(r["stage"] == "contract" for r in active)
    assert sum(r["effective_amount_cny"] for r in active) == Decimal("9419600.00")


def test_extract_award_lines_solo_and_consortium_pro_rata():
    ev_w = ids.new("ev")
    fact_solo = _base_fact(
        notice_type="award",
        lots=[{
            "lot_key": "第1标段",
            "name": {"value": "核心交换机采购"},
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "新华三技术有限公司", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "1200000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    solo_rows = extract_award_lines(fact_solo, source_id="shenzhen-ggzy", cluster_id="pcl_solo")
    assert len(solo_rows) == 1
    assert solo_rows[0]["line_id"].startswith("awl_")
    assert solo_rows[0]["allocation_method"] == "lot_total"
    assert solo_rows[0]["lot_amount_cny"] == Decimal("1200000")
    assert solo_rows[0]["pro_rata_amount_cny"] == Decimal("1200000")
    assert solo_rows[0]["winner_org_id"] == sdk_public_org_id_for("name:新华三技术有限公司")


def test_extract_award_lines_same_lot_dedup_preserves_distinct_awarded_items():
    ev_w = ids.new("ev")
    fact_dup = _base_fact(
        notice_type="award",
        title="某医院医疗设备采购中标公告",
        lots=[{
            "lot_key": "第1标段",
            "name": {"value": "第1标段"},
            "bid_results": [
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "某医疗科技公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [{"name": {"value": "超声诊断仪"}, "brand": {"value": "迈瑞"}, "model": {"value": "M9"}}],
                },
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "某医疗科技公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [{"name": {"value": "监护仪"}, "brand": {"value": "飞利浦"}, "model": {"value": "MX500"}}],
                },
            ],
        }],
    )
    rows = extract_award_lines(fact_dup, source_id="shenzhen-ggzy", cluster_id="pcl_dup_items")
    assert len(rows) == 1
    assert rows[0]["effective_amount_cny"] == Decimal("1000000.00")
    assert set(rows[0]["brands"]) == {"迈瑞", "飞利浦"}

    # When both duplicate entries carry priced distinct items summing to the lot price,
    # both items are preserved and split accurately without double-counting the lot total.
    fact_priced = _base_fact(
        notice_type="award",
        title="某医院医疗设备采购中标公告",
        lots=[{
            "lot_key": "第1标段",
            "name": {"value": "第1标段"},
            "bid_results": [
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "某医疗科技公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [{"name": {"value": "超声诊断仪"}, "brand": {"value": "迈瑞"}, "total_price": {"value": "600000", "currency": "CNY", "prov": {"evidence_ref": ev_w}}}],
                },
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "某医疗科技公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [{"name": {"value": "监护仪"}, "brand": {"value": "飞利浦"}, "total_price": {"value": "400000", "currency": "CNY", "prov": {"evidence_ref": ev_w}}}],
                },
            ],
        }],
    )
    priced_rows = extract_award_lines(fact_priced, source_id="shenzhen-ggzy", cluster_id="pcl_dup_items_priced")
    assert len(priced_rows) == 1
    assert priced_rows[0]["allocation_method"] == "explicit_line_price"
    assert priced_rows[0]["effective_amount_cny"] == Decimal("1000000.00")
    assert set(priced_rows[0]["brands"]) == {"迈瑞", "飞利浦"}

    # 3-member consortium splitting 100000.00 -> 33333.34 (lead absorbing fen remainder) + 33333.33 + 33333.33
    fact_cons = _base_fact(
        notice_type="award",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "牵头联合体", "prov": {"evidence_ref": ev_w}},
                "consortium_members": [
                    {"name_raw": "中建三局集团有限公司", "prov": {"evidence_ref": ev_w}},
                    {"name_raw": "华东建筑设计研究院有限公司", "prov": {"evidence_ref": ev_w}},
                    {"name_raw": "上海勘察设计研究院股份有限公司", "prov": {"evidence_ref": ev_w}},
                ],
                "price": {"value": "100000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    cons_rows = extract_award_lines(fact_cons, source_id="shenzhen-ggzy", cluster_id="pcl_cons")
    assert len(cons_rows) == 3
    assert all(r["allocation_method"] == "consortium_pro_rata" for r in cons_rows)
    assert cons_rows[0]["is_lead"] is True
    assert cons_rows[0]["winner_role"] == "winner"
    assert cons_rows[1]["winner_role"] == "consortium_member"
    assert [r["pro_rata_amount_cny"] for r in cons_rows] == [Decimal("33333.34"), Decimal("33333.33"), Decimal("33333.33")]
    assert sum(r["pro_rata_amount_cny"] for r in cons_rows) == Decimal("100000.00")


def test_extract_award_lines_explicit_items_and_equal_split_and_legacy_winners():
    ev_w = ids.new("ev")
    fact_items = _base_fact(
        notice_type="award",
        title="某医院医疗设备采购中标公告",
        lots=[{
            "lot_key": "1",
            "items": [{"categories": [{"category": {"code": "medical_equipment"}}]}],
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "国药控股医疗器械有限公司", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "3000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                "awarded_items": [
                    {
                        "name": {"value": "CT机", "prov": {"evidence_ref": ev_w}},
                        "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev_w}},
                        "unit_price": {"value": "2000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                        "quantity": 1,
                        "total_price": {"value": "2000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    },
                    {
                        "name": {"value": "彩超", "prov": {"evidence_ref": ev_w}},
                        "brand": {"value": "飞利浦", "prov": {"evidence_ref": ev_w}},
                        "unit_price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                        "quantity": 1,
                        "total_price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    },
                ],
            }],
        }],
    )
    item_rows = extract_award_lines(fact_items, source_id="zhejiang-ggzy", cluster_id="pcl_items")
    # Zero K x I Cartesian fan-out: 1 outcome row in dom_award_lines + 2 decoupled brand rows in dom_award_brand_lines
    assert len(item_rows) == 1
    assert item_rows[0]["allocation_method"] == "explicit_line_price"
    assert item_rows[0]["full_lot_award_cny"] == Decimal("3000000")
    assert item_rows[0]["pro_rata_amount_cny"] == Decimal("3000000")
    brand_rows = extract_award_brand_lines(fact_items, source_id="zhejiang-ggzy", cluster_id="pcl_items", outcome_rows=item_rows)
    assert len(brand_rows) == 2
    assert {r["brand"]: r["award_amount_cny"] for r in brand_rows} == {
        "迈瑞": Decimal("2000000.00"),
        "飞利浦": Decimal("1000000.00"),
    }

    # Equal split between 1 solo entry + 1 2-member consortium entry against 1000000 notice award
    fact_eq = _base_fact(
        notice_type="award",
        award_amount="1000000",
        lots=[{
            "lot_key": "1",
            "bid_results": [
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲科技有限公司", "prov": {"evidence_ref": ev_w}}},
                {
                    "stage": "award",
                    "is_winner": True,
                    "consortium_members": [
                        {"name_raw": "乙科技有限公司", "prov": {"evidence_ref": ev_w}},
                        {"name_raw": "丙科技有限公司", "prov": {"evidence_ref": ev_w}},
                    ],
                },
            ],
        }],
    )
    eq_rows = extract_award_lines(fact_eq, source_id="zhejiang-ggzy", cluster_id="pcl_eq")
    assert [r["winner_name"] for r in eq_rows] == ["甲科技有限公司", "乙科技有限公司", "丙科技有限公司"]
    assert all(r["allocation_method"] == "equal_split" for r in eq_rows)
    assert [r["pro_rata_amount_cny"] for r in eq_rows] == [Decimal("500000.00"), Decimal("250000.00"), Decimal("250000.00")]

    # Legacy lot.winners + lot.award_amount fallback and bid_results coexistence with unique line_ids
    fact_leg = _base_fact(
        notice_type="award",
        lots=[
            {
                "lot_key": "1",
                "award_amount": {"value": "800000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                "winners": [{"bidder": {"name_raw": "丁建工集团有限公司", "prov": {"evidence_ref": ev_w}}}],
            },
            {
                "lot_key": "2",
                "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "戊建工集团有限公司", "prov": {"evidence_ref": ev_w}}}],
                "winners": [{"bidder": {"name_raw": "己建工集团有限公司", "prov": {"evidence_ref": ev_w}}}],
            },
        ],
    )
    leg_rows = extract_award_lines(fact_leg, source_id="zhejiang-ggzy", cluster_id="pcl_leg")
    assert len(leg_rows) == 3
    assert len({r["line_id"] for r in leg_rows}) == 3
    assert leg_rows[0]["lot_amount_cny"] == Decimal("800000")
    assert leg_rows[0]["allocation_method"] == "lot_total"


def test_extract_candidate_tender_contract_other_and_hygiene_and_ev():
    ev_w = ids.new("ev")
    # Candidate: Rank-1 gets amount, Rank-2/3 stay unallocated; expert noise is filtered out
    fact_cand = _base_fact(
        notice_type="candidate",
        lots=[{
            "lot_key": "1",
            "bid_results": [
                {"stage": "candidate", "rank": 1, "price_kind": "total", "bidder": {"name_raw": "中移建设有限公司", "prov": {"evidence_ref": ev_w}}, "price": {"value": "5000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}}},
                {"stage": "candidate", "rank": 2, "price_kind": "total", "bidder": {"name_raw": "中通服建设有限公司", "prov": {"evidence_ref": ev_w}}, "price": {"value": "5100000", "currency": "CNY", "prov": {"evidence_ref": ev_w}}},
                {"stage": "candidate", "rank": 3, "bidder": {"name_raw": "评审专家1", "prov": {"evidence_ref": ev_w}}},
            ],
        }],
    )
    cand_rows = extract_award_lines(fact_cand, source_id="fujian-ggzy", cluster_id="pcl_c")
    assert [r["winner_name"] for r in cand_rows] == ["中移建设有限公司", "中通服建设有限公司"]
    assert cand_rows[0]["candidate_rank"] == 1 and cand_rows[0]["effective_amount_cny"] == Decimal("5000000")
    assert cand_rows[0]["candidate_rank1_amount_cny"] == Decimal("5000000")
    assert cand_rows[0]["budget_cny"] is None
    assert cand_rows[1]["candidate_rank"] == 2 and cand_rows[1]["pro_rata_amount_cny"] is None
    assert cand_rows[1]["lot_amount_cny"] is None and cand_rows[1]["candidate_rank1_amount_cny"] is None
    assert cand_rows[1]["effective_amount_cny"] is None and cand_rows[1]["allocation_method"] == "unallocated"

    # Tender multi-lot budget
    fact_tender = _base_fact(
        notice_type="tender",
        budget="3000000",
        lots=[
            {"lot_key": "01", "name": {"value": "一标段"}, "budget": {"value": "2000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}}},
            {"lot_key": "02", "name": {"value": "二标段"}, "budget": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}}},
        ],
    )
    t_rows = extract_award_lines(fact_tender, source_id="shandong-ggzy", cluster_id="pcl_t")
    assert [(r["lot_key_norm"], r["effective_amount_cny"], r["allocation_method"]) for r in t_rows] == [
        ("1", Decimal("2000000"), "budget_estimate"),
        ("2", Decimal("1000000"), "budget_estimate"),
    ]

    # Contract & empty contract stub & non-ev_ rejection
    fact_contract = _base_fact(
        notice_type="contract",
        contract={
            "id": ids.new("ctr"),
            "supplier": {"name_raw": "华为技术有限公司", "prov": {"evidence_ref": "bad-ref"}},
            "amount": {"value": "900000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
        },
    )
    c_rows = extract_award_lines(fact_contract, source_id="shandong-ggzy", cluster_id="pcl_k")
    assert len(c_rows) == 1
    assert c_rows[0]["winner_role"] == "supplier"
    assert c_rows[0]["winner_evidence_ref"] is None
    assert c_rows[0]["amount_evidence_ref"] == ev_w

    empty_contract = _base_fact(notice_type="contract", contract={"id": ids.new("ctr")})
    ec_rows = extract_award_lines(empty_contract, source_id="shandong-ggzy", cluster_id="pcl_ek")
    assert len(ec_rows) == 1 and ec_rows[0]["allocation_method"] == "unallocated" and ec_rows[0]["winner_name"] is None

    other_fact = _base_fact(notice_type="failure", budget="200000")
    o_rows = extract_award_lines(other_fact, source_id="shandong-ggzy", cluster_id="pcl_o")
    assert o_rows[0]["stage"] == "other" and o_rows[0]["stage_rank"] == -1


def test_resolve_cluster_line_activity_supersession_and_mega_project():
    # 5 distinct EPC sections all having lot_key_norm='1' + 1 mirror duplicate of 南侧厂区EPC
    sections = [
        ("ntc_a1", "南侧厂区EPC", "中铁四局集团有限公司", "2372000000", "2026-12-01T01:00:00Z"),
        ("ntc_a1_dup", "广州市某工程（南侧厂区EPC）", "中铁四局集团有限公司", "2372000000", "2026-12-01T00:00:00Z"),
        ("ntc_a2", "北侧厂区EPC", "中建八局有限公司", "1800000000", "2026-12-01T00:00:00Z"),
        ("ntc_a3", "东侧厂区EPC", "中国建筑第五工程局有限公司", "1600000000", "2026-12-01T00:00:00Z"),
        ("ntc_a4", "西侧厂区EPC", "中国葛洲坝集团股份有限公司", "1700000000", "2026-12-01T00:00:00Z"),
        ("ntc_a5", "配套管网EPC", "广州市政集团有限公司", "1448000000", "2026-12-01T00:00:00Z"),
    ]
    lines: list[dict] = []
    for idx, (fid, lname, wname, amt, pub) in enumerate(sections):
        lines.append({
            "line_id": award_line_id_for(fid, "1", 0, 0, idx),
            "fact_id": fid,
            "source_id": "guangdong-ggzy",
            "notice_type": "award",
            "cluster_id": "pcl_mega",
            "is_content_dup": False,
            "lot_key_norm": "1",
            "lot_name": lname,
            "stage": "award",
            "stage_rank": 2,
            "winner_name": wname,
            "lot_amount_cny": Decimal(amt),
            "pro_rata_amount_cny": Decimal(amt),
            "effective_amount_cny": Decimal(amt),
            "published_at": pub,
        })
    # Add contract specifically for 北侧厂区EPC -> supersedes only 北侧 award, leaves the other 4 active!
    lines.append({
        "line_id": award_line_id_for("ntc_k2", "1", 0, 0, 0),
        "fact_id": "ntc_k2",
        "source_id": "guangdong-ggzy",
        "notice_type": "contract",
        "cluster_id": "pcl_mega",
        "is_content_dup": False,
        "lot_key_norm": "1",
        "lot_name": "北侧厂区EPC",
        "stage": "contract",
        "stage_rank": 3,
        "winner_name": "中建八局有限公司",
        "lot_amount_cny": Decimal("1800000000"),
        "pro_rata_amount_cny": Decimal("1800000000"),
        "effective_amount_cny": Decimal("1800000000"),
        "published_at": "2026-12-05T00:00:00Z",
    })
    # Empty contract stub for 西侧厂区EPC -> must NOT supersede substantive award!
    lines.append({
        "line_id": award_line_id_for("ntc_k4_empty", "1", 0, 0, 0),
        "fact_id": "ntc_k4_empty",
        "source_id": "guangdong-ggzy",
        "notice_type": "contract",
        "cluster_id": "pcl_mega",
        "is_content_dup": False,
        "lot_key_norm": "1",
        "lot_name": "西侧厂区EPC",
        "stage": "contract",
        "stage_rank": 3,
        "winner_name": None,
        "lot_amount_cny": None,
        "pro_rata_amount_cny": None,
        "effective_amount_cny": None,
        "published_at": "2026-12-05T00:00:00Z",
    })
    # Tender whole-project & content_dup
    lines.append({
        "line_id": award_line_id_for("ntc_dup", "1", 0, 0, 0),
        "fact_id": "ntc_dup",
        "source_id": "national-public-resources",
        "notice_type": "award",
        "cluster_id": "pcl_mega",
        "is_content_dup": True,
        "lot_key_norm": "1",
        "lot_name": "东侧厂区EPC",
        "stage": "award",
        "stage_rank": 2,
        "winner_name": "中国建筑第五工程局有限公司",
        "lot_amount_cny": Decimal("1600000000"),
        "pro_rata_amount_cny": Decimal("1600000000"),
        "effective_amount_cny": Decimal("1600000000"),
        "published_at": "2026-12-02T00:00:00Z",
    })

    resolved = {r["fact_id"]: r for r in resolve_cluster_line_activity(lines)}
    assert resolved["ntc_dup"]["superseded_reason"] == "content_dup"
    assert resolved["ntc_dup"]["is_stage_active"] is False and resolved["ntc_dup"]["is_project_active"] is False
    assert resolved["ntc_a1_dup"]["is_stage_active"] is False
    assert resolved["ntc_a1_dup"]["superseded_reason"] == "same_stage_duplicate"
    assert resolved["ntc_a2"]["is_stage_active"] is True and resolved["ntc_a2"]["is_project_active"] is False
    assert resolved["ntc_a2"]["superseded_reason"] == "higher_stage"
    assert resolved["ntc_k2"]["is_project_active"] is True
    assert resolved["ntc_a4"]["is_project_active"] is True
    assert resolved["ntc_k4_empty"]["is_project_active"] is False
    assert sum(int(r["is_project_active"]) for r in resolved.values()) == 5
    active_sum = sum(r["effective_amount_cny"] for r in resolved.values() if r["is_project_active"])
    assert active_sum == Decimal("8920000000")

    # Multi-lot guard: whole-project '1' tender & award suppressed by explicit lots '1'..'3' or '2'..'3'
    multi_lines = [
        {
            "line_id": award_line_id_for("ntc_all", "1", 0, 0, 0),
            "fact_id": "ntc_all", "source_id": "s", "notice_type": "tender", "cluster_id": "pcl_m",
            "is_content_dup": False, "lot_key_norm": "1", "lot_name": None, "stage": "tender", "stage_rank": 0,
            "winner_name": None, "lot_amount_cny": None, "pro_rata_amount_cny": Decimal("300"),
            "effective_amount_cny": Decimal("300"), "published_at": "2026-12-01T00:00:00Z",
        },
        {
            "line_id": award_line_id_for("ntc_l2", "2", 0, 0, 0),
            "fact_id": "ntc_l2", "source_id": "s", "notice_type": "award", "cluster_id": "pcl_m",
            "is_content_dup": False, "lot_key_norm": "2", "lot_name": "二标段", "stage": "award", "stage_rank": 2,
            "winner_name": "乙公司", "lot_amount_cny": Decimal("150"), "pro_rata_amount_cny": Decimal("150"),
            "effective_amount_cny": Decimal("150"), "published_at": "2026-12-02T00:00:00Z",
        },
        {
            "line_id": award_line_id_for("ntc_l3", "3", 0, 0, 0),
            "fact_id": "ntc_l3", "source_id": "s", "notice_type": "award", "cluster_id": "pcl_m",
            "is_content_dup": False, "lot_key_norm": "3", "lot_name": "三标段", "stage": "award", "stage_rank": 2,
            "winner_name": "丙公司", "lot_amount_cny": Decimal("150"), "pro_rata_amount_cny": Decimal("150"),
            "effective_amount_cny": Decimal("150"), "published_at": "2026-12-02T00:00:00Z",
        },
    ]
    res_m = {r["fact_id"]: r for r in resolve_cluster_line_activity(multi_lines)}
    assert res_m["ntc_all"]["is_project_active"] is False and res_m["ntc_all"]["superseded_reason"] == "higher_stage"
    assert res_m["ntc_l2"]["is_project_active"] is True and res_m["ntc_l3"]["is_project_active"] is True


def test_split_3plus_lots_preserve_lot1_and_budget_and_brand_decoupling():
    # Evaluator [P1] regression A: 3 separate single-lot awards with explicit 第1标段..第3标段 MUST all stay active
    split_explicit = [
        {
            "line_id": award_line_id_for("ntc_1", "1", 0, 0, 0), "fact_id": "ntc_1", "source_id": "s",
            "notice_type": "award", "cluster_id": "pcl_s1", "is_content_dup": False, "lot_key_norm": "1",
            "lot_name": "第1标段", "stage": "award", "stage_rank": 2, "winner_name": "甲公司",
            "lot_amount_cny": Decimal("1000000"), "pro_rata_amount_cny": Decimal("1000000"),
            "effective_amount_cny": Decimal("1000000"), "published_at": "2026-12-01T00:00:00Z",
        },
        {
            "line_id": award_line_id_for("ntc_2", "2", 0, 0, 0), "fact_id": "ntc_2", "source_id": "s",
            "notice_type": "award", "cluster_id": "pcl_s1", "is_content_dup": False, "lot_key_norm": "2",
            "lot_name": "第2标段", "stage": "award", "stage_rank": 2, "winner_name": "乙公司",
            "lot_amount_cny": Decimal("1000000"), "pro_rata_amount_cny": Decimal("1000000"),
            "effective_amount_cny": Decimal("1000000"), "published_at": "2026-12-01T00:00:00Z",
        },
        {
            "line_id": award_line_id_for("ntc_3", "3", 0, 0, 0), "fact_id": "ntc_3", "source_id": "s",
            "notice_type": "award", "cluster_id": "pcl_s1", "is_content_dup": False, "lot_key_norm": "3",
            "lot_name": "第3标段", "stage": "award", "stage_rank": 2, "winner_name": "丙公司",
            "lot_amount_cny": Decimal("1000000"), "pro_rata_amount_cny": Decimal("1000000"),
            "effective_amount_cny": Decimal("1000000"), "published_at": "2026-12-01T00:00:00Z",
        },
    ]
    res_s1 = {r["fact_id"]: r for r in resolve_cluster_line_activity(split_explicit)}
    assert all(res_s1[k]["is_stage_active"] and res_s1[k]["is_project_active"] for k in ("ntc_1", "ntc_2", "ntc_3"))

    # Evaluator [P1] regression B: 3 separate awards even with lot_name=None & distinct winners MUST all stay active
    split_unnamed = [{**r, "lot_name": None} for r in split_explicit]
    res_s2 = {r["fact_id"]: r for r in resolve_cluster_line_activity(split_unnamed)}
    assert all(res_s2[k]["is_stage_active"] and res_s2[k]["is_project_active"] for k in ("ntc_1", "ntc_2", "ntc_3"))

    # Evaluator [P1] regression C: Staggered award — Lot 1 tender with 第1标段 stays active alongside Lots 2 & 3 awards
    staggered = [
        {
            "line_id": award_line_id_for("ntc_t1", "1", 0, 0, 0), "fact_id": "ntc_t1", "source_id": "s",
            "notice_type": "tender", "cluster_id": "pcl_st", "is_content_dup": False, "lot_key_norm": "1",
            "lot_name": "第1标段", "stage": "tender", "stage_rank": 0, "winner_name": None, "is_lead": True,
            "budget_cny": Decimal("1000000"), "lot_amount_cny": Decimal("1000000"),
            "pro_rata_amount_cny": Decimal("1000000"), "effective_amount_cny": Decimal("1000000"),
            "published_at": "2026-12-01T00:00:00Z",
        },
        *split_explicit[1:],
    ]
    res_st = {r["fact_id"]: r for r in resolve_cluster_line_activity(staggered)}
    assert res_st["ntc_t1"]["is_project_active"] is True
    assert res_st["ntc_t1"]["is_budget_active"] is True

    # Two-grain anti-multiplication + is_budget_active preservation:
    # 10M tender + 8M award by 2-member consortium & 2 brands
    ev_w = ids.new("ev")
    f_tend = _base_fact(notice_type="tender", title="某医院影像系统招标", budget="10000000")
    f_aw = _base_fact(
        notice_type="award",
        title="某医院影像系统中标公告",
        budget="10000000",
        lots=[{
            "lot_key": "1",
            "items": [{"categories": [{"category": {"code": "medical_equipment"}}]}],
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "牵头公司A联合体", "prov": {"evidence_ref": ev_w}},
                "consortium_members": [
                    {"name_raw": "东软医疗系统股份有限公司", "prov": {"evidence_ref": ev_w}},
                    {"name_raw": "神州数码系统集成服务有限公司", "prov": {"evidence_ref": ev_w}},
                ],
                "price": {"value": "8000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                "awarded_items": [
                    {"name": {"value": "DR", "prov": {"evidence_ref": ev_w}}, "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev_w}}, "unit_price": {"value": "4000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}}, "quantity": 1},
                    {"name": {"value": "CT", "prov": {"evidence_ref": ev_w}}, "brand": {"value": "联影", "prov": {"evidence_ref": ev_w}}, "unit_price": {"value": "4000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}}, "quantity": 1},
                ],
            }],
        }],
    )
    t_out = extract_award_lines(f_tend, source_id="zhejiang-ggzy", cluster_id="pcl_bg")
    a_out = extract_award_lines(f_aw, source_id="zhejiang-ggzy", cluster_id="pcl_bg")
    assert len(a_out) == 2
    assert a_out[0]["budget_cny"] == Decimal("10000000") and a_out[1]["budget_cny"] is None
    assert a_out[0]["full_lot_award_cny"] == Decimal("8000000") and a_out[1]["full_lot_award_cny"] == Decimal("8000000")
    assert [r["pro_rata_amount_cny"] for r in a_out] == [Decimal("4000000.00"), Decimal("4000000.00")]

    b_out = extract_award_brand_lines(f_aw, source_id="zhejiang-ggzy", cluster_id="pcl_bg", outcome_rows=a_out)
    assert len(b_out) == 2  # Decoupled M + B rows (2 + 2), NOT K * B
    assert {r["brand"]: r["award_amount_cny"] for r in b_out} == {"迈瑞": Decimal("4000000.00"), "联影": Decimal("4000000.00")}

    resolved_bg = resolve_cluster_line_activity([*t_out, *a_out])
    assert sum((r["budget_cny"] or Decimal(0)) for r in resolved_bg if r["is_budget_active"]) == Decimal("10000000")
    t_res = [r for r in resolved_bg if r["stage"] == "tender"][0]
    assert t_res["is_project_active"] is False and t_res["is_budget_active"] is True


def test_cross_package_org_profile_id_parity():
    samples = [
        ("华为技术有限公司", None),
        ("四川公路桥梁建设集团有限公司", None),
        ("深圳迈瑞生物医疗电子股份有限公司", "914403007084678371"),
        ("新华三技术有限公司", "91330108MA27Y5M51P"),
    ]
    for name, uscc in samples:
        eg_key, _ = profile_key_for(name, uscc)
        sdk_key = org_profile_key(name, uscc)
        assert sdk_key == eg_key
        assert sdk_public_org_id_for(sdk_key) == ent_public_org_id_for(eg_key)


def test_real_pg_sync_cluster_merge_and_backfill(pg_factory):
    pg = pg_factory()
    db.migrate(pg["owner"], domain_intelligence.MIGRATIONS)
    app_db = db.Database(pg["app"], pool_timeout=2)
    now = datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc)

    f_t = _base_fact(notice_type="tender", title="某校网络改造招标公告", budget="1000000")
    ev_w = ids.new("ev")
    f_a = _base_fact(
        notice_type="award",
        title="某校网络改造中标公告",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "新华三技术有限公司", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "950000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    pp1, pp2 = ids.new("pp"), ids.new("pp")
    pcl1, pcl2 = ids.new("pcl"), ids.new("pcl")

    with psycopg.connect(pg["owner"]) as c:
        for fid, skey, fobj, pp, pcl, b_amt, a_amt in (
            (f_t["id"], "kt", f_t, pp1, pcl1, 1000000, None),
            (f_a["id"], "ka", f_a, pp2, pcl2, None, 950000),
        ):
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', 'zhejiang-ggzy', %s, 0, 1)",
                (fid, skey),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:zhejiang-ggzy\"]'::jsonb, %s, %s)",
                (fid, json.dumps(fobj), f"sha256:{hashlib.sha256(skey.encode()).hexdigest()}", ids.new("snp"), ids.new("exr"), now, now),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, region_code, budget_cny, award_amount_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, 'zhejiang-ggzy', %s, 'goods', %s, %s, '某大学', '330100', %s, %s, %s, %s, %s, %s, 'notice_body', false)",
                (fid, fobj["notice_type"], fobj["title"]["value"], pp, b_amt, a_amt, now, now, now, now),
            )
            c.execute(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                "VALUES (%s, %s, 'goods', '33', false, 1, %s)",
                (pcl, f"k-{skey}", fid),
            )
            c.execute(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                "VALUES (%s, %s, 'zhejiang-ggzy', 2, 'title', 0.9)",
                (pcl, fid),
            )
        c.commit()

    try:
        with reqctx.use(reqctx.service("test")):
            # Dry run leaves 0 rows
            dry = backfill_award_lines(app_db, dry_run=True)
            assert dry["notices_scanned"] == 2 and dry["stage_active_lines"] == 0

            # Sync just tender first, then backfill --only-missing for award
            with app_db.tx() as conn:
                sync_award_lines_for_notice(conn, f_t, source_id="zhejiang-ggzy")
            miss = backfill_award_lines(app_db, only_missing=True)
            assert miss["notices_scanned"] == 1 and miss["error_count"] == 0

            # Merge f_a into pcl1 -> recompute_cluster_award_lines marks f_t is_project_active=False
            # while keeping f_t.is_budget_active=True and syncing dom_award_brand_lines cleanly
            with app_db.tx() as conn:
                conn.execute(text("UPDATE dom_award_lines SET cluster_id = :c WHERE fact_id = :f"), {"c": pcl1, "f": f_a["id"]})
                recomputed = recompute_cluster_award_lines(conn, pcl1)
                assert recomputed >= 1
                rows = conn.execute(
                    text("SELECT fact_id, is_stage_active, is_project_active, is_budget_active, superseded_reason, full_lot_award_cny FROM dom_award_lines ORDER BY stage_rank")
                ).mappings().all()
            by_f = {r["fact_id"]: dict(r) for r in rows}
            assert by_f[f_t["id"]]["is_stage_active"] is True
            assert by_f[f_t["id"]]["is_project_active"] is False
            assert by_f[f_t["id"]]["is_budget_active"] is True
            assert by_f[f_t["id"]]["superseded_reason"] == "higher_stage"
            assert by_f[f_a["id"]]["is_project_active"] is True
            assert by_f[f_a["id"]]["is_budget_active"] is False
            assert by_f[f_a["id"]]["full_lot_award_cny"] == Decimal("950000.00")
    finally:
        app_db.close()


def test_backfill_award_lines_savepoint_resilience(pg_factory, monkeypatch):
    """Evaluator [P2] regression: one SQL error in a batch rolls back its savepoint only, not later notices."""
    import miaoqia.domain_intelligence.application.award_lines as al_app

    pg = pg_factory()
    db.migrate(pg["owner"], domain_intelligence.MIGRATIONS)
    app_db = db.Database(pg["app"], pool_timeout=2)
    now = datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc)

    fid1, fid2 = sorted([ids.new("ntc"), ids.new("ntc")])
    f1 = _base_fact(notice_type="tender", title="批内异常公告", budget="500000", fact_id=fid1)
    f2 = _base_fact(notice_type="tender", title="批内正常公告", budget="600000", fact_id=fid2)
    with psycopg.connect(pg["owner"]) as c:
        for fid, skey, fobj in ((f1["id"], "bad1", f1), (f2["id"], "ok2", f2)):
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', 'zhejiang-ggzy', %s, 0, 1)",
                (fid, skey),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:zhejiang-ggzy\"]'::jsonb, %s, %s)",
                (fid, json.dumps(fobj), f"sha256:{hashlib.sha256(skey.encode()).hexdigest()}", ids.new("snp"), ids.new("exr"), now, now),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, buyer_name, region_code, budget_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, 'zhejiang-ggzy', 'tender', 'goods', %s, '某大学', '330100', 500000, %s, %s, %s, %s, 'notice_body', false)",
                (fid, fobj["title"]["value"], now, now, now, now),
            )
        c.commit()

    real_extract = al_app.extract_award_lines

    def _sabotaged_extract(fact, **kwargs):
        rows = real_extract(fact, **kwargs)
        if fact["id"] == f1["id"]:
            rows[0]["allocation_method"] = "bad_method_violates_check"
        return rows

    monkeypatch.setattr(al_app, "extract_award_lines", _sabotaged_extract)
    try:
        with reqctx.use(reqctx.service("test")):
            res = backfill_award_lines(app_db, batch_size=500)
            assert res["notices_scanned"] == 2
            assert res["error_count"] == 1
            assert res["errors"][0]["fact_id"] == f1["id"]
            assert res["stage_active_lines"] == 1
            with app_db.tx() as conn:
                saved_fids = conn.execute(text("SELECT fact_id FROM dom_award_lines")).scalars().all()
            assert saved_fids == [f2["id"]]
    finally:
        app_db.close()


def test_resolve_cluster_line_activity_source_exclusion():
    # 1) Mixed excluded award + public tender -> public tender remains active in stage, project, and budget.
    f_t = _base_fact(notice_type="tender", title="某医院设备采购招标公告", budget="2000000")
    f_excl_aw = _base_fact(
        notice_type="award",
        title="某医院设备采购中标公告",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "排除源供应商有限公司"},
                "price": {"value": "1950000", "currency": "CNY"},
            }],
        }],
    )
    t_rows = extract_award_lines(f_t, source_id="zhejiang-ggzy", cluster_id="pcl_mix1")
    excl_rows = extract_award_lines(f_excl_aw, source_id="china-post-cg", cluster_id="pcl_mix1")
    res1 = resolve_cluster_line_activity([*t_rows, *excl_rows], excluded_sources={"china-post-cg", "scbid-zbxx"})
    by_src1 = {r["source_id"]: r for r in res1}
    assert by_src1["china-post-cg"]["is_stage_active"] is False
    assert by_src1["china-post-cg"]["is_project_active"] is False
    assert by_src1["china-post-cg"]["is_budget_active"] is False
    assert by_src1["china-post-cg"]["superseded_reason"] == "source_excluded"
    assert by_src1["zhejiang-ggzy"]["is_stage_active"] is True
    assert by_src1["zhejiang-ggzy"]["is_project_active"] is True
    assert by_src1["zhejiang-ggzy"]["is_budget_active"] is True

    # 2) Mixed excluded contract + public award -> public award keeps is_project_active=True.
    f_pub_aw = _base_fact(
        notice_type="award",
        title="某工程中标公告",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "四川公路桥梁建设集团有限公司"},
                "price": {"value": "5000000", "currency": "CNY"},
            }],
        }],
    )
    f_excl_ct = _base_fact(
        notice_type="contract",
        title="某工程合同公告",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "contract",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "四川公路桥梁建设集团有限公司"},
                "price": {"value": "5000000", "currency": "CNY"},
            }],
        }],
    )
    res2 = resolve_cluster_line_activity(
        [
            *extract_award_lines(f_pub_aw, source_id="sichuan-ggzy-construction", cluster_id="pcl_mix2"),
            *extract_award_lines(f_excl_ct, source_id="scbid-zbxx", cluster_id="pcl_mix2"),
        ],
        excluded_sources={"scbid-zbxx"},
    )
    by_src2 = {r["source_id"]: r for r in res2}
    assert by_src2["sichuan-ggzy-construction"]["is_project_active"] is True
    assert by_src2["scbid-zbxx"]["is_project_active"] is False
    assert by_src2["scbid-zbxx"]["superseded_reason"] == "source_excluded"

    # 3) Pure excluded cluster -> all flags False with source_excluded.
    res3 = resolve_cluster_line_activity(
        extract_award_lines(f_excl_aw, source_id="china-post-cg", cluster_id="pcl_only_excl"),
        excluded_sources={"china-post-cg"},
    )
    assert all(
        not r["is_stage_active"]
        and not r["is_project_active"]
        and not r["is_budget_active"]
        and r["superseded_reason"] == "source_excluded"
        for r in res3
    )


def test_default_excluded_sources_and_recompute_excluded_clusters(pg_factory):
    defaults = _load_default_excluded_sources()
    assert {"luzhou-ggzy-tzgg", "scbid-zbxx", "ccgp-sichuan-ggxx"} <= defaults
    assert "zhejiang-ggzy" not in defaults
    assert "sichuan-ggzy-construction" not in defaults

    pg = pg_factory()
    db.migrate(pg["owner"], domain_intelligence.MIGRATIONS)
    app_db = db.Database(pg["app"], pool_timeout=2)
    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)

    f_pub = _base_fact(notice_type="tender", title="某医院采购迈瑞彩超招标公告", budget="1500000")
    ev_w = ids.new("ev")
    f_stg = _base_fact(
        notice_type="award",
        title="某医院采购联影设备中标公告",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "联影合作经销商有限公司", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "1400000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    pcl = ids.new("pcl")
    pp = ids.new("pp")

    with psycopg.connect(pg["owner"]) as c:
        for idx, (fid, sid, fobj, b_amt, a_amt) in enumerate((
            (f_pub["id"], "zhejiang-ggzy", f_pub, 1500000, None),
            (f_stg["id"], "luzhou-ggzy-tzgg", f_stg, None, 1400000),
        )):
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                (fid, sid, f"mix-{idx}"),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                (fid, json.dumps(fobj), f"sha256:{hashlib.sha256(f'mix-{idx}'.encode()).hexdigest()}", ids.new("snp"), ids.new("exr"), json.dumps([f"public:{sid}"]), now, now),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, region_code, budget_cny, award_amount_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, %s, %s, 'goods', %s, %s, '某市人民医院', '330100', %s, %s, %s, %s, %s, %s, 'notice_body', false)",
                (fid, sid, fobj["notice_type"], fobj["title"]["value"], pp, b_amt, a_amt, now, now, now, now),
            )
            if idx == 0:
                c.execute(
                    "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                    "VALUES (%s, 'mix-cluster', 'goods', '33', false, 2, %s)",
                    (pcl, fid),
                )
            c.execute(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                "VALUES (%s, %s, %s, 2, 'title', 0.9)",
                (pcl, fid, sid),
            )
        c.commit()

    try:
        with reqctx.use(reqctx.service("test")):
            # Simulate pre-fix materialized state with no excluded_sources
            with app_db.tx() as conn:
                sync_award_lines_for_notice(conn, f_pub, source_id="zhejiang-ggzy", cluster_id=pcl, project_id=pp, excluded_sources=frozenset())
                sync_award_lines_for_notice(conn, f_stg, source_id="luzhou-ggzy-tzgg", cluster_id=pcl, project_id=pp, excluded_sources=frozenset())
                before = {
                    r["source_id"]: r["is_project_active"]
                    for r in conn.execute(text("SELECT source_id, is_project_active FROM dom_award_lines")).mappings().all()
                }
            assert before == {"zhejiang-ggzy": False, "luzhou-ggzy-tzgg": True}

            dry = recompute_excluded_clusters(app_db, dry_run=True)
            assert dry["clusters_found"] == 1 and dry["error_count"] == 0 and dry["rows_changed"] == 2
            with app_db.tx() as conn:
                after_dry = {
                    r["source_id"]: r["is_project_active"]
                    for r in conn.execute(text("SELECT source_id, is_project_active FROM dom_award_lines")).mappings().all()
                }
            assert after_dry == before

            res = recompute_excluded_clusters(app_db)
            assert res["clusters_found"] == 1 and res["clusters_recomputed"] == 1 and res["error_count"] == 0
            with app_db.tx() as conn:
                al_rows = {
                    r["source_id"]: dict(r)
                    for r in conn.execute(
                        text("SELECT source_id, is_stage_active, is_project_active, is_budget_active, superseded_reason FROM dom_award_lines")
                    ).mappings().all()
                }
                abl_rows = {
                    r["source_id"]: dict(r)
                    for r in conn.execute(
                        text("SELECT source_id, is_stage_active, is_project_active, is_budget_active FROM dom_award_brand_lines")
                    ).mappings().all()
                }
            assert al_rows["zhejiang-ggzy"]["is_project_active"] is True
            assert al_rows["zhejiang-ggzy"]["is_budget_active"] is True
            assert al_rows["luzhou-ggzy-tzgg"]["is_stage_active"] is False
            assert al_rows["luzhou-ggzy-tzgg"]["is_project_active"] is False
            assert al_rows["luzhou-ggzy-tzgg"]["superseded_reason"] == "source_excluded"
            assert abl_rows["zhejiang-ggzy"]["is_project_active"] is True
            assert abl_rows["luzhou-ggzy-tzgg"]["is_project_active"] is False
    finally:
        app_db.close()


def test_b2_multi_winner_brand_isolation_joint_buyers_and_hyphenated_lot_keys():
    ev_w = ids.new("ev")
    f_multi_br = _base_fact(
        notice_type="award",
        title="某医院影像设备分包中标公告",
        buyer_name="杭州市第一人民医院、浙江大学医学院附属医院",
        lots=[{
            "lot_key": "1",
            "bid_results": [
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "杭州甲医疗科技有限公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [
                        {"name": {"value": "CT", "prov": {"evidence_ref": ev_w}}, "brand": {"value": "GE", "prov": {"evidence_ref": ev_w}}},
                    ],
                },
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "上海乙医疗器械有限公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "900000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [
                        {"name": {"value": "DR", "prov": {"evidence_ref": ev_w}}, "brand": {"value": "联影", "prov": {"evidence_ref": ev_w}}},
                    ],
                },
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "浙江丙系统集成有限公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "500000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [
                        {"name": {"value": "配套机房改造", "prov": {"evidence_ref": ev_w}}},
                    ],
                },
            ],
        }],
    )
    f_multi_br["project_owner"] = {"name_raw": "杭州市卫健委", "prov": {"evidence_ref": ev_w}}

    lines = extract_award_lines(f_multi_br, source_id="zhejiang-ggzy", cluster_id="pcl_b2u")
    assert len(lines) == 3
    by_winner = {r["winner_name"]: r for r in lines}
    assert by_winner["杭州甲医疗科技有限公司"]["brands"] == ["GE"]
    assert by_winner["上海乙医疗器械有限公司"]["brands"] == ["联影"]
    assert by_winner["浙江丙系统集成有限公司"]["brands"] == []

    expected_buyers = ["杭州市第一人民医院", "浙江大学医学院附属医院", "杭州市卫健委"]
    expected_buyer_ids = [sdk_public_org_id_for(org_profile_key(n, None)) for n in expected_buyers]
    for r in lines:
        assert r["buyer_names"] == expected_buyers
        assert r["buyer_org_ids"] == expected_buyer_ids

    blines = extract_award_brand_lines(
        f_multi_br,
        source_id="zhejiang-ggzy",
        cluster_id="pcl_b2u",
        outcome_rows=lines,
    )
    by_brand = {r["brand"]: r for r in blines}
    assert by_brand["GE"]["winner_org_ids"] == [by_winner["杭州甲医疗科技有限公司"]["winner_org_id"]]
    assert by_brand["联影"]["winner_org_ids"] == [by_winner["上海乙医疗器械有限公司"]["winner_org_id"]]

    # Hyphenated section lot keys in same cluster keep both lots distinct & active
    f_lot7 = _base_fact(
        notice_type="award",
        title="某医院设备采购项目中标公告",
        lots=[{
            "lot_key": "1",
            "name": {"value": "WCYCXTJ-7标段", "prov": {"evidence_ref": ev_w}},
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "公司A", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "300000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    f_lot3 = _base_fact(
        notice_type="award",
        title="某医院设备采购项目中标公告WCYCXTJ-3标段",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "公司B", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "400000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    l7 = extract_award_lines(f_lot7, source_id="zhejiang-ggzy", cluster_id="pcl_hyph")
    l3 = extract_award_lines(f_lot3, source_id="zhejiang-ggzy", cluster_id="pcl_hyph")
    assert l7[0]["lot_key_norm"] == "7"
    assert l3[0]["lot_key_norm"] == "3"
    resolved_h = resolve_cluster_line_activity([*l7, *l3])
    assert all(r["is_project_active"] for r in resolved_h)


def test_real_pg_repair_b2_award_lines(pg_factory):
    pg = pg_factory()
    db.migrate(pg["owner"], domain_intelligence.MIGRATIONS)
    app_db = db.Database(pg["app"], pool_timeout=2)
    now = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)
    ev_w = ids.new("ev")

    f_single = _base_fact(
        notice_type="award",
        title="单采购人历史行",
        buyer_name="深圳市南山区人民医院",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "迈瑞合作商A", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "500000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    f_multi_br = _base_fact(
        notice_type="award",
        title="多中标人品牌隔离待修复",
        buyer_name="浙江省中医院",
        lots=[{
            "lot_key": "1",
            "bid_results": [
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "杭州中标一公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "600000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [{"name": {"value": "CT", "prov": {"evidence_ref": ev_w}}, "brand": {"value": "GE", "prov": {"evidence_ref": ev_w}}}],
                },
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "杭州中标二公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "700000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [{"name": {"value": "DR", "prov": {"evidence_ref": ev_w}}, "brand": {"value": "联影", "prov": {"evidence_ref": ev_w}}}],
                },
            ],
        }],
    )
    f_joint = _base_fact(
        notice_type="tender",
        title="联合采购人招标待修复",
        buyer_name="甲方医院、乙方医院",
        budget="800000",
    )
    f_h7 = _base_fact(
        notice_type="award",
        title="某中心设备采购项目中标",  # Hyphenated lot token only inside lot_name!
        buyer_name="某中心",
        lots=[{
            "lot_key": "1",
            "name": {"value": "WCYCXTJ-7标段", "prov": {"evidence_ref": ev_w}},
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "中标七公司", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "300000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    f_h3 = _base_fact(
        notice_type="award",
        title="某中心设备WCYCXTJ-3标段中标",
        buyer_name="某中心",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "中标三公司", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "400000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )

    pcl_single = ids.new("pcl")
    pcl_br = ids.new("pcl")
    pcl_joint = ids.new("pcl")
    pcl_hyph = ids.new("pcl")
    pp = ids.new("pp")

    with psycopg.connect(pg["owner"]) as c:
        specs = [
            (f_single, pcl_single, "深圳市南山区人民医院", None, 500000),
            (f_multi_br, pcl_br, "浙江省中医院", None, 1300000),
            # Realistic ingested state: dom_proc_notices_current.buyer_name stores only parts[0],
            # while full joint-buyer string remains inside dv.content->'buyer'->>'name_raw'.
            (f_joint, pcl_joint, "甲方医院", 800000, None),
            (f_h7, pcl_hyph, "某中心", None, 300000),
            (f_h3, pcl_hyph, "某中心", None, 400000),
        ]
        created_clusters: set[str] = set()
        for idx, (fobj, pcl, b_raw, b_amt, a_amt) in enumerate(specs):
            fid = fobj["id"]
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', 'zhejiang-ggzy', %s, 0, 1)",
                (fid, f"b2-{idx}"),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:zhejiang-ggzy\"]'::jsonb, %s, %s)",
                (fid, json.dumps(fobj), f"sha256:{hashlib.sha256(f'b2-{idx}'.encode()).hexdigest()}", ids.new("snp"), ids.new("exr"), now, now),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, region_code, budget_cny, award_amount_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, 'zhejiang-ggzy', %s, 'goods', %s, %s, %s, '330100', %s, %s, %s, %s, %s, %s, 'notice_body', false)",
                (fid, fobj["notice_type"], fobj["title"]["value"], pp, b_raw, b_amt, a_amt, now, now, now, now),
            )
            if pcl not in created_clusters:
                created_clusters.add(pcl)
                c.execute(
                    "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                    "VALUES (%s, %s, 'goods', '33', false, %s, %s)",
                    (pcl, f"key-{pcl}", 2 if pcl == pcl_hyph else 1, fid),
                )
            c.execute(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                "VALUES (%s, %s, 'zhejiang-ggzy', 2, 'title', 0.9)",
                (pcl, fid),
            )
        c.commit()

    try:
        with reqctx.use(reqctx.service("test")):
            with app_db.tx() as conn:
                for fobj, pcl in ((f_single, pcl_single), (f_multi_br, pcl_br), (f_joint, pcl_joint), (f_h7, pcl_hyph), (f_h3, pcl_hyph)):
                    sync_award_lines_for_notice(conn, fobj, source_id="zhejiang-ggzy", cluster_id=pcl, project_id=pp)
                # Simulate pre-0011 legacy defects: empty buyer arrays, polluted multi-winner brand winner_org_ids, collapsed lot_key='1'
                conn.execute(text("UPDATE dom_award_lines SET buyer_names = '{}', buyer_org_ids = '{}'"))
                all_wids = [
                    r[0]
                    for r in conn.execute(
                        text("SELECT DISTINCT winner_org_id FROM dom_award_lines WHERE fact_id = :fid"),
                        {"fid": f_multi_br["id"]},
                    ).all()
                ]
                conn.execute(
                    text("UPDATE dom_award_brand_lines SET winner_org_ids = :wids WHERE fact_id = :fid"),
                    {"wids": all_wids, "fid": f_multi_br["id"]},
                )
                conn.execute(
                    text("UPDATE dom_award_lines SET lot_key_norm = '1' WHERE fact_id = ANY(:fids)"),
                    {"fids": [f_h7["id"], f_h3["id"]]},
                )

            dry = repair_b2_award_lines(app_db, excluded_sources=frozenset(), dry_run=True)
            assert dry["error_count"] == 0
            assert dry["buyer_arrays_updated"] >= 1
            assert dry["target_fact_ids"] == 4
            with app_db.tx() as conn:
                still_empty = conn.execute(text("SELECT count(*) FROM dom_award_lines WHERE buyer_org_ids = '{}'")).scalar_one()
                assert still_empty >= 1

            res = repair_b2_award_lines(app_db, excluded_sources=frozenset(), dry_run=False)
            assert res["error_count"] == 0
            assert res["target_fact_ids"] == 4
            with app_db.tx() as conn:
                rem_empty = conn.execute(
                    text("SELECT count(*) FROM dom_award_lines WHERE buyer_org_id IS NOT NULL AND buyer_org_ids = '{}'"),
                ).scalar_one()
                assert rem_empty == 0
                j_row = conn.execute(
                    text("SELECT buyer_names FROM dom_award_lines WHERE fact_id = :fid"),
                    {"fid": f_joint["id"]},
                ).scalar_one()
                assert j_row == ["甲方医院", "乙方医院"]
                br_lens = {
                    r["brand"]: len(r["winner_org_ids"])
                    for r in conn.execute(
                        text("SELECT brand, winner_org_ids FROM dom_award_brand_lines WHERE fact_id = :fid"),
                        {"fid": f_multi_br["id"]},
                    ).mappings().all()
                }
                assert br_lens == {"GE": 1, "联影": 1}
                h_keys = {
                    r["fact_id"]: (r["lot_key_norm"], r["is_project_active"])
                    for r in conn.execute(
                        text("SELECT fact_id, lot_key_norm, is_project_active FROM dom_award_lines WHERE cluster_id = :cid"),
                        {"cid": pcl_hyph},
                    ).mappings().all()
                }
                assert h_keys[f_h7["id"]] == ("7", True)
                assert h_keys[f_h3["id"]] == ("3", True)
    finally:
        app_db.close()


def test_b23_canonical_stage_content_dup_failover_parity():
    """B2.3: inquiry/price_limit content_dup shares canonical stage ('tender') with tender donor in both award_lines & clustering."""
    from miaoqia.domain_intelligence.domain.clustering import elect_cluster_representatives

    f_donor = ids.new("ntc")
    f_dup = ids.new("ntc")
    now_dt = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)
    donor_fact = _base_fact(notice_type="tender", title="某设备询价采购公告", budget="400000", fact_id=f_donor)
    dup_fact = _base_fact(notice_type="inquiry", title="某设备询价采购公告", budget="400000", fact_id=f_dup)

    raw_lines = [
        *extract_award_lines(donor_fact, source_id="src-donor", cluster_id="pcl_b23_dup", is_content_dup=False, first_observed_at=now_dt),
        *extract_award_lines(dup_fact, source_id="src-fallback", cluster_id="pcl_b23_dup", is_content_dup=True, first_observed_at=now_dt),
    ]
    members = [
        {"fact_id": f_donor, "source_id": "src-donor", "notice_type": "tender", "is_content_dup": False, "source_tier": 2, "completeness_score": 90, "observed_at": now_dt},
        {"fact_id": f_dup, "source_id": "src-fallback", "notice_type": "inquiry", "is_content_dup": True, "source_tier": 4, "completeness_score": 60, "observed_at": now_dt},
    ]

    # 1. Both approved -> donor wins, inquiry dup stays suppressed (NOT promoted as a separate notice_type).
    res_both = {r["fact_id"]: r for r in resolve_cluster_line_activity(raw_lines, excluded_sources=frozenset())}
    el_both = elect_cluster_representatives(members, approved_sources={"src-donor", "src-fallback"})
    assert res_both[f_donor]["is_project_active"] is True and res_both[f_donor]["is_stage_active"] is True
    assert res_both[f_dup]["is_project_active"] is False and res_both[f_dup]["superseded_reason"] == "content_dup"
    assert el_both["by_fact"][f_donor]["is_cluster_rep"] is True
    assert "stage_rep" not in el_both["by_fact"][f_dup]["dedup_roles"]

    # 2. Donor excluded -> inquiry content_dup promotes identically in both engines.
    res_fail = {r["fact_id"]: r for r in resolve_cluster_line_activity(raw_lines, excluded_sources=frozenset({"src-donor"}))}
    el_fail = elect_cluster_representatives(members, approved_sources={"src-fallback"})
    assert res_fail[f_donor]["superseded_reason"] == "source_excluded"
    assert res_fail[f_dup]["is_project_active"] is True
    assert res_fail[f_dup]["is_stage_active"] is True
    assert res_fail[f_dup]["is_budget_active"] is True
    assert el_fail["by_fact"][f_dup]["is_cluster_rep"] is True
    assert "stage_rep" in el_fail["by_fact"][f_dup]["dedup_roles"]
    assert el_fail["by_fact"][f_dup]["is_content_dup"] is False


def test_real_pg_b23_epc_sublot_disambiguation_and_recompute_b23_clusters(pg_factory):
    """B2.3: Persist lot_key_norm='1::<norm_name>' for multi-sublot EPC cluster, prevent mirror dup, sum won/procured lots, and verify recompute_b23_clusters."""
    from miaoqia.domain_intelligence.application.award_lines import recompute_b23_clusters
    from miaoqia.domain_intelligence.application.queries import Queries

    pg = pg_factory()
    db.migrate(pg["owner"], domain_intelligence.MIGRATIONS)
    app_db = db.Database(pg["app"], pool_timeout=2)
    now = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
    ev_w = ids.new("ev")

    buyer = "广州市净水有限公司"
    winner_main = "广州市市政工程设计研究总院有限公司"
    pp = "pp_01M9BWW9D5VA0QRTGTXX0YA8DJ"
    pcl = ids.new("pcl")

    def _sublot_fact(lot_title: str, winner: str, price: str, brand: str, *, notice_type: str = "award", fact_id: str | None = None) -> dict:
        lot = {
            "lot_key": "1",
            "name": {"value": lot_title, "prov": {"evidence_ref": ev_w}},
            "bid_results": [{
                "stage": "contract" if notice_type == "contract" else "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": winner, "prov": {"evidence_ref": ev_w}},
                "price": {"value": price, "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                "awarded_items": [{"name": {"value": "工程设备", "prov": {"evidence_ref": ev_w}}, "brand": {"value": brand, "prov": {"evidence_ref": ev_w}}}],
            }],
        }
        if notice_type == "contract":
            return _base_fact(
                notice_type="contract",
                title=f"净水厂EPC {lot_title}合同公告",
                buyer_name=buyer,
                lots=[lot],
                contract={
                    "supplier": {"name_raw": winner, "prov": {"evidence_ref": ev_w}},
                    "amount": {"value": price, "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "items": [{"name": {"value": "工程设备", "prov": {"evidence_ref": ev_w}}, "brand": {"value": brand, "prov": {"evidence_ref": ev_w}}}],
                },
                fact_id=fact_id,
            )
        return _base_fact(notice_type="award", title=f"净水厂EPC {lot_title}中标公告", buyer_name=buyer, lots=[lot], fact_id=fact_id)

    f_sub1 = _sublot_fact("猎德污水处理厂工程总承包", winner_main, "2372000000", "华为")
    f_sub2 = _sublot_fact("沥滘污水处理厂扩建总承包", winner_main, "1833000000", "新华三")
    f_sub2_dup = _sublot_fact("沥滘污水处理厂扩建总承包", winner_main, "1833000000", "新华三")
    f_sub3 = _sublot_fact("大坦沙污水厂升级总承包", "另一中标工程公司A", "50000000", "海康威视")
    f_sub4 = _sublot_fact("西朗污水厂提标工程总承包", "另一中标工程公司B", "60000000", "迈瑞")
    f_sub5 = _sublot_fact("石井净水厂管网工程总承包", "另一中标工程公司C", "70000000", "联影")
    f_sub1_ctr = _sublot_fact("猎德污水处理厂工程总承包", winner_main, "2372000000", "华为", notice_type="contract")

    specs = [
        (f_sub1, "gzggzy", False, 2372000000),
        (f_sub2, "gzggzy", False, 1833000000),
        (f_sub2_dup, "national-public-resources", True, 1833000000),
        (f_sub3, "gzggzy", False, 50000000),
        (f_sub4, "gzggzy", False, 60000000),
        (f_sub5, "gzggzy", False, 70000000),
        (f_sub1_ctr, "gzggzy", False, 2372000000),
    ]
    with psycopg.connect(pg["owner"]) as c:
        c.execute(
            "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
            "VALUES (%s, %s, 'works', '44', false, %s, %s)",
            (pcl, f"epc-{pcl}", len(specs), f_sub1["id"]),
        )
        for idx, (fobj, sid, is_dup, amt) in enumerate(specs):
            fid = fobj["id"]
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                (fid, sid, f"b23-epc-{idx}"),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                (fid, json.dumps(fobj, ensure_ascii=False), f"sha256:{hashlib.sha256(f'b23-{idx}'.encode()).hexdigest()}", ids.new("snp"), ids.new("exr"), json.dumps([f"public:{sid}"]), now, now),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, region_code, budget_cny, award_amount_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, %s, %s, 'works', %s, %s, %s, '440100', NULL, %s, %s, %s, %s, %s, 'notice_body', false)",
                (fid, sid, fobj["notice_type"], fobj["title"]["value"], pp, buyer, amt, now, now, now, now),
            )
            c.execute(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, is_content_dup, confidence) "
                "VALUES (%s, %s, %s, 2, 'title', %s, 0.9)",
                (pcl, fid, sid, is_dup),
            )
        c.commit()

    try:
        with reqctx.use(reqctx.service("test")):
            with app_db.tx() as conn:
                for fobj, sid, is_dup, _ in specs:
                    sync_award_lines_for_notice(conn, fobj, source_id=sid, cluster_id=pcl, project_id=pp, is_content_dup=is_dup)
                assert recompute_cluster_award_lines(conn, pcl) == 0  # idempotent on 2nd run

                al_rows = conn.execute(
                    text("""
                        SELECT fact_id, is_content_dup, lot_key_norm, is_stage_active, is_project_active, superseded_reason
                        FROM dom_award_lines
                        WHERE cluster_id = :cid
                    """),
                    {"cid": pcl},
                ).mappings().all()
                by_fid = {r["fact_id"]: dict(r) for r in al_rows}
                assert all(r["lot_key_norm"].startswith("1::") for r in al_rows if not r["is_content_dup"]), al_rows
                assert by_fid[f_sub2_dup["id"]]["superseded_reason"] == "content_dup"
                assert by_fid[f_sub2_dup["id"]]["is_project_active"] is False
                # f_sub1_ctr supersedes f_sub1 inside sublot-1 bucket ONLY, leaving f_sub2..f_sub5 active!
                assert by_fid[f_sub1_ctr["id"]]["lot_key_norm"] == by_fid[f_sub1["id"]]["lot_key_norm"]
                assert by_fid[f_sub1_ctr["id"]]["is_project_active"] is True
                assert by_fid[f_sub1["id"]]["is_project_active"] is False
                for fid_active in (f_sub2["id"], f_sub3["id"], f_sub4["id"], f_sub5["id"], f_sub1_ctr["id"]):
                    assert by_fid[fid_active]["is_project_active"] is True

                abl_lks = {
                    r["fact_id"]: r["lot_key_norm"]
                    for r in conn.execute(
                        text("SELECT fact_id, lot_key_norm FROM dom_award_brand_lines WHERE cluster_id = :cid AND NOT is_content_dup"),
                        {"cid": pcl},
                    ).mappings().all()
                }
                assert len(abl_lks) == 6 and all(v.startswith("1::") for v in abl_lks.values())

            with reqctx.use(reqctx.Context(reqctx.Principal("u_b23", "user"), "tenant", "cell", "interactive")):
                q = Queries(app_db)
                w_oid = sdk_public_org_id_for(org_profile_key(winner_main, None))
                b_oid = sdk_public_org_id_for(org_profile_key(buyer, None))
                allowed = frozenset({"gzggzy", "national-public-resources"})
                won = q.org_won_history_lines([w_oid], allowed_sources=allowed, limit=20)
                st = q.org_statistics_from_award_lines([w_oid], allowed_sources=allowed)
                proc = q.org_procured_history_lines([b_oid], allowed_sources=allowed, limit=20)
                assert len(won) == 1
                assert won[0]["lot_count"] == 2
                assert won[0]["award_amount_cny"] == 4205000000.0
                assert st["total_award_cny"] == 4205000000.0
                assert len(proc) == 1
                assert proc[0]["lot_count"] == 5

            # Simulate pre-B2.3 collapsed lot_key_norm='1' rows and verify recompute_b23_clusters repairs both tables.
            with app_db.tx() as conn:
                conn.execute(text("UPDATE dom_award_lines SET lot_key_norm = '1' WHERE cluster_id = :cid"), {"cid": pcl})
                conn.execute(text("UPDATE dom_award_brand_lines SET lot_key_norm = '1' WHERE cluster_id = :cid"), {"cid": pcl})
            summary = recompute_b23_clusters(app_db, excluded_sources=frozenset())
            assert summary["error_count"] == 0 and summary["clusters_recomputed"] == 1
            with app_db.tx() as conn:
                repaired_al = conn.execute(
                    text("SELECT count(*) FROM dom_award_lines WHERE cluster_id = :cid AND starts_with(lot_key_norm, '1::')"),
                    {"cid": pcl},
                ).scalar_one()
                repaired_abl = conn.execute(
                    text("SELECT count(*) FROM dom_award_brand_lines WHERE cluster_id = :cid AND starts_with(lot_key_norm, '1::')"),
                    {"cid": pcl},
                ).scalar_one()
                assert repaired_al == 6
                assert repaired_abl == 6
    finally:
        app_db.close()


def test_wave20_multi_winner_brand_isolation_and_maintenance_guard():
    from miaoqia.domain_intelligence.domain.award_lines import extract_award_brand_lines, extract_award_lines

    fact = {
        "id": "ntc_01M9TESTMULTIWNNR00000000001",
        "version": 1,
        "notice_type": "award",
        "rights_tags": ["public:test-source"],
        "observed_at": "2026-12-10T01:00:00Z",
        "recorded_at": "2026-12-10T01:00:00Z",
        "published_at": {"value": "2026-12-10T00:00:00Z"},
        "title": {"value": "某三甲医院医疗设备多包采购中标结果公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "buyer": {"name_raw": "某三甲医院"},
        "lots": [
            {
                "lot_key": "1",
                "name": {"value": "包1：监护仪"},
                "items": [{"name": {"value": "多参数监护仪"}, "brand": {"value": "迈瑞"}}],
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "经销商甲有限公司"},
                        "awarded_items": [{"name": {"value": "多参数监护仪"}, "brand": {"value": "迈瑞"}}],
                    }
                ],
            },
            {
                "lot_key": "2",
                "name": {"value": "包2：无品牌通用设备"},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "经销商乙有限公司"},
                    }
                ],
            },
            {
                "lot_key": "3",
                "name": {"value": "包3：原厂投标标段"},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "上海联影医疗科技股份有限公司"},
                    }
                ],
            },
        ],
    }

    lines = extract_award_lines(fact, source_id="test-source", cluster_id="pcl_test")
    by_lot = {r["lot_key_norm"]: r for r in lines}
    assert by_lot["1"]["brands"] == ["迈瑞"]
    assert by_lot["2"]["brands"] == []
    assert by_lot["2"]["brand_evidence_ref"] is None
    assert by_lot["3"]["brands"] == ["联影"]

    blines = extract_award_brand_lines(fact, source_id="test-source", cluster_id="pcl_test", outcome_rows=lines)
    by_brand = {r["brand"]: r for r in blines}
    assert len(by_brand["迈瑞"]["winner_org_ids"]) == 1
    assert len(by_brand["联影"]["winner_org_ids"]) == 1
    assert by_brand["迈瑞"]["winner_org_ids"] != by_brand["联影"]["winner_org_ids"]

    maint_fact = {
        **fact,
        "id": "ntc_01M9TESTMAINT000000000000002",
        "title": {"value": "某医院联影CT维保服务多包采购中标公告"},
        "lots": [
            {
                "lot_key": "1",
                "name": {"value": "包1：CT维保"},
                "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "上海联影医疗科技股份有限公司"}}],
            },
            {
                "lot_key": "2",
                "name": {"value": "包2：超声维保"},
                "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "深圳开立生物医疗科技股份有限公司"}}],
            },
        ],
    }
    mlines = extract_award_lines(maint_fact, source_id="test-source", cluster_id="pcl_test2")
    assert all(r["brands"] == [] and r["brand_evidence_ref"] is None for r in mlines)


def test_extract_candidate_dedup_preserves_price_and_consortium_members():
    """INV-09 regression: repeated candidate bid_results tables merge by (lot, lead) preserving non-None price and consortium members."""
    ev_w = ids.new("ev")
    ev_p = ids.new("ev")
    fact = _base_fact(
        notice_type="candidate",
        title="某电力工程EPC中标候选人公示",
        lots=[{
            "lot_key": "1",
            "bid_results": [
                {
                    "stage": "candidate",
                    "rank": 1,
                    "bidder": {"name_raw": "中国电力工程顾问集团西北电力设计院有限公司", "prov": {"evidence_ref": ev_w}},
                },
                {
                    "stage": "candidate",
                    "rank": 2,
                    "bidder": {"name_raw": "中国电力工程顾问集团华北电力设计院有限公司", "prov": {"evidence_ref": ev_w}},
                    "consortium_members": [
                        {"name_raw": "中国能源建设集团安徽电力建设第二工程有限公司", "prov": {"evidence_ref": ev_w}},
                        {"name_raw": "中国能源建设集团江苏省电力建设第三工程有限公司", "prov": {"evidence_ref": ev_w}},
                    ],
                },
                {
                    "stage": "candidate",
                    "rank": 3,
                    "bidder": {"name_raw": "中国能源建设集团广东省电力设计研究院有限公司", "prov": {"evidence_ref": ev_w}},
                },
                # Duplicate Rank-1 entry from a repeated table, this time carrying the bid price:
                {
                    "stage": "candidate",
                    "rank": 1,
                    "price_kind": "total",
                    "bidder": {"name_raw": "中国电力工程顾问集团西北电力设计院有限公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "5582000000.00", "currency": "CNY", "prov": {"evidence_ref": ev_p}},
                },
                # Duplicate Rank-3 entry without price:
                {
                    "stage": "candidate",
                    "rank": 3,
                    "bidder": {"name_raw": "中国能源建设集团广东省电力设计研究院有限公司", "prov": {"evidence_ref": ev_w}},
                },
            ],
        }],
    )
    rows = extract_award_lines(fact, source_id="national-public-resources", cluster_id="pcl_cand_dedup")
    assert len(rows) == 5
    keys = [(r["lot_key_norm"], r["winner_name"]) for r in rows]
    assert len(keys) == len(set(keys))
    by_winner = {r["winner_name"]: r for r in rows}
    r1 = by_winner["中国电力工程顾问集团西北电力设计院有限公司"]
    assert r1["candidate_rank"] == 1
    assert r1["lot_amount_cny"] == Decimal("5582000000.00")
    assert r1["effective_amount_cny"] == Decimal("5582000000.00")
    assert r1["candidate_rank1_amount_cny"] == Decimal("5582000000.00")
    assert r1["allocation_method"] == "lot_total"
    assert by_winner["中国电力工程顾问集团华北电力设计院有限公司"]["consortium_size"] == 3
    assert by_winner["中国能源建设集团安徽电力建设第二工程有限公司"]["is_lead"] is False
    assert by_winner["中国能源建设集团广东省电力设计研究院有限公司"]["candidate_rank"] == 3


def test_real_pg_backfill_award_lines_emit_outbox(pg_factory):
    pg = pg_factory()
    db.migrate(pg["owner"], domain_intelligence.MIGRATIONS)
    app_db = db.Database(pg["app"], pool_timeout=2)
    now = datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc)
    ev_w = ids.new("ev")
    f_c = _base_fact(
        notice_type="candidate",
        title="某医院设备中标候选人公示",
        lots=[{
            "lot_key": "1",
            "bid_results": [
                {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "甲公司", "prov": {"evidence_ref": ev_w}}},
                {"stage": "candidate", "rank": 1, "price_kind": "total", "bidder": {"name_raw": "甲公司", "prov": {"evidence_ref": ev_w}}, "price": {"value": "500000", "currency": "CNY", "prov": {"evidence_ref": ev_w}}},
            ],
        }],
    )
    pp = ids.new("pp")
    pcl = ids.new("pcl")
    with psycopg.connect(pg["owner"]) as c:
        c.execute(
            "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
            "VALUES (%s, 'INF-PROC', 'tendering.notice', 'zhejiang-ggzy', 'kc', 0, 1)",
            (f_c["id"],),
        )
        c.execute(
            "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
            "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:zhejiang-ggzy\"]'::jsonb, %s, %s)",
            (f_c["id"], json.dumps(f_c), f"sha256:{hashlib.sha256(b'kc').hexdigest()}", ids.new("snp"), ids.new("exr"), now, now),
        )
        c.execute(
            "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
            "VALUES (%s, 1, 'zhejiang-ggzy', 'candidate', 'goods', %s, %s, '某医院', '330100', %s, %s, %s, %s, 'notice_body', false)",
            (f_c["id"], f_c["title"]["value"], pp, now, now, now, now),
        )
        c.execute(
            "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
            "VALUES (%s, 'k-kc', 'goods', '33', false, 1, %s)",
            (pcl, f_c["id"]),
        )
        c.execute(
            "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
            "VALUES (%s, %s, 'zhejiang-ggzy', 2, 'title', 0.9)",
            (pcl, f_c["id"]),
        )
        c.commit()

    try:
        with reqctx.use(reqctx.service("test")):
            res = backfill_award_lines(app_db, cluster_ids=[pcl], emit_outbox=True)
            assert res["error_count"] == 0
            assert res["lines_written"] == 1
            assert res["outbox_events_emitted"] == 1
            with app_db.tx() as conn:
                cnt = conn.execute(
                    text("SELECT count(*) FROM kernel_outbox WHERE envelope->>'type' = 'domain.fact.upserted.v1' AND envelope->'data'->>'fact_id' = :fid"),
                    {"fid": f_c["id"]},
                ).scalar_one()
                assert cnt == 1
    finally:
        app_db.close()


def test_m21_sole_oem_single_winner_brand_isolation():
    """M2.1-C regression (ntc_01M9S0VMMKN584Y9XKC2JKJKHP scenario): sole-OEM winner suppresses unrelated title brands."""
    from miaoqia.domain_intelligence.domain.notice_projection import extract_notice_current

    ev_t = ids.new("ev")
    ev_w = ids.new("ev")
    fact = {
        "id": "ntc_01M9S0VMMKN584Y9XKC2JKJKHP",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某医院GE、西门子、飞利浦、迈瑞CT维保及配件采购中标公告", "prov": {"ev": ev_t}},
        "buyer": {"name_raw": "某市人民医院", "prov": {"ev": ev_t}},
        "observed_at": "2026-12-10T08:00:00Z",
        "recorded_at": "2026-12-10T08:00:00Z",
        "published_at": {"value": "2026-12-10T08:00:00Z", "precision": "second", "prov": {"ev": ev_t}},
        "award_amount": {"value": "880000", "currency": "CNY", "raw": "88万元", "prov": {"ev": ev_w}},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "飞利浦(中国)投资有限公司", "prov": {"ev": ev_w}},
            }],
        }],
    }
    cur = extract_notice_current(fact, source_id="anhui-ggzy")
    assert cur["brands"] == ["飞利浦"]

    lines = extract_award_lines(fact, source_id="anhui-ggzy", cluster_id="pcl_philips_m21")
    assert len(lines) == 1
    assert lines[0]["brands"] == ["飞利浦"]

    blines = extract_award_brand_lines(fact, source_id="anhui-ggzy", cluster_id="pcl_philips_m21", outcome_rows=lines)
    assert [b["brand"] for b in blines] == ["飞利浦"]


def test_m22_shenze_epc_three_unfolded_winners_fold_and_preserve_total_award():
    """M2.2 Layer 3 (ntc_01M9H6V883SW79QY55XKN34K40 scenario): 3 unfolded EPC winners fold cleanly without triple-counting."""
    ev_id = ids.new("ev")
    fact = {
        "id": "ntc_01M9H6V883SW79QY55XKN34K40",
        "version": 6,
        "notice_type": "award",
        "procurement_category": "works",
        "title": {"value": "深泽县滹沱河沿岸绿色科创产业园区建设项目工程总承包（二次）中标结果公告", "prov": {"ev": ev_id}},
        "buyer": {"name_raw": "深泽县环盛城市建设开发有限公司", "prov": {"ev": ev_id}},
        "observed_at": "2026-12-11T00:08:01Z",
        "recorded_at": "2026-12-11T00:08:01Z",
        "published_at": {"value": "2026-11-18T01:00:00Z", "precision": "second", "prov": {"ev": ev_id}},
        "award_amount": {"value": "2023346444.2", "currency": "CNY", "raw": "2023346444.20（元）", "prov": {"ev": ev_id}},
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "中铁二十三局集团有限公司", "prov": {"ev": ev_id}}},
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "中建港航局集团有限公司", "prov": {"ev": ev_id}}},
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "机械工业第六设计研究院有限公司", "prov": {"ev": ev_id}}},
            ],
        }],
    }
    lines = extract_award_lines(fact, source_id="hebei-ggzy", cluster_id="pcl_shenze_epc_m22")
    assert len(lines) == 3
    by_name = {r["winner_name"]: r for r in lines}
    assert by_name["中铁二十三局集团有限公司"]["is_lead"] is True
    assert by_name["中铁二十三局集团有限公司"]["winner_role"] == "winner"
    assert by_name["中建港航局集团有限公司"]["is_lead"] is False
    assert by_name["中建港航局集团有限公司"]["winner_role"] == "consortium_member"
    assert by_name["机械工业第六设计研究院有限公司"]["is_lead"] is False
    assert by_name["机械工业第六设计研究院有限公司"]["winner_role"] == "consortium_member"
    assert all(r["consortium_size"] == 3 for r in lines)
    total_eff = sum((r["effective_amount_cny"] or Decimal(0)) for r in lines)
    assert total_eff == Decimal("2023346444.20")


def test_batch_e5_sole_alnum_lot_supersedes_unpartitioned_1_and_negative_control():

    # Positive: generic lot "1" tender vs sole alphanumeric "DCS-TJ-SG01" award supersedes "1".
    rows_pos = [
        {"line_id": "1", "fact_id": "ntc_t", "source_id": "s", "stage": "tender", "stage_rank": 0, "lot_key_norm": "1", "lot_name": "某工程招标公告", "is_lead": True, "published_at": datetime(2026, 12, 1, tzinfo=timezone.utc)},
        {"line_id": "2", "fact_id": "ntc_a", "source_id": "s", "stage": "award", "stage_rank": 2, "lot_key_norm": "DCS-TJ-SG01", "lot_name": "DCS-TJ-SG01标段", "is_lead": True, "winner_name": "甲公司", "lot_amount_cny": Decimal("1000000"), "effective_amount_cny": Decimal("1000000"), "published_at": datetime(2026, 12, 5, tzinfo=timezone.utc)},
    ]
    out_pos = resolve_cluster_line_activity(rows_pos)
    assert out_pos[0]["is_project_active"] is False
    assert out_pos[0]["superseded_reason"] == "higher_stage"
    assert out_pos[1]["is_project_active"] is True

    # Negative control: plain digit "2" does NOT supersede unpartitioned "1" by sole-alnum rule.
    rows_neg = [
        {"line_id": "1", "fact_id": "ntc_t", "source_id": "s", "stage": "tender", "stage_rank": 0, "lot_key_norm": "1", "lot_name": "第1标段", "is_lead": True, "published_at": datetime(2026, 12, 1, tzinfo=timezone.utc)},
        {"line_id": "2", "fact_id": "ntc_a", "source_id": "s", "stage": "award", "stage_rank": 2, "lot_key_norm": "2", "lot_name": "第2标段", "is_lead": True, "winner_name": "甲公司", "lot_amount_cny": Decimal("1000000"), "effective_amount_cny": Decimal("1000000"), "published_at": datetime(2026, 12, 5, tzinfo=timezone.utc)},
    ]
    out_neg = resolve_cluster_line_activity(rows_neg)
    assert out_neg[0]["is_project_active"] is True
    assert out_neg[1]["is_project_active"] is True


def test_e_parity_stage_scoped_content_dup_and_brand_lot_attribution():
    """E-parity: stage-scoped content_dup suppression, clean multi-lot activation, and Fujian CT brand isolation."""
    from miaoqia.domain_intelligence.domain.award_lines import _safe_org_id

    ev_w = ids.new("ev")

    # 1a. Repeated multi-winner award table (e.g. nanjing-ggzy 采购包1/2/3/4):
    #     lot 1/2/4 flagged content_dup=True and lot 3 content_dup=False -> lot 1/2/4 stay suppressed.
    repeated_table_rows = [
        {"line_id": "al_1", "fact_id": "ntc_1", "source_id": "nanjing-ggzy", "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": "采购包1", "is_content_dup": True, "is_lead": True, "winner_name": "供应商甲", "effective_amount_cny": Decimal("1000000"), "published_at": datetime(2026, 12, 1, tzinfo=timezone.utc)},
        {"line_id": "al_2", "fact_id": "ntc_2", "source_id": "nanjing-ggzy", "stage": "award", "stage_rank": 2, "lot_key_norm": "2", "lot_name": "采购包2", "is_content_dup": True, "is_lead": True, "winner_name": "供应商乙", "effective_amount_cny": Decimal("2000000"), "published_at": datetime(2026, 12, 2, tzinfo=timezone.utc)},
        {"line_id": "al_3", "fact_id": "ntc_3", "source_id": "donor-excl", "stage": "award", "stage_rank": 2, "lot_key_norm": "3", "lot_name": "采购包3", "is_content_dup": False, "is_lead": True, "winner_name": "供应商丙", "effective_amount_cny": Decimal("3000000"), "published_at": datetime(2026, 12, 3, tzinfo=timezone.utc)},
        {"line_id": "al_4", "fact_id": "ntc_4", "source_id": "nanjing-ggzy", "stage": "award", "stage_rank": 2, "lot_key_norm": "4", "lot_name": "采购包4", "is_content_dup": True, "is_lead": True, "winner_name": "供应商丁", "effective_amount_cny": Decimal("4000000"), "published_at": datetime(2026, 12, 4, tzinfo=timezone.utc)},
    ]
    res_rep = {r["fact_id"]: r for r in resolve_cluster_line_activity(repeated_table_rows)}
    assert res_rep["ntc_3"]["is_project_active"] is True
    for dup_fid in ("ntc_1", "ntc_2", "ntc_4"):
        assert res_rep[dup_fid]["is_project_active"] is False
        assert res_rep[dup_fid]["superseded_reason"] == "content_dup"

    # When non-dup donor (ntc_3) is excluded, failover promotes strictly ONE copy, not all 3.
    res_failover = [r for r in resolve_cluster_line_activity(repeated_table_rows, excluded_sources={"donor-excl"}) if r["fact_id"] != "ntc_3"]
    active_failover = [r for r in res_failover if r["is_project_active"]]
    assert len(active_failover) == 1
    assert sum(1 for r in res_failover if r["superseded_reason"] == "content_dup") == 2

    # 1b. Suqian Hospital clean cluster (clusters.py:646 clears false content_dup when subproject_token differs):
    suqian_clean_rows = [
        {"line_id": "al_1", "fact_id": "ntc_1", "source_id": "js-zfcg", "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": "采购包1", "is_content_dup": False, "is_lead": True, "winner_name": "上海合汇心怡", "effective_amount_cny": Decimal("6770000"), "published_at": datetime(2026, 12, 1, tzinfo=timezone.utc)},
        {"line_id": "al_2", "fact_id": "ntc_2", "source_id": "js-zfcg", "stage": "award", "stage_rank": 2, "lot_key_norm": "2", "lot_name": "采购包2", "is_content_dup": False, "is_lead": True, "winner_name": "江苏苏豪", "effective_amount_cny": Decimal("14480000"), "published_at": datetime(2026, 12, 1, tzinfo=timezone.utc)},
        {"line_id": "al_3", "fact_id": "ntc_3", "source_id": "js-zfcg", "stage": "award", "stage_rank": 2, "lot_key_norm": "3", "lot_name": "采购包3", "is_content_dup": False, "is_lead": True, "winner_name": "上海圣泽", "effective_amount_cny": Decimal("16870000"), "published_at": datetime(2026, 12, 1, tzinfo=timezone.utc)},
        {"line_id": "al_4", "fact_id": "ntc_4", "source_id": "js-zfcg", "stage": "award", "stage_rank": 2, "lot_key_norm": "4", "lot_name": "采购包4", "is_content_dup": False, "is_lead": True, "winner_name": "江苏天威虎", "effective_amount_cny": Decimal("19490000"), "published_at": datetime(2026, 12, 1, tzinfo=timezone.utc)},
    ]
    res_sq = {r["lot_key_norm"]: r for r in resolve_cluster_line_activity(suqian_clean_rows)}
    assert all(res_sq[k]["is_project_active"] is True for k in ("1", "2", "3", "4"))
    assert sum(res_sq[k]["effective_amount_cny"] for k in ("1", "2", "3", "4")) == Decimal("57610000")

    # 2. Fujian CT: lot 1 安科 (4111.8万) + lot 3 GE (1.614亿) -> GE stays on lot 3 with 161,400,000 (not 202,518,000 on lot 1).
    fujian_fact = _base_fact(
        notice_type="award",
        title="福建省立医院CT集采中标结果公告",
        award_amount="202518000",
        lots=[
            {
                "lot_key": "1",
                "name": {"value": "合同包1", "prov": {"evidence_ref": ev_w}},
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "price": {"value": "41118000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "bidder": {"name_raw": "深圳安科高技术股份有限公司", "prov": {"evidence_ref": ev_w}},
                }],
            },
            {
                "lot_key": "3",
                "name": {"value": "合同包3 GE超高端CT", "prov": {"evidence_ref": ev_w}},
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "price": {"value": "161400000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "bidder": {"name_raw": "福建国药器械有限公司", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [{"name": {"value": "GE超高端CT", "prov": {"evidence_ref": ev_w}}, "brand": {"value": "GE", "prov": {"evidence_ref": ev_w}}}],
                }],
            },
        ],
    )
    fujian_out = extract_award_lines(fujian_fact, source_id="fj-zfcg", cluster_id="pcl_fj_ct")
    fujian_bl = extract_award_brand_lines(fujian_fact, source_id="fj-zfcg", cluster_id="pcl_fj_ct", outcome_rows=fujian_out)
    assert len(fujian_bl) == 1
    assert fujian_bl[0]["brand"] == "GE"
    assert fujian_bl[0]["lot_key_norm"] == "3"
    assert fujian_bl[0]["effective_amount_cny"] == Decimal("161400000.00")
    assert fujian_bl[0]["award_amount_cny"] == Decimal("161400000.00")
    assert fujian_bl[0]["winner_org_ids"] == [_safe_org_id("福建国药器械有限公司", None)]

    # 3. Multi-lot same brand (GE across lot 1=60万 and lot 2=140万) splits proportionally onto both lot_key_norms.
    multi_lot_ge = _base_fact(
        notice_type="award",
        title="某医院GE影像设备采购中标公告",
        award_amount="2000000",
        lots=[
            {
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "price": {"value": "600000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "bidder": {"name_raw": "供应商甲", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [{"name": {"value": "GE彩超", "prov": {"evidence_ref": ev_w}}, "brand": {"value": "GE", "prov": {"evidence_ref": ev_w}}}],
                }],
            },
            {
                "lot_key": "2",
                "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "price": {"value": "1400000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "bidder": {"name_raw": "供应商乙", "prov": {"evidence_ref": ev_w}},
                    "awarded_items": [{"name": {"value": "GE CT", "prov": {"evidence_ref": ev_w}}, "brand": {"value": "GE", "prov": {"evidence_ref": ev_w}}}],
                }],
            },
        ],
    )
    ml_out = extract_award_lines(multi_lot_ge, source_id="fj-zfcg", cluster_id="pcl_ml_ge")
    ml_bl = extract_award_brand_lines(multi_lot_ge, source_id="fj-zfcg", cluster_id="pcl_ml_ge", outcome_rows=ml_out)
    assert {r["lot_key_norm"]: r["effective_amount_cny"] for r in ml_bl} == {
        "1": Decimal("600000.00"),
        "2": Decimal("1400000.00"),
    }


def test_ws1_post_award_termination_and_reopen_round_supersession():
    """WS1: keep stage='other' (-1) CHECK safety while preventing termination suppression as higher_stage."""
    assert stage_for_notice_type("termination") == ("other", -1)
    assert stage_for_notice_type("failure") == ("other", -1)

    # 1) Award (Dec 1) + Amendment (Dec 2, stage='other') + Termination (Dec 5, stage='other')
    # Amendment must NOT dedup away Termination in Step 1, and Termination must void Award (never higher_stage).
    f_aw = _base_fact(
        notice_type="award",
        title="某医院设备采购中标公告",
        award_amount="500000",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "甲医疗器械有限公司"},
                "price": {"value": "500000", "currency": "CNY"},
            }],
        }],
    )
    f_amd = _base_fact(notice_type="amendment", title="某医院设备采购更正公告")
    f_term = _base_fact(notice_type="termination", title="某医院设备采购终止公告")
    from datetime import timedelta

    def _with_pub(rows, pub_dt):
        for r in rows:
            r["published_at"] = pub_dt
            r["observed_at"] = pub_dt + timedelta(hours=1)
        return rows

    aw_rows = _with_pub(
        extract_award_lines(f_aw, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_term"),
        datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
    )
    amd_rows = _with_pub(
        extract_award_lines(f_amd, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_term"),
        datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc),
    )
    term_rows = _with_pub(
        extract_award_lines(f_term, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_term"),
        datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc),
    )
    res1 = resolve_cluster_line_activity([*aw_rows, *amd_rows, *term_rows])
    by_nt = {r["notice_type"]: r for r in res1}
    assert by_nt["termination"]["is_stage_active"] is True
    assert by_nt["termination"]["is_project_active"] is True
    assert by_nt["termination"]["superseded_reason"] is None
    assert by_nt["termination"]["stage"] == "other"
    assert by_nt["award"]["is_project_active"] is False
    assert by_nt["award"]["superseded_reason"] == "terminated_or_failed"
    assert by_nt["award"]["superseded_by_line_id"] == by_nt["termination"]["line_id"]
    assert by_nt["amendment"]["is_stage_active"] is False
    assert by_nt["amendment"]["is_project_active"] is False
    assert by_nt["amendment"]["superseded_reason"] == "terminated_or_failed"
    assert len({r["fact_id"] for r in res1 if r["stage"] == "other" and r["is_stage_active"]}) == 1

    # 2) Round-1 tender (Dec 1) + failure (Dec 3) + Round-2 award (Dec 10) -> failure is reopened_next_round.
    f_t1 = _base_fact(notice_type="tender", title="某工程招标公告", budget="900000")
    f_fail = _base_fact(notice_type="failure", title="某工程废标公告")
    f_aw2 = _base_fact(
        notice_type="award",
        title="某工程二次中标公告",
        award_amount="880000",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "乙建设有限公司"},
                "price": {"value": "880000", "currency": "CNY"},
            }],
        }],
    )
    res2 = resolve_cluster_line_activity([
        *_with_pub(
            extract_award_lines(f_t1, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_r2"),
            datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
        ),
        *_with_pub(
            extract_award_lines(f_fail, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_r2"),
            datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc),
        ),
        *_with_pub(
            extract_award_lines(f_aw2, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_r2"),
            datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
        ),
    ])
    by_nt2 = {r["notice_type"]: r for r in res2}
    assert by_nt2["award"]["is_project_active"] is True
    assert by_nt2["failure"]["is_stage_active"] is True
    assert by_nt2["failure"]["is_project_active"] is False
    assert by_nt2["failure"]["superseded_reason"] == "reopened_next_round"
    assert by_nt2["tender"]["is_project_active"] is False
    assert by_nt2["tender"]["superseded_reason"] == "terminated_or_failed"

    # 3) Round-1 amendment (Dec 1) + failure (Dec 3) + Round-2 amendment (Dec 10) -> only Round-2 amendment is stage_active in 'other'.
    f_amd1 = _base_fact(notice_type="amendment", title="某工程更正公告")
    f_fail3 = _base_fact(notice_type="failure", title="某工程废标公告")
    f_amd2 = _base_fact(notice_type="amendment", title="某工程二次更正公告")
    res3 = resolve_cluster_line_activity([
        *_with_pub(
            extract_award_lines(f_amd1, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_r3"),
            datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
        ),
        *_with_pub(
            extract_award_lines(f_fail3, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_r3"),
            datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc),
        ),
        *_with_pub(
            extract_award_lines(f_amd2, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_r3"),
            datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
        ),
    ])
    by_fid3 = {r["fact_id"]: r for r in res3}
    assert by_fid3[f_amd1["id"]]["is_stage_active"] is False
    assert by_fid3[f_fail3["id"]]["is_stage_active"] is False
    assert by_fid3[f_fail3["id"]]["superseded_reason"] == "reopened_next_round"
    assert by_fid3[f_amd2["id"]]["is_stage_active"] is True
    assert by_fid3[f_amd2["id"]]["is_project_active"] is True
    assert len({r["fact_id"] for r in res3 if r["stage"] == "other" and r["is_stage_active"]}) == 1

    # 4) Round-1 amendment (Dec 1) + failure (Dec 3) + Round-2 tender (Dec 10, no Round-2 'other') -> failure keeps stage_active, Round-1 amendment deactivated.
    f_t2 = _base_fact(notice_type="tender", title="某工程二次招标公告", budget="900000")
    res4 = resolve_cluster_line_activity([
        *_with_pub(
            extract_award_lines(f_amd1, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_r4"),
            datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
        ),
        *_with_pub(
            extract_award_lines(f_fail3, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_r4"),
            datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc),
        ),
        *_with_pub(
            extract_award_lines(f_t2, source_id="zhejiang-ggzy", cluster_id="pcl_ws1_r4"),
            datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
        ),
    ])
    by_fid4 = {r["fact_id"]: r for r in res4}
    assert by_fid4[f_amd1["id"]]["is_stage_active"] is False
    assert by_fid4[f_fail3["id"]]["is_stage_active"] is True
    assert by_fid4[f_t2["id"]]["is_project_active"] is True
    assert len({r["fact_id"] for r in res4 if r["stage"] == "other" and r["is_stage_active"]}) == 1


def test_ws_r32_3_lifecycle_rebid_lot_overlap_and_sku_cartesian():
    from miaoqia.domain_intelligence.application.projects import _pick_project_award_amount
    from miaoqia.domain_intelligence.domain.award_item_quotes import extract_body_item_quotes

    same_day = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    # 1) Same-day rebid tie-break: failure (Round-1) + 重新采购 (Round-2) on same date -> Round-2 wins
    f_fail = _base_fact(notice_type="failure", title="某设备采购项目流标公告")
    f_r2 = _base_fact(notice_type="tender", title="某设备采购项目重新采购公告", budget="500000")
    l_fail = [{**r, "published_at": same_day, "observed_at": same_day, "title": f_fail["title"]["value"]} for r in extract_award_lines(f_fail, source_id="zhejiang-ggzy", cluster_id="pcl_sd_r2")]
    l_r2 = [{**r, "published_at": same_day, "observed_at": same_day, "title": f_r2["title"]["value"]} for r in extract_award_lines(f_r2, source_id="zhejiang-ggzy", cluster_id="pcl_sd_r2")]
    res_r2 = resolve_cluster_line_activity([*l_fail, *l_r2])
    by_f = {r["fact_id"]: r for r in res_r2}
    assert by_f[f_r2["id"]]["is_project_active"] is True
    assert by_f[f_fail["id"]]["is_project_active"] is False
    assert by_f[f_fail["id"]]["superseded_reason"] == "reopened_next_round"

    # 2) Same-day untagged fallback-'1' failure must NOT kill explicit 01包 award
    ev_w = ids.new("ev")
    f_aw1 = _base_fact(
        notice_type="award",
        title="某设备采购项目01包中标结果公告",
        lots=[{
            "lot_key": "1",
            "name": {"value": "第1包", "prov": {"evidence_ref": ev_w}},
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "甲公司", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "300000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    l_aw1 = [{**r, "published_at": same_day, "observed_at": same_day, "title": f_aw1["title"]["value"]} for r in extract_award_lines(f_aw1, source_id="zhejiang-ggzy", cluster_id="pcl_sd_lot1")]
    l_untag = [{**r, "published_at": same_day, "observed_at": same_day, "title": "某设备采购项目废标公告"} for r in extract_award_lines(f_fail, source_id="zhejiang-ggzy", cluster_id="pcl_sd_lot1")]
    res_lot1 = {r["fact_id"]: r for r in resolve_cluster_line_activity([*l_aw1, *l_untag])}
    assert res_lot1[f_aw1["id"]]["is_project_active"] is True

    # 3) _pick_project_award_amount ignores lot='all' only when it duplicates named priced lot(s)
    _prov = {"evidence_ref": ev_w, "method": "rule", "confidence": 0.9, "extractor": "test@1"}
    aw_sum = _pick_project_award_amount([], [
        {"lot_key": "1", "award_amount": {"value": "100000", "currency": "CNY", "prov": _prov}},
        {"lot_key": "all", "award_amount": {"value": "100000", "currency": "CNY", "prov": _prov}},
    ])
    assert aw_sum is not None and aw_sum["value"] == "100000"

    # 3b) distinct non-overlapping winners with coincidentally close sums keep full sum
    aw_distinct = _pick_project_award_amount([], [
        {
            "lot_key": "1",
            "award_amount": {"value": "14793582.28", "currency": "CNY", "prov": _prov},
            "winners": [{"bidder": {"name_raw": "盐城市泽松建设有限公司"}, "is_winner": True}],
        },
        {
            "lot_key": "all",
            "award_amount": {"value": "14787270.9", "currency": "CNY", "prov": _prov},
            "winners": [
                {"bidder": {"name_raw": "江苏悦道建设工程有限公司"}, "is_winner": True},
                {"bidder": {"name_raw": "安徽协和建设工程有限公司"}, "is_winner": True},
            ],
        },
    ])
    assert aw_distinct is not None and aw_distinct["value"] == "29580853.18"

    # 3c) genuine multi-lot remaining awards in lot='all' keep full sum
    aw_multi = _pick_project_award_amount([], [
        {"lot_key": "1", "award_amount": {"value": "100000", "currency": "CNY", "prov": _prov}},
        {"lot_key": "all", "award_amount": {"value": "300000", "currency": "CNY", "prov": _prov}},
    ])
    assert aw_multi is not None and aw_multi["value"] == "400000"

    # 3d) overlapping winner duplicate between lot='1' and lot='all' deduplicates
    aw_dup = _pick_project_award_amount([], [
        {
            "lot_key": "1",
            "award_amount": {"value": "100000", "currency": "CNY", "prov": _prov},
            "winners": [{"bidder": {"name_raw": "甲公司"}, "is_winner": True}],
        },
        {
            "lot_key": "all",
            "award_amount": {"value": "100000", "currency": "CNY", "prov": _prov},
            "winners": [{"bidder": {"name_raw": "甲公司"}, "is_winner": True}],
        },
    ])
    assert aw_dup is not None and aw_dup["value"] == "100000"

    # 4) Cartesian SKU clone across lots deduplicated within a single award notice
    shared_item = {
        "name": {"value": "彩超机", "prov": {"evidence_ref": ev_w}},
        "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev_w}},
        "model": {"value": "Resona 7", "prov": {"evidence_ref": ev_w}},
        "quantity": 1,
        "unit_price": {"value": "800000", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
    }
    f_cart = _base_fact(
        notice_type="award",
        title="某医院彩超采购中标公告",
        lots=[
            {"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲公司", "prov": {"evidence_ref": ev_w}}, "awarded_items": [shared_item]}]},
            {"lot_key": "2", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲公司", "prov": {"evidence_ref": ev_w}}, "awarded_items": [shared_item]}]},
        ],
    )
    qrows = extract_body_item_quotes(f_cart, fact_version=1, source_id="zhejiang-ggzy", cluster_id="pcl_cart", snapshot_ref="snp_" + "0"*26, revision_ref="exr_" + "0"*26)
    assert len(qrows) == 1

    # 5) ending.lot_keys emitted by termination/failure fallback
    f_term_lots = _base_fact(notice_type="failure", title="某项目部分包件流标公告")
    f_term_lots["ending"] = {"ending_type": "failed_bid", "lot_keys": ["2", "4"]}
    t_rows = extract_award_lines(f_term_lots, source_id="zhejiang-ggzy", cluster_id="pcl_tl")
    assert sorted(r["lot_key_norm"] for r in t_rows) == ["2", "4"]

    # 6) Disqualified candidate skipped in award_lines extraction
    f_disq = _base_fact(
        notice_type="candidate",
        title="某项目候选人公示",
        lots=[{
            "lot_key": "1",
            "bid_results": [
                {"stage": "candidate", "rank": 1, "is_disqualified": True, "bidder": {"name_raw": "废标公司", "prov": {"evidence_ref": ev_w}}},
                {"stage": "candidate", "rank": 2, "bidder": {"name_raw": "合格公司", "prov": {"evidence_ref": ev_w}}},
            ],
        }],
    )
    c_rows = extract_award_lines(f_disq, source_id="zhejiang-ggzy", cluster_id="pcl_disq")
    assert [r["winner_name"] for r in c_rows] == ["合格公司"]


def test_pre_r32_same_day_other_lot_rebid_and_candidate_amendment():
    from miaoqia.domain_intelligence.application.projects import _collect_group_project_lots
    from miaoqia.domain_intelligence.domain.lifecycle import split_active_round_for

    ev_w = ids.new("ev")
    day1 = datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
    day2 = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)

    # 1A) Same-day untagged failure + lot 1 award + later (二次)02包 tender:
    #     lot 1 award stays active & awarded; failure suppressed; lot 2 stays open in same round.
    f_fail = _base_fact(notice_type="failure", title="某公园保安服务废标公告")
    f_aw1 = _base_fact(
        notice_type="award",
        title="某公园保安服务公开招标中标公告",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "兴保特卫保安有限公司", "prov": {"evidence_ref": ev_w}},
                "price": {"value": "1437230", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
            }],
        }],
    )
    f_r2_l2 = _base_fact(
        notice_type="tender",
        title="某公园保安服务(二次)02包公开招标公告",
        lots=[{"lot_key": "2", "name": {"value": "02包", "prov": {"evidence_ref": ev_w}}}],
    )
    rows = (
        [{**r, "published_at": day1, "observed_at": day1, "title": f_fail["title"]["value"]} for r in extract_award_lines(f_fail, source_id="hebei-ccgp", cluster_id="pcl_hb")]
        + [{**r, "published_at": day1, "observed_at": day1, "title": f_aw1["title"]["value"]} for r in extract_award_lines(f_aw1, source_id="hebei-ccgp", cluster_id="pcl_hb")]
        + [{**r, "published_at": day2, "observed_at": day2, "title": f_r2_l2["title"]["value"]} for r in extract_award_lines(f_r2_l2, source_id="hebei-ccgp", cluster_id="pcl_hb")]
    )
    resolved = {r["fact_id"]: r for r in resolve_cluster_line_activity(rows)}
    assert resolved[f_aw1["id"]]["is_project_active"] is True
    assert resolved[f_fail["id"]]["is_project_active"] is False
    assert resolved[f_fail["id"]]["superseded_reason"] == "other_lot_rebid_or_untagged_same_day"

    _, active_round = split_active_round_for(
        [
            {**f_fail, "published_at": day1.isoformat(), "observed_at": day1.isoformat()},
            {**f_aw1, "published_at": day1.isoformat(), "observed_at": day1.isoformat()},
            {**f_r2_l2, "published_at": day2.isoformat(), "observed_at": day2.isoformat()},
        ],
        extract_lot_disc=lambda m: "lot:2" if "02包" in (m.get("title") or {}).get("value", "") else None,
    )
    assert any(m["id"] == f_aw1["id"] for m in active_round)
    assert any(m["id"] == f_r2_l2["id"] for m in active_round)

    # 1B) Schema-valid candidate amendment supersedes stale candidate list & drops disqualified bidder
    f_cand = _base_fact(
        notice_type="candidate",
        title="某技改工程中标候选人公示",
        lots=[{
            "lot_key": "1",
            "name": {"value": "技改工程施工标段", "prov": {"evidence_ref": ev_w}},
            "bid_results": [
                {
                    "stage": "candidate",
                    "rank": 1,
                    "bidder": {"name_raw": "广西建港建设集团有限公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "11226643.67", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "price_kind": "total",
                    "price_kind_prov": {"evidence_ref": ev_w},
                },
                {"stage": "candidate", "rank": 2, "bidder": {"name_raw": "广西柳地建设有限公司", "prov": {"evidence_ref": ev_w}}},
                {"stage": "candidate", "rank": 3, "bidder": {"name_raw": "广西瑞宏建设集团有限公司", "prov": {"evidence_ref": ev_w}}},
            ],
        }],
    )
    f_amd = _base_fact(
        notice_type="amendment",
        title="某技改工程中标候选人更正公告",
        lots=[{
            "lot_key": "1",
            "bid_results": [
                {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "广西建港建设集团有限公司", "prov": {"evidence_ref": ev_w}}},
                {"stage": "candidate", "rank": 2, "bidder": {"name_raw": "广西瑞宏建设集团有限公司", "prov": {"evidence_ref": ev_w}}},
                {
                    "stage": "candidate",
                    "rank": 3,
                    "bidder": {"name_raw": "广西市政工程集团有限公司", "prov": {"evidence_ref": ev_w}},
                    "price": {"value": "11199172.22", "currency": "CNY", "prov": {"evidence_ref": ev_w}},
                    "price_kind": "total",
                    "price_kind_prov": {"evidence_ref": ev_w},
                },
            ],
        }],
    )
    f_amd["amendment"] = {
        "changes": [
            {
                "id": ids.new("amd"),
                "field_path": "/lots/0/bid_results",
                "before": {
                    "bidder": {"name_raw": "广西柳地建设有限公司", "prov": {"evidence_ref": ev_w}},
                    "status": "disqualified",
                },
                "prov": {"evidence_ref": ev_w},
            }
        ],
    }
    c_rows = (
        [{**r, "published_at": day1, "observed_at": day1, "title": f_cand["title"]["value"]} for r in extract_award_lines(f_cand, source_id="guangxi-ggzy", cluster_id="pcl_lz")]
        + [{**r, "published_at": day2, "observed_at": day2, "title": f_amd["title"]["value"]} for r in extract_award_lines(f_amd, source_id="guangxi-ggzy", cluster_id="pcl_lz")]
    )
    c_res = resolve_cluster_line_activity(c_rows)
    active_cands = {r["winner_name"] for r in c_res if r["is_project_active"]}
    assert active_cands == {"广西建港建设集团有限公司", "广西市政工程集团有限公司", "广西瑞宏建设集团有限公司"}
    assert all(r["winner_name"] != "广西柳地建设有限公司" for r in c_res if r["is_project_active"])

    lots_out, _, _ = _collect_group_project_lots(
        [
            {**f_cand, "published_at": day1.isoformat(), "observed_at": day1.isoformat()},
            {**f_amd, "published_at": day2.isoformat(), "observed_at": day2.isoformat()},
        ],
        "pp_test_lz",
        0,
    )
    assert lots_out
    lot_cands = lots_out[0].get("candidates") or []
    by_name = {c["bidder"]["name_raw"]: c for c in lot_cands}
    assert "广西柳地建设有限公司" not in by_name
    assert set(by_name) == {"广西建港建设集团有限公司", "广西瑞宏建设集团有限公司", "广西市政工程集团有限公司"}
    assert by_name["广西建港建设集团有限公司"]["rank"] == 1
    assert by_name["广西建港建设集团有限公司"]["price"]["value"] == "11226643.67"
    assert by_name["广西瑞宏建设集团有限公司"]["rank"] == 2
    assert by_name["广西市政工程集团有限公司"]["rank"] == 3
    assert by_name["广西市政工程集团有限公司"]["price"]["value"] == "11199172.22"

    # 1C) Exact pp_01M9HGP... scenario: failure with non-empty lot.name precedes same-day lot-1 award + later 02包 rebid
    from miaoqia.domain_intelligence.domain.lifecycle import compute_project_stage, derive_lot_status, split_active_round

    f_fail_named = _base_fact(
        notice_type="failure",
        title="石家庄市中央绿色体育公园2027年保安社会化服务废标公告",
        lots=[{"lot_key": "1", "name": {"value": "石家庄市中央绿色体育公园2027年保安社会化服务", "prov": {"evidence_ref": ev_w}}}],
    )
    hgp_members = [
        {**f_fail_named, "published_at": day1.isoformat(), "observed_at": day1.isoformat()},
        {**f_aw1, "published_at": day1.isoformat(), "observed_at": day1.isoformat()},
        {**f_r2_l2, "published_at": day2.isoformat(), "observed_at": day2.isoformat()},
    ]
    hgp_lots, _, _ = _collect_group_project_lots(hgp_members, "pp_test_hgp", 0)
    hgp_by_key = {str(l["lot_key"]): l for l in hgp_lots}
    assert hgp_by_key["1"]["status"] == "awarded"
    assert hgp_by_key["1"]["winners"][0]["bidder"]["name_raw"] == "兴保特卫保安有限公司"
    assert hgp_by_key["2"]["status"] == "open"
    assert compute_project_stage(hgp_members, merged_lots=hgp_lots) == "awarded"

    # Order-independent check: post-split_active_round [f_aw1, f_r2_l2] (award visited before lot 2 tender)
    hgp_rmem = [
        {**f_aw1, "published_at": day1.isoformat(), "observed_at": day1.isoformat()},
        {**f_r2_l2, "published_at": day2.isoformat(), "observed_at": day2.isoformat()},
    ]
    hgp_rmem_lots, _, _ = _collect_group_project_lots(hgp_rmem, "pp_test_hgp_ord", 1)
    hgp_rmem_by_key = {str(l["lot_key"]): l for l in hgp_rmem_lots}
    assert hgp_rmem_by_key["1"]["status"] == "awarded"
    assert hgp_rmem_by_key["1"]["winners"][0]["bidder"]["name_raw"] == "兴保特卫保安有限公司"
    assert hgp_rmem_by_key["2"]["status"] == "open"
    assert compute_project_stage(hgp_rmem, merged_lots=hgp_rmem_lots) == "awarded"

    # 1D) Exact pp_01M9EVW... scenario: undated failure + later undated （二次） tender
    obs1 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
    obs2 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    f_evw_fail = _base_fact(notice_type="failure", title="某单位软硬件维保项目终止公告")
    f_evw_r2 = _base_fact(notice_type="tender", title="某单位软硬件维保项目（二次）竞争性磋商公告")
    f_evw_fail.pop("published_at", None)
    f_evw_r2.pop("published_at", None)
    evw_members = [
        {**f_evw_fail, "observed_at": obs1.isoformat()},
        {**f_evw_r2, "observed_at": obs2.isoformat()},
    ]
    _, evw_active = split_active_round(evw_members)
    assert [m["id"] for m in evw_active] == [f_evw_r2["id"]]
    assert derive_lot_status(evw_members, {"ending_type": "failed_bid"}) == "open"
    assert compute_project_stage(evw_members) == "announced"

    # 1E) Exact pp_01M9CXQ... scenario: same-day failure + same-day （二次） tender
    f_cxq_fail = _base_fact(notice_type="failure", title="某政府机关食堂服务项目废标公告")
    f_cxq_r2 = _base_fact(notice_type="tender", title="某政府机关食堂服务项目（二次）公开招标公告")
    cxq_members = [
        {**f_cxq_fail, "published_at": day1.isoformat(), "observed_at": obs1.isoformat()},
        {**f_cxq_r2, "published_at": day1.isoformat(), "observed_at": obs2.isoformat()},
    ]
    assert derive_lot_status(cxq_members, {"ending_type": "failed_bid"}) == "open"
    assert compute_project_stage(cxq_members) == "announced"


def test_prer33_post_award_failure_and_post_termination_award_reopen():
    from datetime import datetime, timezone
    from miaoqia.domain_intelligence.domain.lifecycle import compute_project_stage, split_active_round

    d_t1 = datetime(2026, 11, 16, 0, 0, tzinfo=timezone.utc)
    d_f1 = datetime(2026, 11, 16, 17, 27, tzinfo=timezone.utc)
    m_aw = {
        **_base_fact(notice_type="award", title="某太阳能提灌站项目管网延伸工程（施工一个标段）"),
        "published_at": d_t1.isoformat(),
        "observed_at": d_t1.isoformat(),
    }
    m_fail = {
        **_base_fact(notice_type="failure", title="某太阳能提灌站项目管网延伸工程（施工一个标段）"),
        "published_at": d_f1.isoformat(),
        "observed_at": d_f1.isoformat(),
    }
    assert compute_project_stage([m_aw, m_fail]) == "failed"

    d_term = datetime(2026, 11, 27, 9, 46, tzinfo=timezone.utc)
    d_aw2 = datetime(2026, 12, 21, 4, 53, tzinfo=timezone.utc)
    m_term = {
        **_base_fact(notice_type="termination", title="某单位数字消防服务平台（二期）终止公告"),
        "published_at": d_term.isoformat(),
        "observed_at": d_term.isoformat(),
    }
    m_aw2 = {
        **_base_fact(notice_type="award", title="宁波国咨工程造价咨询有限公司关于某单位数字消防服务平台（二期）中标(成交)结果公告"),
        "published_at": d_aw2.isoformat(),
        "observed_at": d_aw2.isoformat(),
    }
    _, round_active = split_active_round([m_term, m_aw2])
    assert [m["id"] for m in round_active] == [m_aw2["id"]]
    assert compute_project_stage([m_term, m_aw2]) == "awarded"

    # Same-day rebid termination must NOT be overridden by same-day rebid tender when t_end_is_rebid=True
    d_same = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    m_t_r2 = {
        **_base_fact(notice_type="tender", title="某项目（二次）公开招标公告"),
        "published_at": d_same.isoformat(),
        "observed_at": d_same.isoformat(),
    }
    m_term_r2 = {
        **_base_fact(notice_type="termination", title="某项目（二次）终止公告"),
        "published_at": d_same.isoformat(),
        "observed_at": d_same.isoformat(),
    }
    assert compute_project_stage([m_t_r2, m_term_r2]) == "terminated"


def test_prer33_explicit_lot_total_beats_partial_item_sum_and_mirror_award_dedup():
    # 1) Explicit br_price=886,000 must NOT be overwritten by partial representative items_sum=794,850 (ratio 0.897)
    fact_partial = {
        "id": "ntc_partial_lot",
        "version": 1,
        "notice_type": "award",
        "published_at": {"value": "2026-12-01T02:00:00Z"},
        "observed_at": "2026-12-01T02:10:00Z",
        "recorded_at": "2026-12-01T02:10:00Z",
        "title": {"value": "某采购项目中标公告"},
        "lots": [
            {
                "lot_key": "2",
                "name": {"value": "第二包"},
                "bid_results": [
                    {
                        "is_winner": True,
                        "bidder": {"name_raw": "郑州潼之峻商贸有限公司"},
                        "price": {"value": "886000", "currency": "CNY"},
                        "price_kind": "total",
                        "awarded_items": [
                            {"name": {"value": "设备A"}, "total_price": {"value": "447850", "currency": "CNY"}},
                            {"name": {"value": "设备B"}, "total_price": {"value": "347000", "currency": "CNY"}},
                        ],
                    }
                ],
            }
        ],
    }
    rows_p = extract_award_lines(fact_partial, source_id="henan-government-procurement-home", cluster_id="pcl_p")
    assert len(rows_p) == 1
    assert rows_p[0]["effective_amount_cny"] == Decimal("886000.00")
    assert rows_p[0]["allocation_method"] == "lot_total"

    # 2) Pass A: Cross-lot_key_norm identical multi-row mirror across distinct fact_ids -> exact 1x
    common_brs = [
        {"is_winner": True, "bidder": {"name_raw": "南京博森科技有限公司"}, "price": {"value": "694965", "currency": "CNY"}, "price_kind": "total"},
        {"is_winner": True, "bidder": {"name_raw": "南京博森科技有限公司"}, "price": {"value": "394530", "currency": "CNY"}, "price_kind": "total"},
    ]
    fa = {
        "id": "ntc_mir_a", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-01T02:00:00Z"},
        "observed_at": "2026-12-01T02:10:00Z", "recorded_at": "2026-12-01T02:10:00Z",
        "title": {"value": "JSZC项目采购包1中标公告"},
        "lots": [{"lot_key": "1", "name": {"value": "采购包1"}, "bid_results": common_brs}],
    }
    fb = {
        "id": "ntc_mir_b", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-01T02:05:00Z"},
        "observed_at": "2026-12-01T02:15:00Z", "recorded_at": "2026-12-01T02:15:00Z",
        "title": {"value": "JSZC项目采购包2中标公告"},
        "lots": [{"lot_key": "2", "name": {"value": "采购包2"}, "bid_results": common_brs}],
    }
    raw_mir = (
        extract_award_lines(fa, source_id="nanjing-ggzy", cluster_id="pcl_mir")
        + extract_award_lines(fb, source_id="nanjing-ggzy", cluster_id="pcl_mir")
    )
    res_mir = resolve_cluster_line_activity(raw_mir)
    act_mir = [r for r in res_mir if r["is_stage_active"]]
    assert len(act_mir) == 2
    assert sum(r["effective_amount_cny"] for r in act_mir) == Decimal("1089495.00")

    # 3) Pass B: Collapsed summary '1' overlapping >=2 explicit lot winners preserves unique Lot-1 row
    f_sum = {
        "id": "ntc_sum", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-02T01:00:00Z"},
        "observed_at": "2026-12-02T01:10:00Z", "recorded_at": "2026-12-02T01:10:00Z",
        "title": {"value": "某多包项目中标公告"},
        "lots": [{"lot_key": "1", "bid_results": [
            {"is_winner": True, "bidder": {"name_raw": "唯一包1公司"}, "price": {"value": "989600", "currency": "CNY"}, "price_kind": "total"},
            {"is_winner": True, "bidder": {"name_raw": "广西桂测科技有限公司"}, "price": {"value": "958400", "currency": "CNY"}, "price_kind": "total"},
            {"is_winner": True, "bidder": {"name_raw": "广西数字校园科技有限公司"}, "price": {"value": "646000", "currency": "CNY"}, "price_kind": "total"},
        ]}],
    }
    f_exp = {
        "id": "ntc_exp", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-02T02:00:00Z"},
        "observed_at": "2026-12-02T02:10:00Z", "recorded_at": "2026-12-02T02:10:00Z",
        "title": {"value": "某多包项目各分包中标公告"},
        "lots": [
            {"lot_key": "2", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "广西桂测科技有限公司"}, "price": {"value": "958400", "currency": "CNY"}, "price_kind": "total"}]},
            {"lot_key": "3", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "广西数字校园科技有限公司"}, "price": {"value": "646000", "currency": "CNY"}, "price_kind": "total"}]},
        ],
    }
    raw_cb = (
        extract_award_lines(f_sum, source_id="national-public-resources", cluster_id="pcl_cb")
        + extract_award_lines(f_exp, source_id="guangxi-ggzy", cluster_id="pcl_cb")
    )
    res_cb = resolve_cluster_line_activity(raw_cb)
    act_cb = [r for r in res_cb if r["is_stage_active"]]
    assert sorted((r["winner_name"], r["effective_amount_cny"]) for r in act_cb) == sorted([
        ("唯一包1公司", Decimal("989600.00")),
        ("广西桂测科技有限公司", Decimal("958400.00")),
        ("广西数字校园科技有限公司", Decimal("646000.00")),
    ])


def test_batch5_award_lines_parity_guards():
    # 1) Same-day award (A包) + failure (B包) preserves award active
    f_aw_a = {
        "id": "ntc_b5_aw_a", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-14T00:00:00Z"}, "observed_at": "2026-12-14T08:00:00Z", "recorded_at": "2026-12-14T08:00:00Z",
        "title": {"value": "某教学资源采购项目A包中标公告"},
        "lots": [{"lot_key": "1", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "甲科技有限公司"}, "price": {"value": "500000", "currency": "CNY"}, "price_kind": "total"}]}],
    }
    f_fl_b = {
        "id": "ntc_b5_fl_b", "version": 1, "notice_type": "failure",
        "published_at": {"value": "2026-12-14T00:00:00Z"}, "observed_at": "2026-12-14T09:00:00Z", "recorded_at": "2026-12-14T09:00:00Z",
        "title": {"value": "某教学资源采购项目B包废标公告"},
        "lots": [{"lot_key": "1"}],
    }
    rows_sd = resolve_cluster_line_activity(
        extract_award_lines(f_aw_a, source_id="s1", cluster_id="pcl_sd")
        + extract_award_lines(f_fl_b, source_id="s1", cluster_id="pcl_sd")
    )
    assert any(r["stage"] == "award" and r["is_project_active"] for r in rows_sd)

    # 2) Cross-lot single-lot tender ('不划分') + strictly later failure ('1') supersedes tender
    f_td_np = {
        "id": "ntc_b5_td_np", "version": 1, "notice_type": "tender",
        "published_at": {"value": "2026-11-24T00:00:00Z"}, "observed_at": "2026-11-24T08:00:00Z", "recorded_at": "2026-11-24T08:00:00Z",
        "title": {"value": "某保护修复服务项目公开询比公告"},
        "lots": [{"lot_key": "不划分"}],
    }
    f_fl_1 = {
        "id": "ntc_b5_fl_1", "version": 1, "notice_type": "failure",
        "published_at": {"value": "2026-12-03T00:00:00Z"}, "observed_at": "2026-12-03T08:00:00Z", "recorded_at": "2026-12-03T08:00:00Z",
        "title": {"value": "某保护修复服务项目终止公告"},
        "lots": [{"lot_key": "1"}],
    }
    rows_xl = resolve_cluster_line_activity(
        extract_award_lines(f_td_np, source_id="s1", cluster_id="pcl_xl")
        + extract_award_lines(f_fl_1, source_id="s1", cluster_id="pcl_xl")
    )
    assert all(not r["is_project_active"] for r in rows_xl if r["stage"] == "tender")
    assert any(r["notice_type"] == "failure" and r["is_project_active"] for r in rows_xl)

    # 3) Round-1 award (3 winners) -> failure -> Round-2 award (1 winner) keeps Round-2 active
    f_r1_aw = {
        "id": "ntc_b5_r1_aw", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-09-23T00:00:00Z"}, "observed_at": "2026-09-23T08:00:00Z", "recorded_at": "2026-09-23T08:00:00Z",
        "title": {"value": "某医院设备采购中标公告"},
        "lots": [{"lot_key": "1", "bid_results": [
            {"is_winner": True, "bidder": {"name_raw": "甲公司"}, "price": {"value": "100000", "currency": "CNY"}, "price_kind": "total"},
            {"is_winner": True, "bidder": {"name_raw": "乙公司"}, "price": {"value": "200000", "currency": "CNY"}, "price_kind": "total"},
            {"is_winner": True, "bidder": {"name_raw": "丙公司"}, "price": {"value": "300000", "currency": "CNY"}, "price_kind": "total"},
        ]}],
    }
    f_r1_fl = {
        "id": "ntc_b5_r1_fl", "version": 1, "notice_type": "failure",
        "published_at": {"value": "2026-11-12T00:00:00Z"}, "observed_at": "2026-11-12T08:00:00Z", "recorded_at": "2026-11-12T08:00:00Z",
        "title": {"value": "某医院设备采购废标公告"},
        "lots": [{"lot_key": "1"}],
    }
    f_r2_aw = {
        "id": "ntc_b5_r2_aw", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-07T00:00:00Z"}, "observed_at": "2026-12-07T08:00:00Z", "recorded_at": "2026-12-07T08:00:00Z",
        "title": {"value": "某医院设备采购中标公告"},
        "lots": [{"lot_key": "1", "bid_results": [
            {"is_winner": True, "bidder": {"name_raw": "丁公司"}, "price": {"value": "150000", "currency": "CNY"}, "price_kind": "total"},
        ]}],
    }
    rows_r2 = resolve_cluster_line_activity(
        extract_award_lines(f_r1_aw, source_id="s1", cluster_id="pcl_r2")
        + extract_award_lines(f_r1_fl, source_id="s1", cluster_id="pcl_r2")
        + extract_award_lines(f_r2_aw, source_id="s1", cluster_id="pcl_r2")
    )
    act_r2 = [r for r in rows_r2 if r["is_project_active"]]
    assert [(r["fact_id"], r["winner_name"]) for r in act_r2] == [("ntc_b5_r2_aw", "丁公司")]

    # 4) 中标结果更正公告 (notice_type='amendment') maps to stage='award'
    f_res_am = {
        "id": "ntc_b5_res_am", "version": 1, "notice_type": "amendment",
        "published_at": {"value": "2026-12-03T00:00:00Z"}, "observed_at": "2026-12-03T08:00:00Z", "recorded_at": "2026-12-03T08:00:00Z",
        "title": {"value": "裕安区平桥乡生活垃圾分类设备采购及安装项目中标结果更正公告"},
        "lots": [{"lot_key": "1", "bid_results": [{"stage": "candidate", "is_winner": True, "bidder": {"name_raw": "戊公司"}, "price": {"value": "800000", "currency": "CNY"}, "price_kind": "total"}]}],
    }
    rows_am = extract_award_lines(f_res_am, source_id="s1", cluster_id="pcl_am")
    assert rows_am and rows_am[0]["stage"] == "award"


def test_batch6_real_lot1_preservation_and_content_dup_newer_round():
    # 1) Multi-lot notice (lots 1..4) beats collapsed summary mirror (lot 1) -> Lot 1 preserved (2717444)
    f_multi = {
        "id": "ntc_b6_multi", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-10T00:00:00Z"}, "observed_at": "2026-12-10T08:00:00Z", "recorded_at": "2026-12-10T08:00:00Z",
        "title": {"value": "某物业管理项目中标公告"},
        "lots": [
            {"lot_key": "1", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "北京捷盛物业管理有限责任公司"}, "price": {"value": "1658790", "currency": "CNY"}, "price_kind": "total"}]},
            {"lot_key": "2", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "北京弘欣鼎盛物业管理有限责任公司"}, "price": {"value": "435600", "currency": "CNY"}, "price_kind": "total"}]},
            {"lot_key": "3", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "北京京棉纺织集团有限责任公司"}, "price": {"value": "458620", "currency": "CNY"}, "price_kind": "total"}]},
            {"lot_key": "4", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "北京捷盛物业管理有限责任公司"}, "price": {"value": "164434", "currency": "CNY"}, "price_kind": "total"}]},
        ],
    }
    f_mirror = {
        "id": "ntc_b6_mir", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-11T00:00:00Z"}, "observed_at": "2026-12-11T08:00:00Z", "recorded_at": "2026-12-11T08:00:00Z",
        "title": {"value": "某物业管理项目中标公告"},
        "lots": [{"lot_key": "1", "bid_results": [
            {"is_winner": True, "bidder": {"name_raw": "北京捷盛物业管理有限责任公司"}, "price": {"value": "1658790", "currency": "CNY"}, "price_kind": "total"},
            {"is_winner": True, "bidder": {"name_raw": "北京弘欣鼎盛物业管理有限责任公司"}, "price": {"value": "435600", "currency": "CNY"}, "price_kind": "total"},
            {"is_winner": True, "bidder": {"name_raw": "北京京棉纺织集团有限责任公司"}, "price": {"value": "458620", "currency": "CNY"}, "price_kind": "total"},
        ]}],
    }
    rows_ml = resolve_cluster_line_activity(
        extract_award_lines(f_multi, source_id="beijing-ggzy", cluster_id="pcl_b6_ml")
        + extract_award_lines(f_mirror, source_id="national-public-resources", cluster_id="pcl_b6_ml")
    )
    act_ml = [r for r in rows_ml if r["is_project_active"]]
    assert len(act_ml) == 4
    assert sum(r["pro_rata_amount_cny"] for r in act_ml) == Decimal("2717444.00")

    # 2) Explicit Lot-1 title ('采购包1', 2280000) alongside Lot 2 (995000, same winner) + Lot 3 (1080000) -> 4355000
    f_l1 = {
        "id": "ntc_b6_l1", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-10T00:00:00Z"}, "observed_at": "2026-12-10T08:00:00Z", "recorded_at": "2026-12-10T08:00:00Z",
        "title": {"value": "某医疗设备项目中标公告采购包1"},
        "lots": [{"lot_key": "1", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "南京悦迈医疗科技有限公司"}, "price": {"value": "2280000", "currency": "CNY"}, "price_kind": "total"}]}],
    }
    f_l2 = {
        "id": "ntc_b6_l2", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-10T01:00:00Z"}, "observed_at": "2026-12-10T08:00:00Z", "recorded_at": "2026-12-10T08:00:00Z",
        "title": {"value": "某医疗设备项目中标公告采购包2"},
        "lots": [{"lot_key": "2", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "南京悦迈医疗科技有限公司"}, "price": {"value": "995000", "currency": "CNY"}, "price_kind": "total"}]}],
    }
    f_l3 = {
        "id": "ntc_b6_l3", "version": 1, "notice_type": "award",
        "published_at": {"value": "2026-12-10T02:00:00Z"}, "observed_at": "2026-12-10T08:00:00Z", "recorded_at": "2026-12-10T08:00:00Z",
        "title": {"value": "某医疗设备项目中标公告采购包3"},
        "lots": [{"lot_key": "3", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "南京富澳电子商务有限公司"}, "price": {"value": "1080000", "currency": "CNY"}, "price_kind": "total"}]}],
    }
    rows_l1 = resolve_cluster_line_activity(
        extract_award_lines(f_l1, source_id="s1", cluster_id="pcl_b6_l1")
        + extract_award_lines(f_l2, source_id="s1", cluster_id="pcl_b6_l1")
        + extract_award_lines(f_l3, source_id="s1", cluster_id="pcl_b6_l1")
    )
    act_l1 = [r for r in rows_l1 if r["is_project_active"]]
    assert sum(r["pro_rata_amount_cny"] for r in act_l1) == Decimal("4355000.00")

    # 3) Post-termination Round-2 tender marked is_content_dup=True is promoted (pp_01M98S7F pattern)
    f_r1_t = {
        "id": "ntc_b6_r1t", "version": 1, "notice_type": "tender",
        "published_at": {"value": "2026-11-13T10:00:00Z"}, "observed_at": "2026-11-13T12:00:00Z", "recorded_at": "2026-11-13T12:00:00Z",
        "title": {"value": "服务中心辅助劳务服务项目公开招标公告"},
        "lots": [{"lot_key": "1"}],
    }
    f_r1_f = {
        "id": "ntc_b6_r1f", "version": 1, "notice_type": "failure",
        "published_at": {"value": "2026-12-04T09:00:00Z"}, "observed_at": "2026-12-04T12:00:00Z", "recorded_at": "2026-12-04T12:00:00Z",
        "title": {"value": "服务中心辅助劳务服务项目废标公告"},
        "lots": [{"lot_key": "1"}],
    }
    f_r2_t = {
        "id": "ntc_b6_r2t", "version": 1, "notice_type": "tender",
        "published_at": {"value": "2026-12-04T13:00:00Z"}, "observed_at": "2026-12-05T12:00:00Z", "recorded_at": "2026-12-05T12:00:00Z",
        "title": {"value": "服务中心辅助劳务服务项目公开招标公告"},
        "lots": [{"lot_key": "1"}],
    }
    rows_dt = resolve_cluster_line_activity(
        extract_award_lines(f_r1_t, source_id="s1", cluster_id="pcl_b6_dt", is_content_dup=False)
        + extract_award_lines(f_r1_f, source_id="s1", cluster_id="pcl_b6_dt", is_content_dup=False)
        + extract_award_lines(f_r2_t, source_id="s1", cluster_id="pcl_b6_dt", is_content_dup=True)
    )
    act_dt = [r for r in rows_dt if r["is_project_active"]]
    assert [(r["fact_id"], r["stage"]) for r in act_dt] == [("ntc_b6_r2t", "tender")]
    assert act_dt[0]["is_stage_active"] is True
    assert act_dt[0]["is_content_dup"] is False

    # 4) Post-Round-2-tender failure marked is_content_dup=True is promoted (pp_01M9CWE2 pattern)
    f_c1_t = {
        "id": "ntc_b6_c1t", "version": 1, "notice_type": "tender",
        "published_at": {"value": "2026-11-18T00:00:00Z"}, "observed_at": "2026-11-18T12:00:00Z", "recorded_at": "2026-11-18T12:00:00Z",
        "title": {"value": "犬患整治项目招标公告"},
        "lots": [{"lot_key": "1"}],
    }
    f_c1_f = {
        "id": "ntc_b6_c1f", "version": 1, "notice_type": "failure",
        "published_at": {"value": "2026-12-02T00:00:00Z"}, "observed_at": "2026-12-02T12:00:00Z", "recorded_at": "2026-12-02T12:00:00Z",
        "title": {"value": "犬患整治项目废标公告"},
        "lots": [{"lot_key": "1"}],
    }
    f_c2_t = {
        "id": "ntc_b6_c2t", "version": 1, "notice_type": "tender",
        "published_at": {"value": "2026-12-04T00:00:00Z"}, "observed_at": "2026-12-04T12:00:00Z", "recorded_at": "2026-12-04T12:00:00Z",
        "title": {"value": "犬患整治项目招标公告"},
        "lots": [{"lot_key": "1"}],
    }
    f_c2_f = {
        "id": "ntc_b6_c2f", "version": 1, "notice_type": "failure",
        "published_at": {"value": "2026-12-15T00:00:00Z"}, "observed_at": "2026-12-15T12:00:00Z", "recorded_at": "2026-12-15T12:00:00Z",
        "title": {"value": "犬患整治项目废标公告"},
        "lots": [{"lot_key": "1"}],
    }
    rows_df = resolve_cluster_line_activity(
        extract_award_lines(f_c1_t, source_id="s1", cluster_id="pcl_b6_df", is_content_dup=True)
        + extract_award_lines(f_c1_f, source_id="s1", cluster_id="pcl_b6_df", is_content_dup=False)
        + extract_award_lines(f_c2_t, source_id="s1", cluster_id="pcl_b6_df", is_content_dup=False)
        + extract_award_lines(f_c2_f, source_id="s1", cluster_id="pcl_b6_df", is_content_dup=True)
    )
    act_df = [r for r in rows_df if r["is_project_active"]]
    assert [(r["fact_id"], r["notice_type"]) for r in act_df] == [("ntc_b6_c2f", "failure")]
    assert act_df[0]["is_content_dup"] is False

    # 5) Same-CST-day 第二次 rebid tender (lot '1') vs non-rebid 流标 failure (lot 'CECOM-2026-BD02') reopens (pp_01M9KB4M)
    f_kb_t = {
        "id": "ntc_b6_kb_t", "version": 1, "notice_type": "tender",
        "published_at": None, "observed_at": "2026-12-11T20:01:31Z", "recorded_at": "2026-12-11T20:01:31Z",
        "title": {"value": "多功能室桌椅采购项目（第二次）公开询比公告"},
        "lots": [{"lot_key": "1"}],
    }
    f_kb_f = {
        "id": "ntc_b6_kb_f", "version": 1, "notice_type": "failure",
        "published_at": {"value": "2026-12-09T02:52:00Z"}, "observed_at": "2026-12-09T06:41:20Z", "recorded_at": "2026-12-09T06:41:20Z",
        "title": {"value": "多功能室桌椅采购项目流标公告"},
        "lots": [{"lot_key": "CECOM-2026-BD02"}],
    }
    rows_kb = resolve_cluster_line_activity(
        [{**r, "title": f_kb_t["title"]["value"]} for r in extract_award_lines(f_kb_t, source_id="s1", cluster_id="pcl_b6_kb", portal_published_on="2026-12-09")]
        + [{**r, "title": f_kb_f["title"]["value"]} for r in extract_award_lines(f_kb_f, source_id="s1", cluster_id="pcl_b6_kb")]
    )
    act_kb = [r for r in rows_kb if r["is_project_active"]]
    assert [(r["fact_id"], r["stage"]) for r in act_kb] == [("ntc_b6_kb_t", "tender")]

    # 6) Same-day whole-project termination supersedes single-lot candidate (pp_01MAC52S);
    #    lot-scoped 005标段 failure leaves lot '1' candidate active (pp_01M9K324).
    f_52s_c = {
        "id": "ntc_b6_52sc", "version": 1, "notice_type": "candidate",
        "published_at": {"value": "2026-12-20T16:00:00Z"}, "observed_at": "2026-12-21T01:00:00Z", "recorded_at": "2026-12-21T01:00:00Z",
        "title": {"value": "南方区域电力辅助服务市场技术支持系统18项功能加装项目中标公示"},
        "lots": [{"lot_key": "申报发布相关功能加装"}],
    }
    f_52s_t = {
        "id": "ntc_b6_52st", "version": 1, "notice_type": "termination",
        "published_at": {"value": "2026-12-20T16:00:00Z"}, "observed_at": "2026-12-21T02:00:00Z", "recorded_at": "2026-12-21T02:00:00Z",
        "title": {"value": "南方区域电力辅助服务市场技术支持系统18项功能加装项目中止公告"},
        "lots": [{"lot_key": "1"}],
    }
    rows_52s = resolve_cluster_line_activity(
        [{**r, "title": f_52s_c["title"]["value"]} for r in extract_award_lines(f_52s_c, source_id="s1", cluster_id="pcl_b6_52s")]
        + [{**r, "title": f_52s_t["title"]["value"]} for r in extract_award_lines(f_52s_t, source_id="s1", cluster_id="pcl_b6_52s")]
    )
    assert [(r["fact_id"], r["notice_type"]) for r in rows_52s if r["is_project_active"]] == [("ntc_b6_52st", "termination")]
    cand_52s = [r for r in rows_52s if r["fact_id"] == "ntc_b6_52sc"][0]
    assert cand_52s["superseded_reason"] == "terminated_or_failed"

    f_k324_c = {
        "id": "ntc_b6_k324c", "version": 1, "notice_type": "candidate",
        "published_at": {"value": "2026-12-11T09:50:00Z"}, "observed_at": "2026-12-11T10:00:00Z", "recorded_at": "2026-12-11T10:00:00Z",
        "title": {"value": "财务中介机构备选库招标项目-中标候选人公示"},
        "lots": [{"lot_key": "1"}],
    }
    f_k324_f = {
        "id": "ntc_b6_k324f", "version": 1, "notice_type": "failure",
        "published_at": {"value": "2026-12-21T07:54:00Z"}, "observed_at": "2026-12-21T08:00:00Z", "recorded_at": "2026-12-21T08:00:00Z",
        "title": {"value": "财务中介机构备选库招标项目【重新招标】005标段 产权交易机构-流标公告"},
        "lots": [{"lot_key": "5"}],
    }
    rows_k324 = resolve_cluster_line_activity(
        [{**r, "title": f_k324_c["title"]["value"]} for r in extract_award_lines(f_k324_c, source_id="s1", cluster_id="pcl_b6_k324")]
        + [{**r, "title": f_k324_f["title"]["value"]} for r in extract_award_lines(f_k324_f, source_id="s1", cluster_id="pcl_b6_k324")]
    )
    assert any(r["fact_id"] == "ntc_b6_k324c" and r["is_project_active"] for r in rows_k324)


def test_recompute_cluster_award_lines_clears_promoted_content_dup_in_pg(pg_factory):
    """Real PG: Round-2 tender promoted from content_dup clears is_content_dup across award_lines, members, and canonical_keys."""
    pg = pg_factory()
    db.migrate(pg["owner"], domain_intelligence.MIGRATIONS)
    app_db = db.Database(pg["app"], pool_timeout=2)
    pp = ids.new("pp")
    pcl = ids.new("pcl")
    t1_dt = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    f1_dt = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
    t2_dt = datetime(2026, 12, 4, 13, 0, tzinfo=timezone.utc)

    f_t1 = {
        "id": ids.new("ntc"), "version": 1, "notice_type": "tender",
        "title": {"value": "服务中心辅助劳务服务项目公开招标公告"},
        "published_at": {"value": t1_dt.isoformat()},
        "observed_at": t1_dt.isoformat(), "recorded_at": t1_dt.isoformat(),
        "lots": [{"lot_key": "1"}],
    }
    f_f1 = {
        "id": ids.new("ntc"), "version": 1, "notice_type": "failure",
        "title": {"value": "服务中心辅助劳务服务项目废标公告"},
        "published_at": {"value": f1_dt.isoformat()},
        "observed_at": f1_dt.isoformat(), "recorded_at": f1_dt.isoformat(),
        "lots": [{"lot_key": "1"}],
    }
    f_t2 = {
        "id": ids.new("ntc"), "version": 1, "notice_type": "tender",
        "title": {"value": "服务中心辅助劳务服务项目公开招标公告"},
        "published_at": {"value": t2_dt.isoformat()},
        "observed_at": t2_dt.isoformat(), "recorded_at": t2_dt.isoformat(),
        "lots": [{"lot_key": "1"}],
    }

    with psycopg.connect(pg["owner"]) as c:
        c.execute(
            "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
            "VALUES (%s, 'k-r2-dup', 'services', '33', false, 3, %s)",
            (pcl, f_t1["id"]),
        )
        for skey, fobj, pub_dt, is_dup, dup_of in (
            ("r2-t1", f_t1, t1_dt, False, None),
            ("r2-f1", f_f1, f1_dt, False, None),
            ("r2-t2", f_t2, t2_dt, True, f_t1["id"]),
        ):
            fid = fobj["id"]
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', 'zhejiang-ggzy', %s, 0, 1)",
                (fid, skey),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:zhejiang-ggzy\"]'::jsonb, %s, %s)",
                (fid, json.dumps(fobj), f"sha256:{hashlib.sha256(skey.encode()).hexdigest()}", ids.new("snp"), ids.new("exr"), pub_dt, pub_dt),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, 'zhejiang-ggzy', %s, 'services', %s, %s, '某服务中心', '330100', %s, %s, %s, %s, 'notice_body', false)",
                (fid, fobj["notice_type"], fobj["title"]["value"], pp, pub_dt, pub_dt, pub_dt, pub_dt),
            )
            c.execute(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup) "
                "VALUES (%s, %s, 'zhejiang-ggzy', 0, 'exact_body', 1.0, %s)",
                (pcl, fid, is_dup),
            )
            c.execute(
                "INSERT INTO dom_notice_canonical_keys(fact_id, fact_version, source_id, source_tier, notice_type, stage_bucket, scope, province_prefix, body_sha256, body_simhash, simhash_b0, simhash_b1, simhash_b2, simhash_b3, is_content_dup, content_dup_of, effective_pub_at) "
                "VALUES (%s, 1, 'zhejiang-ggzy', 1, %s, %s, 'services', '33', %s, 1, 1, 0, 0, 0, %s, %s, %s)",
                (fid, fobj["notice_type"], "failure" if fobj["notice_type"] == "failure" else "tender", hashlib.sha256(skey.encode()).hexdigest(), is_dup, dup_of, pub_dt),
            )
        c.commit()

    try:
        with reqctx.use(reqctx.service("test")):
            with app_db.tx() as conn:
                for fobj, is_dup in ((f_t1, False), (f_f1, False), (f_t2, True)):
                    sync_award_lines_for_notice(
                        conn, fobj, source_id="zhejiang-ggzy", cluster_id=pcl, project_id=pp,
                        is_content_dup=is_dup, recompute_cluster=False,
                    )
                recompute_cluster_award_lines(conn, pcl)
                al_row = conn.execute(
                    text("SELECT is_content_dup, is_stage_active, is_project_active, superseded_reason FROM dom_award_lines WHERE fact_id = :fid"),
                    {"fid": f_t2["id"]},
                ).mappings().one()
                cm_dup = conn.execute(
                    text("SELECT is_content_dup FROM dom_project_cluster_members WHERE fact_id = :fid"),
                    {"fid": f_t2["id"]},
                ).scalar_one()
                ck_row = conn.execute(
                    text("SELECT is_content_dup, content_dup_of FROM dom_notice_canonical_keys WHERE fact_id = :fid"),
                    {"fid": f_t2["id"]},
                ).mappings().one()

        assert dict(al_row) == {
            "is_content_dup": False,
            "is_stage_active": True,
            "is_project_active": True,
            "superseded_reason": None,
        }
        assert cm_dup is False
        assert dict(ck_row) == {"is_content_dup": False, "content_dup_of": None}
    finally:
        app_db.close()


def test_stage_e21_numero_candidate_lot_dedup():
    """INV-07: '№1' normalizes identically to '1' and deduplicates repeated candidate tables."""
    from miaoqia.domain_intelligence.domain.award_lines import canonical_lot_key

    assert canonical_lot_key("№1") == "1"
    assert canonical_lot_key("#2") == "2"
    assert canonical_lot_key("No.3") == "3"

    ev = ids.new("ev")
    fact = _base_fact(
        notice_type="candidate",
        title="某路桥工程中标候选人公示",
        lots=[
            {
                "lot_key": "№1",
                "bid_results": [
                    {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "新乡万兴路桥有限责任公司", "prov": {"evidence_ref": ev}}, "price": {"value": "4058658.50", "currency": "CNY", "prov": {"evidence_ref": ev}}},
                    {"stage": "candidate", "rank": 2, "bidder": {"name_raw": "亳州交通建设有限公司", "prov": {"evidence_ref": ev}}, "price": {"value": "4059539.60", "currency": "CNY", "prov": {"evidence_ref": ev}}},
                ],
            },
            {
                "lot_key": "1",
                "bid_results": [
                    {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "新乡万兴路桥有限责任公司", "prov": {"evidence_ref": ev}}, "price": {"value": "4058658.50", "currency": "CNY", "prov": {"evidence_ref": ev}}},
                    {"stage": "candidate", "rank": 2, "bidder": {"name_raw": "亳州交通建设有限公司", "prov": {"evidence_ref": ev}}, "price": {"value": "4059539.60", "currency": "CNY", "prov": {"evidence_ref": ev}}},
                ],
            },
        ],
    )
    rows = extract_award_lines(fact, source_id="guangxi-ggzy", cluster_id="pcl_num", is_content_dup=False, first_observed_at=datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert len(rows) == 2
    assert {r["lot_key_norm"] for r in rows} == {"1"}
    assert {r["winner_name"] for r in rows} == {"新乡万兴路桥有限责任公司", "亳州交通建设有限公司"}

    # INV-07 + LAW-07: mis-typed '流标' notice_type='award' with zero winners emits stage='other'
    fail_fact = _base_fact(
        notice_type="award",
        title="某EPC总承包【流标公告】中标公示",
        lots=[{"lot_key": "1"}],
    )
    fail_rows = extract_award_lines(fail_fact, source_id="dalian-ggzy", cluster_id="pcl_fail", is_content_dup=False, first_observed_at=datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert len(fail_rows) == 1
    assert fail_rows[0]["stage"] == "other"
    assert fail_rows[0]["stage_rank"] == -1


def test_e31e_stale_cluster_stage_does_not_latch_partial_award_real_pg(pg_factory):
    """Stage E3.1e: stale cluster_stage='announced' must not latch partial B包 award as reopened_retender."""
    pg = pg_factory()
    db.migrate(pg["owner"], domain_intelligence.MIGRATIONS)
    app_db = db.Database(pg["app"], pool_timeout=2)
    ev = ids.new("ev")
    t_aw = datetime(2026, 11, 17, 6, 1, tzinfo=timezone.utc)
    t_f = datetime(2026, 12, 13, 16, 0, tzinfo=timezone.utc)
    t_t = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)
    f_aw = _base_fact(
        notice_type="award",
        title="康复护理提升-肌力评估与体态分析设备采购项目B包中标公告",
        buyer_name="邢台市人民医院",
        lots=[{
            "lot_key": "康复护理提升-肌力评估与体态分析设备采购项目-2包",
            "name": {"value": "康复护理提升-肌力评估与体态分析设备采购项目-2包", "prov": {"evidence_ref": ev}},
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "result_kind": "contract_award",
                "bidder": {"name_raw": "河北成康医疗科技有限公司", "prov": {"evidence_ref": ev}},
                "price": {"value": "397000", "currency": "CNY", "prov": {"evidence_ref": ev}},
            }],
        }],
    )
    f_aw["published_at"] = {"value": t_aw.isoformat(), "prov": {"evidence_ref": ev}}
    f_f = _base_fact(
        notice_type="failure",
        title="康复护理提升-肌力评估与体态分析设备采购项目A包二次废标公告",
        buyer_name="邢台市人民医院",
        lots=[{"lot_key": "2"}],
    )
    f_f["published_at"] = {"value": t_f.isoformat(), "prov": {"evidence_ref": ev}}
    f_t = _base_fact(
        notice_type="tender",
        title="康复护理提升-肌力评估与体态分析设备采购项目三次招标公告",
        buyer_name="邢台市人民医院",
        lots=[{
            "lot_key": "1",
            "deadlines": [{"id": ids.new("ddl"), "type": "bid_submission", "at": {"value": "2027-01-05T01:00:00Z", "prov": {"evidence_ref": ev}}}],
        }],
    )
    f_t["published_at"] = {"value": t_t.isoformat(), "prov": {"evidence_ref": ev}}
    pp = ids.new("pp")
    pcl = ids.new("pcl")
    specs = [(f_aw, "national-public-resources", t_aw), (f_f, "hebei-ccgp", t_f), (f_t, "hebei-ccgp", t_t)]
    with psycopg.connect(pg["owner"]) as c:
        c.execute(
            "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id, cluster_stage) "
            "VALUES (%s, %s, 'goods', '13', false, 3, %s, 'announced')",
            (pcl, f"e31e-{pcl}", f_aw["id"]),
        )
        for idx, (fobj, sid, pub) in enumerate(specs):
            fid = fobj["id"]
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                (fid, sid, f"e31e-{idx}"),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                (fid, json.dumps(fobj, ensure_ascii=False), f"sha256:{hashlib.sha256(f'e31e-{idx}'.encode()).hexdigest()}", ids.new("snp"), ids.new("exr"), json.dumps([f"public:{sid}"]), pub, pub),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, %s, %s, 'goods', %s, %s, '邢台市人民医院', '130500', %s, %s, %s, %s, 'notice_body', false)",
                (fid, sid, fobj["notice_type"], fobj["title"]["value"], pp, pub, pub, pub, pub),
            )
            c.execute(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, is_content_dup, confidence) "
                "VALUES (%s, %s, %s, 2, 'title', false, 0.9)",
                (pcl, fid, sid),
            )
        c.commit()

    try:
        with reqctx.use(reqctx.service("test")):
            res = backfill_award_lines(app_db, cluster_ids=[pcl], emit_outbox=False)
            assert res["error_count"] == 0
            with app_db.tx() as conn:
                c_stage = conn.execute(
                    text("SELECT cluster_stage FROM dom_project_clusters WHERE cluster_id = :cid"),
                    {"cid": pcl},
                ).scalar_one()
                aw_row = conn.execute(
                    text("SELECT is_project_active, is_stage_active, superseded_reason FROM dom_award_lines WHERE fact_id = :fid"),
                    {"fid": f_aw["id"]},
                ).mappings().one()
            assert c_stage == "awarded"
            assert dict(aw_row) == {
                "is_project_active": True,
                "is_stage_active": True,
                "superseded_reason": None,
            }
    finally:
        app_db.close()





