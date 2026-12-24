"""Stage E1.1 closure regression tests (P0-1 consortium lead, P0-2 stage/award parity, P0-3 >50B cap)."""
from __future__ import annotations

import copy
from decimal import Decimal
import json
from pathlib import Path

from sqlalchemy import text

from miaoqia.contracts import models
from miaoqia.domain_intelligence.application import projects
from miaoqia.domain_intelligence.domain.project_ledger_reducer import (
    ProjectLedgerReducer,
    _default_split_members,
    apply_reduced_project_to_award_lines,
    notice_fact_to_ledger_record,
)
from miaoqia.domain_intelligence.domain.typed_project_codes import (
    MAX_CNY_AMOUNT,
    parse_money_decimal,
)
from miaoqia.kernel import reqctx


_PROV = {
    "method": "rule",
    "extractor": "proc.award-notice@0.1.0",
    "confidence": 0.95,
    "evidence_ref": "ev_01M9E117E57000000000000001",
}


def test_p01_three_member_consortium_preserves_lead_and_full_sum():
    """3-member consortium (bidder + 2 consortium_members) must retain lead contractor and sum to 100%."""
    reduced = ProjectLedgerReducer().reduce(
        "pcl_e11_c3",
        [
            {
                "fid": "ntc_e11_c3",
                "sid": "anhui-ggzy-construction",
                "nt": "award",
                "t": "某高速特大桥EPC总承包中标结果公告",
                "pub": "2026-12-01T08:00:00Z",
                "lots": [
                    {
                        "k": "1",
                        "aw": "3000000.00",
                        "br": [
                            {
                                "b": {"n": "甲路桥集团有限公司"},
                                "cm": [
                                    {"n": "乙设计院有限公司"},
                                    {"n": "丙机电工程有限公司"},
                                ],
                                "p": "3000000.00",
                                "st": "award",
                                "iw": True,
                            }
                        ],
                    }
                ],
                "ck": {"tier": 1},
            }
        ],
    )
    assert len(reduced.active_winner_lines) == 3
    lead_rows = [w for w in reduced.active_winner_lines if w["lead"]]
    assert len(lead_rows) == 1
    assert lead_rows[0]["wn"] == "甲路桥集团有限公司"
    assert sum(Decimal(w["pr"]) for w in reduced.active_winner_lines) == Decimal("3000000.00")

    # Inline parenthetical consortium splitting keeps lead first.
    inline_parts = _default_split_members("甲路桥集团有限公司（联合体成员：乙设计院有限公司、丙机电工程有限公司）")
    assert inline_parts == ["甲路桥集团有限公司", "乙设计院有限公司", "丙机电工程有限公司"]
    inline_parts_role = _default_split_members("（牵头人：甲公司，成员方：乙公司、丙公司）")
    assert inline_parts_role == ["甲公司", "乙公司", "丙公司"]


