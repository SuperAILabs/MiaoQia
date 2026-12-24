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