def test_p02_stage_and_award_parity_and_schema_validity():
    """Stage/award parity across partial awarded multi-lot, shortlist, clarification, and award amendment."""
    schema_path = (
        Path(__file__).resolve().parents[4]
        / "contracts"
        / "schemas"
        / "domains"
        / "procurement"
        / "procurement-project.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    # 1. Partial multi-lot project with positive award on Lot 1 and open Lot 2 (江西技师 pattern) -> awarded (zero LAW-05b).
    n_t = {
        "id": "ntc_01M9E11JT00000000000000001",
        "version": 1,
        "source_id": "jiangxi-ccgp",
        "notice_type": "tender",
        "title": {"value": "某技师学院实训设备采购项目招标公告", "prov": _PROV},
        "published_at": {"value": "2026-11-01T09:00:00Z", "precision": "second", "prov": _PROV},
        "lots": [{"lot_key": "包1"}, {"lot_key": "包2"}],
    }
    n_a = {
        "id": "ntc_01M9E11JT00000000000000002",
        "version": 1,
        "source_id": "jiangxi-ccgp",
        "notice_type": "award",
        "title": {"value": "某技师学院实训设备采购项目包1中标结果公告", "prov": _PROV},
        "published_at": {"value": "2026-11-20T09:00:00Z", "precision": "second", "prov": _PROV},
        "award_amount": {"value": "1200000.00", "currency": "CNY", "prov": _PROV},
        "lots": [
            {
                "lot_key": "包1",
                "award_amount": {"value": "1200000.00", "currency": "CNY", "prov": _PROV},
                "bid_results": [
                    {
                        "id": "bdr_01M9E110000000000000000001",
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "江西某设备有限公司", "prov": _PROV},
                        "price": {"value": "1200000.00", "currency": "CNY", "prov": _PROV},
                    }
                ],
            }
        ],
    }
    body_jt = projects._build_project_body([n_t, n_a], "pp_" + "1" * 26)
    assert body_jt["stage"] == "awarded"
    assert Decimal(body_jt["award_amount"]["value"]) == Decimal("1200000.00")
    assert "max_price" not in schema["properties"]
    assert "max_price" not in body_jt
    models.ProcurementProject.model_validate({
        "id": "pp_" + "1" * 26,
        "version": 1,
        "schema_version": "1.4.0",
        "info_domain": "INF-PROC",
        "classification": "public",
        "rights_tags": ["public:jiangxi-ccgp"],
        "snapshot_ref": "snp_" + "0" * 26,
        "revision_ref": "exr_" + "0" * 26,
        "observed_at": "2026-11-20T09:00:00Z",
        "recorded_at": "2026-11-20T09:00:00Z",
        **body_jt,
    })

    # 2. Framework shortlist -> shortlisted parity between ProjectLedgerReducer and _build_project_body.
    n_sl = {
        "id": "ntc_01M9E11SL000000000000001",
        "version": 1,
        "source_id": "ccgp-central",
        "notice_type": "award",
        "title": {"value": "某省框架协议入围结果公告", "prov": _PROV},
        "published_at": {"value": "2026-11-22T09:00:00Z", "precision": "second", "prov": _PROV},
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "result_kind": "framework_shortlist",
                        "bidder": {"name_raw": "入围企业甲", "prov": _PROV},
                    }
                ],
            }
        ],
    }
    r_sl = ProjectLedgerReducer().reduce("pcl_sl", [notice_fact_to_ledger_record(n_sl["id"], n_sl["source_id"], n_sl)])
    body_sl = projects._build_project_body([n_sl], "pp_" + "2" * 26)
    assert r_sl.stage == "shortlisted"
    assert body_sl["stage"] == "shortlisted"

    # 3. Clarification -> amended parity.
    n_cl = {
        "id": "ntc_01M9E11CL000000000000001",
        "version": 1,
        "source_id": "ccgp-central",
        "notice_type": "clarification",
        "title": {"value": "某项目澄清公告", "prov": _PROV},
        "published_at": {"value": "2026-11-23T09:00:00Z", "precision": "second", "prov": _PROV},
        "lots": [{"lot_key": "1"}],
    }
    r_cl = ProjectLedgerReducer().reduce(
        "pcl_cl",
        [
            notice_fact_to_ledger_record(n_t["id"], n_t["source_id"], n_t),
            notice_fact_to_ledger_record(n_cl["id"], n_cl["source_id"], n_cl),
        ],
    )
    body_cl = projects._build_project_body([n_t, n_cl], "pp_" + "3" * 26)
    assert r_cl.stage == "amended"
    assert body_cl["stage"] == "amended"
    assert "award_amount" not in body_cl

    # 4. Award-result amendment -> awarded parity.
    n_aa = {
        "id": "ntc_01M9E11AA000000000000001",
        "version": 1,
        "source_id": "ccgp-central",
        "notice_type": "amendment",
        "title": {"value": "某供水设备采购成交结果更正公告", "prov": _PROV},
        "published_at": {"value": "2026-11-24T09:00:00Z", "precision": "second", "prov": _PROV},
        "amendment": {"amended_stage": "award"},
        "lots": [{"lot_key": "1"}],
    }
    r_aa = ProjectLedgerReducer().reduce("pcl_aa", [notice_fact_to_ledger_record(n_aa["id"], n_aa["source_id"], n_aa)])
    body_aa = projects._build_project_body([n_aa], "pp_" + "4" * 26)
    assert r_aa.stage == "awarded"
    assert body_aa["stage"] == "awarded"


def test_p03_max_cny_amount_cap_and_tiny_unit_rate_suppression():
    """Values > 50B CNY must be rejected and stale persisted >50B values cleared to None."""
    assert MAX_CNY_AMOUNT == Decimal("50000000000")
    assert parse_money_decimal("169892841500") is None
    assert parse_money_decimal("121871112900.00") is None
    assert parse_money_decimal("50000000000.00") == Decimal("50000000000.00")

    bad_fact = {
        "notice_type": "contract",
        "title": {"value": "四川省南充市营山县2026年中央财政国土绿化项目一标段合同公告", "prov": _PROV},
        "contract": {"amount": {"value": "169892841500", "currency": "CNY", "prov": _PROV}},
        "lots": [{"lot_key": "1"}],
    }
    rec = notice_fact_to_ledger_record("ntc_01M9GSA50FJRF6RER67B6SREKV", "sichuan-ccgp", bad_fact)
    assert rec["ctr"]["amt"] is None

    reduced = ProjectLedgerReducer().reduce("pcl_bad", [rec])
    assert reduced.award_amount_cny is None
    cleaned = apply_reduced_project_to_award_lines(
        reduced,
        [
            {
                "line_id": "awl_bad",
                "fact_id": "ntc_01M9GSA50FJRF6RER67B6SREKV",
                "source_id": "sichuan-ccgp",
                "notice_type": "contract",
                "stage": "contract",
                "lot_key_norm": "1",
                "is_content_dup": False,
                "full_lot_award_cny": Decimal("169892841500.00"),
                "pro_rata_amount_cny": Decimal("169892841500.00"),
                "effective_amount_cny": Decimal("169892841500.00"),
                "lot_amount_cny": Decimal("169892841500.00"),
            }
        ],
    )
    assert cleaned[0]["full_lot_award_cny"] is None
    assert cleaned[0]["pro_rata_amount_cny"] is None
    assert cleaned[0]["effective_amount_cny"] is None
    assert cleaned[0]["lot_amount_cny"] is None

    # Tiny unit rate (e.g. 507.00 on 地力培肥采购) suppressed consistently in reducer record.
    tiny_fact = {
        "notice_type": "award",
        "title": {"value": "2025年遂昌县高标准农田建设项目高坪乡-地力培肥采购中标结果公告", "prov": _PROV},
        "award_amount": {"value": "507.00", "currency": "CNY", "prov": _PROV},
        "lots": [{"lot_key": "1", "award_amount": {"value": "507.00", "currency": "CNY", "prov": _PROV}}],
    }
    tiny_rec = notice_fact_to_ledger_record("ntc_tiny", "zhejiang-ccgp", tiny_fact)
    assert tiny_rec["aw"] is None
    assert tiny_rec["lots"][0]["aw"] is None


def test_p01_law04d_detects_missing_lead_in_pg(pg_factory):
    """LAW-04d SQL must catch active consortium lots missing lead when a lead exists on the notice."""
    from miaoqia.kernel import db
    from miaoqia.runtime_data.invariant_gate import check_conservation_laws

    dom_migrations = str(Path(__file__).resolve().parents[1] / "src" / "miaoqia" / "domain_intelligence" / "migrations")
    dsns = pg_factory()
    db.migrate(dsns["owner"], dom_migrations)
    dom_db = db.Database(dsns["owner"])
    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                VALUES ('ntc_01M9E110000000000000000099', 'INF-PROC', 'tendering.notice', 's1', 'k-e11-law4d', 0, 1)
            """)
        )
        conn.execute(
            text("""
                INSERT INTO dom_award_lines (
                    line_id, fact_id, fact_version, source_id, notice_type, cluster_id, lot_key_norm, stage, stage_rank,
                    is_stage_active, is_project_active, is_budget_active, is_content_dup,
                    winner_name, consortium_size, is_lead, allocation_method, rights_tags, published_at, observed_at
                ) VALUES
                ('awl_01M9E110000000000000000001', 'ntc_01M9E110000000000000000099', 1, 's1', 'award', 'pcl_01M9E110000000000000000099', '1', 'award', 2, false, false, false, false, '牵头方A', 3, true, 'consortium_pro_rata', ARRAY['public:s1'], now(), now()),
                ('awl_01M9E110000000000000000002', 'ntc_01M9E110000000000000000099', 1, 's1', 'award', 'pcl_01M9E110000000000000000099', '1', 'award', 2, true, true, false, false, '成员方B', 3, false, 'consortium_pro_rata', ARRAY['public:s1'], now(), now()),
                ('awl_01M9E110000000000000000003', 'ntc_01M9E110000000000000000099', 1, 's1', 'award', 'pcl_01M9E110000000000000000099', '1', 'award', 2, true, true, false, false, '成员方C', 3, false, 'consortium_pro_rata', ARRAY['public:s1'], now(), now())
            """)
        )
    with reqctx.use(reqctx.service("test")):
        laws = check_conservation_laws(dom_db, excluded_sources=frozenset())
    law04 = next(x for x in laws if x["id"] == "LAW-04")
    assert law04["metrics"]["missing_lead"] == 1
    assert law04["status"] == "FAIL"


def test_e11_pass2_alias_lead_rescue_and_pro_rata_conservation():
    """Pass 2 rescues entity-alias lead (中建一局 vs 中国建筑第一工程局有限公司) and conserves 100% across surviving rows."""
    # 1. Alias lead rescue (LAW-04d == 0)
    reduced_alias = ProjectLedgerReducer().reduce(
        "pcl_alias",
        [
            {
                "fid": "ntc_alias1",
                "sid": "s1",
                "nt": "award",
                "t": "某工程设计施工总承包中标结果公告",
                "pub": "2026-12-01T08:00:00Z",
                "lots": [
                    {
                        "k": "6",
                        "aw": "38223571.80",
                        "br": [
                            {
                                "b": {"n": "中国建筑一局(集团)有限公司"},
                                "cm": [{"n": "湖南省建筑设计院集团股份有限公司"}],
                                "p": "38223571.80",
                                "st": "award",
                                "iw": True,
                            }
                        ],
                    }
                ],
                "ck": {"tier": 1},
            }
        ],
    )
    out_alias = apply_reduced_project_to_award_lines(
        reduced_alias,
        [
            {
                "line_id": "awl_a1",
                "fact_id": "ntc_alias1",
                "source_id": "s1",
                "notice_type": "award",
                "stage": "award",
                "lot_key_norm": "6",
                "is_content_dup": False,
                "winner_name": "湖南省建筑设计院集团股份有限公司",
                "consortium_size": 2,
                "is_lead": False,
                "full_lot_award_cny": Decimal("38223571.80"),
                "pro_rata_amount_cny": Decimal("19111785.90"),
                "effective_amount_cny": Decimal("19111785.90"),
            },
            {
                "line_id": "awl_a2",
                "fact_id": "ntc_alias1",
                "source_id": "s1",
                "notice_type": "award",
                "stage": "award",
                "lot_key_norm": "6",
                "is_content_dup": False,
                "winner_name": "中国建筑第一工程局有限公司",
                "consortium_size": 2,
                "is_lead": True,
                "full_lot_award_cny": Decimal("38223571.80"),
                "pro_rata_amount_cny": Decimal("19111785.90"),
                "effective_amount_cny": Decimal("19111785.90"),
            },
        ],
    )
    assert all(r["is_project_active"] for r in out_alias)
    assert any(r["is_lead"] and r["is_project_active"] for r in out_alias)
    assert sum(r["pro_rata_amount_cny"] for r in out_alias) == Decimal("38223571.80")

    # 2. Fewer persisted rows than consortium members -> re-split to 100% of full_lot_award_cny
    reduced_c3 = ProjectLedgerReducer().reduce(
        "pcl_c3_2rows",
        [
            {
                "fid": "ntc_c3",
                "sid": "s1",
                "nt": "award",
                "t": "某水利工程中标结果公告",
                "pub": "2026-12-01T08:00:00Z",
                "lots": [
                    {
                        "k": "1",
                        "aw": "69512197.56",
                        "br": [
                            {
                                "b": {"n": "安徽庆宇建设工程有限公司"},
                                "cm": [
                                    {"n": "安徽建工水利开发投资集团有限公司"},
                                    {"n": "第三成员设计院有限公司"},
                                ],
                                "p": "69512197.56",
                                "st": "award",
                                "iw": True,
                            }
                        ],
                    }
                ],
                "ck": {"tier": 1},
            }
        ],
    )
    out_c3 = apply_reduced_project_to_award_lines(
        reduced_c3,
        [
            {
                "line_id": "awl_c1",
                "fact_id": "ntc_c3",
                "source_id": "s1",
                "notice_type": "award",
                "stage": "award",
                "lot_key_norm": "1",
                "is_content_dup": False,
                "winner_name": "安徽庆宇建设工程有限公司",
                "consortium_size": 2,
                "is_lead": True,
                "full_lot_award_cny": Decimal("69512197.56"),
                "pro_rata_amount_cny": Decimal("23170732.52"),
                "effective_amount_cny": Decimal("23170732.52"),
            },
            {
                "line_id": "awl_c2",
                "fact_id": "ntc_c3",
                "source_id": "s1",
                "notice_type": "award",
                "stage": "award",
                "lot_key_norm": "1",
                "is_content_dup": False,
                "winner_name": "安徽建工水利开发投资集团有限公司",
                "consortium_size": 2,
                "is_lead": False,
                "full_lot_award_cny": Decimal("69512197.56"),
                "pro_rata_amount_cny": Decimal("23170732.52"),
                "effective_amount_cny": Decimal("23170732.52"),
            },
        ],
    )
    assert sum(r["pro_rata_amount_cny"] for r in out_c3) == Decimal("69512197.56")
    assert sum(r["effective_amount_cny"] for r in out_c3) == Decimal("69512197.56")

    # 3. Single surviving row on 2-member contract receives 100% + lot_total
    reduced_ctr = ProjectLedgerReducer().reduce(
        "pcl_ctr_1row",
        [
            {
                "fid": "ntc_ctr2",
                "sid": "s1",
                "nt": "contract",
                "t": "某建设工程合同公告",
                "pub": "2026-12-01T08:00:00Z",
                "ctr": {"amt": "13986237.02", "sup": {"n": "成都倍特建筑安装工程有限公司、联合体成员乙有限公司"}},
                "lots": [{"k": "1"}],
                "ck": {"tier": 1},
            }
        ],
    )
    out_ctr = apply_reduced_project_to_award_lines(
        reduced_ctr,
        [
            {
                "line_id": "awl_ctr1",
                "fact_id": "ntc_ctr2",
                "source_id": "s1",
                "notice_type": "contract",
                "stage": "contract",
                "lot_key_norm": "1",
                "is_content_dup": False,
                "winner_name": "成都倍特建筑安装工程有限公司",
                "consortium_size": 1,
                "is_lead": True,
                "full_lot_award_cny": Decimal("13986237.02"),
                "pro_rata_amount_cny": Decimal("6993118.51"),
                "effective_amount_cny": Decimal("6993118.51"),
            }
        ],
    )
    assert out_ctr[0]["pro_rata_amount_cny"] == Decimal("13986237.02")
    assert out_ctr[0]["effective_amount_cny"] == Decimal("13986237.02")
    assert out_ctr[0]["allocation_method"] == "lot_total"


def test_e11_unconditional_clear_and_awarded_items_sum_and_multilot_awarded():
    """Unconditional clear of stale 0.47, awarded_items sum fallback, and multi-lot unpriced award -> awarded."""
    # 1. Stale 0.47 cleared unconditionally when reducer suppresses tiny amount to None
    reduced_tiny = ProjectLedgerReducer().reduce(
        "pcl_tiny",
        [
            {
                "fid": "ntc_tiny2",
                "sid": "s1",
                "nt": "award",
                "t": "某信息技术采购项目中标结果公告",
                "pub": "2026-12-01T08:00:00Z",
                "lots": [{"k": "1", "br": [{"b": {"n": "浙江数软信息技术有限公司"}, "st": "award", "iw": True}]}],
                "ck": {"tier": 1},
            }
        ],
    )
    out_tiny = apply_reduced_project_to_award_lines(
        reduced_tiny,
        [
            {
                "line_id": "awl_t1",
                "fact_id": "ntc_tiny2",
                "source_id": "s1",
                "notice_type": "award",
                "stage": "award",
                "lot_key_norm": "1",
                "is_content_dup": False,
                "winner_name": "浙江数软信息技术有限公司",
                "full_lot_award_cny": Decimal("0.47"),
                "pro_rata_amount_cny": Decimal("0.47"),
                "effective_amount_cny": Decimal("0.47"),
            }
        ],
    )
    assert out_tiny[0]["full_lot_award_cny"] is None
    assert out_tiny[0]["pro_rata_amount_cny"] is None
    assert out_tiny[0]["effective_amount_cny"] is None

    # 2. awarded_items sum fallback when bid_results[].price is absent
    fact_items = {
        "notice_type": "award",
        "title": {"value": "广西大学实验室工艺建设中标公告", "prov": _PROV},
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "上海沪试实验室器材股份有限公司", "prov": _PROV},
                        "awarded_items": [
                            {"unit_price": {"value": "17606246.21", "currency": "CNY"}, "quantity": {"value": "1"}},
                            {"total_price": {"value": "24340210.44", "currency": "CNY"}},
                        ],
                    }
                ],
            }
        ],
    }
    rec_items = notice_fact_to_ledger_record("ntc_items", "guangxi-ggzy", fact_items)
    assert rec_items["lots"][0]["br"][0]["p"] == "41946456.65"
    red_items = ProjectLedgerReducer().reduce("pcl_items", [rec_items])
    assert red_items.award_amount_cny == Decimal("41946456.65")

    # 3. Multi-lot unpriced award with has_later_tender=False (贵州电网 pattern) advances to awarded (LAW-05a == 0)
    n_t = {
        "id": "ntc_01M9E11GZ00000000000000001",
        "version": 1,
        "source_id": "csg-ecp",
        "notice_type": "tender",
        "title": {"value": "贵州电网物资类公开招标公告", "prov": _PROV},
        "published_at": {"value": "2026-11-16T14:22:00Z", "precision": "second", "prov": _PROV},
        "lots": [{"lot_key": "1-1"}, {"lot_key": "1-2"}],
    }
    n_a = {
        "id": "ntc_01M9E11GZ00000000000000002",
        "version": 1,
        "source_id": "csg-ecp",
        "notice_type": "award",
        "title": {"value": "贵州电网物资类公开招标1-1包中标结果公告", "prov": _PROV},
        "published_at": {"value": "2026-12-22T00:00:00Z", "precision": "second", "prov": _PROV},
        "lots": [
            {
                "lot_key": "1-1",
                "bid_results": [
                    {
                        "id": "bdr_01M9E110000000000000000002",
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "中标设备企业甲", "prov": _PROV},
                    }
                ],
            }
        ],
    }
    body_gz = projects._build_project_body([n_t, n_a], "pp_" + "5" * 26)
    assert body_gz["stage"] == "awarded"


def test_e11_hyphen_consortium_future_deadline_and_contract_consortium_closure():
    """Hyphen consortium split, earlier-tender deadline vs award, and contract suppressing consortium lead+members."""
    # 1. Hyphen-joined consortium string and 投标联合体 prefix
    h_parts = _default_split_members("中国建筑一局(集团)有限公司-中外建华诚(北京)工程设计咨询有限公司对项目F0SG202600628投标联合体")
    assert h_parts == ["中国建筑一局(集团)有限公司", "中外建华诚(北京)工程设计咨询有限公司"]
    assert _default_split_members("投标联合体：中国移动通信集团浙江有限公司") == ["中国移动通信集团浙江有限公司"]

    # 2. Earlier tender (Nov 19) with same-day 09:30 bid deadline vs Dec 17 00:00 award -> awarded (LAW-05a == 0)
    n_t = {
        "id": "ntc_01M9E11FD00000000000000001",
        "version": 1,
        "source_id": "s1",
        "notice_type": "tender",
        "title": {"value": "体检智能导诊系统招标公告", "prov": _PROV},
        "published_at": {"value": "2026-11-19T00:00:00Z", "precision": "second", "prov": _PROV},
        "lots": [
            {
                "lot_key": "1",
                "deadlines": [
                    {
                        "id": "ddl_01M9E110000000000000000001",
                        "type": "bid_submission",
                        "at": {"value": "2026-12-17T01:30:00Z", "precision": "minute", "prov": _PROV},
                    }
                ],
            }
        ],
    }
    n_a = {
        "id": "ntc_01M9E11FD00000000000000002",
        "version": 1,
        "source_id": "s1",
        "notice_type": "award",
        "title": {"value": "体检智能导诊系统中标公告", "prov": _PROV},
        "published_at": {"value": "2026-12-17T00:00:00Z", "precision": "second", "prov": _PROV},
        "lots": [{"lot_key": "1"}],
    }
    assert projects._build_project_body([n_t, n_a], "pp_" + "6" * 26)["stage"] == "awarded"

    # 3. Contract superseding consortium lead also deactivates sibling non-lead award rows (LAW-04d == 0)
    red = ProjectLedgerReducer().reduce(
        "pcl_c_close",
        [
            {
                "fid": "ntc_aw_c",
                "sid": "s1",
                "nt": "award",
                "t": "某项目EPC中标公告",
                "pub": "2026-12-01T00:00:00Z",
                "lots": [
                    {
                        "k": "1",
                        "aw": "1000000.00",
                        "br": [
                            {
                                "b": {"n": "牵头甲公司"},
                                "cm": [{"n": "成员乙公司"}],
                                "p": "1000000.00",
                                "st": "award",
                                "iw": True,
                            }
                        ],
                    }
                ],
                "ck": {"tier": 1},
            },
            {
                "fid": "ntc_ctr_c",
                "sid": "s1",
                "nt": "contract",
                "t": "某项目EPC合同公告",
                "pub": "2026-12-10T00:00:00Z",
                "ctr": {"amt": "1000000.00", "sup": {"n": "牵头甲公司"}},
                "lots": [{"k": "1"}],
                "ck": {"tier": 1},
            },
        ],
    )
    rows = apply_reduced_project_to_award_lines(
        red,
        [
            {
                "line_id": "awl_aw_l",
                "fact_id": "ntc_aw_c",
                "source_id": "s1",
                "notice_type": "award",
                "stage": "award",
                "lot_key_norm": "1",
                "is_content_dup": False,
                "winner_name": "牵头甲公司",
                "is_lead": True,
                "consortium_size": 2,
                "full_lot_award_cny": Decimal("1000000.00"),
                "pro_rata_amount_cny": Decimal("500000.00"),
                "effective_amount_cny": Decimal("500000.00"),
            },
            {
                "line_id": "awl_aw_m",
                "fact_id": "ntc_aw_c",
                "source_id": "s1",
                "notice_type": "award",
                "stage": "award",
                "lot_key_norm": "1",
                "is_content_dup": False,
                "winner_name": "成员乙公司",
                "is_lead": False,
                "consortium_size": 2,
                "full_lot_award_cny": Decimal("1000000.00"),
                "pro_rata_amount_cny": Decimal("500000.00"),
                "effective_amount_cny": Decimal("500000.00"),
            },
            {
                "line_id": "awl_ctr_l",
                "fact_id": "ntc_ctr_c",
                "source_id": "s1",
                "notice_type": "contract",
                "stage": "contract",
                "lot_key_norm": "1",
                "is_content_dup": False,
                "winner_name": "牵头甲公司",
                "is_lead": True,
                "consortium_size": 1,
                "full_lot_award_cny": Decimal("1000000.00"),
                "pro_rata_amount_cny": Decimal("1000000.00"),
                "effective_amount_cny": Decimal("1000000.00"),
            },
        ],
    )
    active_ids = [r["line_id"] for r in rows if r["is_project_active"]]
    assert active_ids == ["awl_ctr_l"]
