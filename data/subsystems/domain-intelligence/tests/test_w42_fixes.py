"""Focused W4-2 unit tests covering ProjectLotLedger, partial-lot re-tender stage, and failed-cluster active lines."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from miaoqia.domain_intelligence.application.projects import _build_project_body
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
from miaoqia.domain_intelligence.domain.clustering import build_canonical_key_record
from miaoqia.domain_intelligence.domain.lifecycle import resolve_reopened_cluster_stage
from miaoqia.domain_intelligence.domain.project_lot_ledger import ProjectLotLedger
from miaoqia.domain_intelligence.domain.project_lots import LotKeyCanonicalizer
from miaoqia.sdk.fingerprint import is_ndrc_approval_code, normalize_project_code

_EV = {"evidence_ref": "ev_01W42000000000000000000001", "method": "rule", "confidence": 0.95, "extractor": "test@1"}


def test_w42_amendment_does_not_overwrite_lot_name_or_wipe_awarded_sibling():
    m_tender = {
        "id": "ntc_01W420000000000000000001",
        "version": 1,
        "source_id": "shanghai-government-procurement",
        "snapshot_ref": "snp_01W420000000000000000001",
        "notice_type": "tender",
        "title": {"value": "自然资源一张图建设数据工程公开招标公告", "prov": _EV},
        "published_at": {"value": "2026-11-20T00:00:00Z", "prov": _EV},
        "observed_at": "2026-11-20T01:00:00Z",
        "rights_tags": ["public:shanghai-government-procurement"],
        "classification": "public",
        "lots": [
            {"lot_key": "4", "name": {"value": "三维地图平台模块", "prov": _EV}},
            {"lot_key": "7", "name": {"value": "数据质检系统模块", "prov": _EV}},
        ],
    }
    m_aw4 = {
        "id": "ntc_01W420000000000000000002",
        "version": 1,
        "source_id": "shanghai-government-procurement",
        "snapshot_ref": "snp_01W420000000000000000002",
        "notice_type": "award",
        "title": {"value": "自然资源一张图建设数据工程第4包中标公告", "prov": _EV},
        "published_at": {"value": "2026-12-16T09:00:00Z", "prov": _EV},
        "observed_at": "2026-12-16T10:00:00Z",
        "rights_tags": ["public:shanghai-government-procurement"],
        "classification": "public",
        "award_amount": {"value": "1715000", "currency": "CNY", "prov": _EV},
        "lots": [
            {
                "lot_key": "4",
                "name": {"value": "三维地图平台模块", "prov": _EV},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "甲地理信息科技有限公司", "prov": _EV},
                        "price": {"value": "1715000", "currency": "CNY", "prov": _EV},
                    }
                ],
            }
        ],
    }
    m_amend = {
        "id": "ntc_01W420000000000000000003",
        "version": 1,
        "source_id": "shanghai-government-procurement",
        "snapshot_ref": "snp_01W420000000000000000003",
        "notice_type": "amendment",
        "title": {"value": "自然资源一张图建设数据工程更正公告2", "prov": _EV},
        "published_at": {"value": "2026-12-22T07:48:00Z", "prov": _EV},
        "observed_at": "2026-12-22T08:00:00Z",
        "rights_tags": ["public:shanghai-government-procurement"],
        "classification": "public",
        "lots": [
            {"lot_key": "4", "name": {"value": "自然资源一张图建设数据工程更正公告2", "prov": _EV}},
            {"lot_key": "7", "name": {"value": "自然资源一张图建设数据工程更正公告2", "prov": _EV}},
        ],
    }
    body = _build_project_body([m_tender, m_aw4, m_amend], "pp_01W420000000000000000001")
    by_lk = {l["lot_key"]: l for l in body["lots"]}
    assert by_lk["4"]["name"]["value"] == "三维地图平台模块"
    assert by_lk["7"]["name"]["value"] == "数据质检系统模块"
    assert by_lk["4"].get("winners")
    assert by_lk["4"]["award_amount"]["value"] == "1715000"


def test_w42_multilot_lot1_protected_from_unlabelled_contract():
    # 1) ProjectLotLedger never deletes a multi-lot-backed lot_key="1"
    lots = [
        {"lot_key": "1", "status": "contracted", "award_amount": {"value": "1000000", "currency": "CNY"}},
        {"lot_key": "2", "status": "awarded", "award_amount": {"value": "600000", "currency": "CNY"}},
        {"lot_key": "3", "status": "awarded", "award_amount": {"value": "400000", "currency": "CNY"}},
    ]
    assert ProjectLotLedger.find_redundant_unpartitioned_contract_keys(
        lots,
        unpartitioned_keys=LotKeyCanonicalizer.UNPARTITIONED_LOT_KEYS,
        protected_lot_keys=frozenset({"1"}),
    ) == []

    # 2) award_lines protects multi-lot award Lot 1 when unlabelled contract|1 has a different winner
    t_aw = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)
    t_ct = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
    f_aw = {
        "id": "ntc_w42_ml_aw",
        "version": 1,
        "notice_type": "award",
        "published_at": {"value": t_aw.isoformat()},
        "observed_at": t_aw.isoformat(),
        "recorded_at": t_aw.isoformat(),
        "title": {"value": "某医院医疗设备公开招标中标结果公告"},
        "lots": [
            {
                "lot_key": "1",
                "name": {"value": "彩超设备1"},
                "bid_results": [{"is_winner": True, "bidder": {"name_raw": "甲医疗公司"}, "price": {"value": "1500000", "currency": "CNY"}, "price_kind": "total"}],
            },
            {
                "lot_key": "2",
                "name": {"value": "彩超设备2"},
                "bid_results": [{"is_winner": True, "bidder": {"name_raw": "乙医疗公司"}, "price": {"value": "950000", "currency": "CNY"}, "price_kind": "total"}],
            },
        ],
    }
    f_ct = {
        "id": "ntc_w42_unlab_ct",
        "version": 1,
        "notice_type": "contract",
        "published_at": {"value": t_ct.isoformat()},
        "observed_at": t_ct.isoformat(),
        "recorded_at": t_ct.isoformat(),
        "title": {"value": "某医院医疗设备公开招标合同公告"},
        "contract": {"supplier": {"name_raw": "乙医疗公司"}, "amount": {"value": "950000", "currency": "CNY"}},
        "lots": [{"lot_key": "1"}],
    }
    rows = resolve_cluster_line_activity(
        extract_award_lines(f_aw, source_id="s1", cluster_id="pcl_w42_ml")
        + extract_award_lines(f_ct, source_id="s1", cluster_id="pcl_w42_ml")
    )
    lot1_aw = [r for r in rows if r["fact_id"] == "ntc_w42_ml_aw" and r["lot_key_norm"] == "1"]
    assert lot1_aw and lot1_aw[0]["is_project_active"] is True
    ct_rows = [r for r in rows if r["fact_id"] == "ntc_w42_unlab_ct"]
    assert ct_rows and ct_rows[0]["is_project_active"] is False
    assert ct_rows[0]["superseded_reason"] == "absorbed_by_named_lot"


def test_w42_partial_lot_retender_keeps_cluster_awarded():
    members = [
        {"notice_type": "award", "lot_count": 3, "lot0_key": "1", "lot0_name": "包1", "title": "某项目结果公告", "has_valid_pub_at": True, "ts": 100.0},
        {"notice_type": "tender", "lot_count": 1, "lot0_key": "1", "lot0_name": "包2", "title": "某项目（包2）二次招标公告", "has_valid_pub_at": True, "ts": 200.0},
    ]
    st = resolve_reopened_cluster_stage(
        "awarded",
        members,
        stage_fn=lambda m: "awarded" if m["notice_type"] == "award" else "announced",
        pub_ts_fn=lambda m: m["ts"],
        member_title_fn=lambda m: m["title"],
        has_future_bid_deadline_fn=lambda _m: True,
    )
    assert st == "awarded"


def test_w42_failed_cluster_deactivates_undated_candidate_and_lot_scoped_award():
    t_aw = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    t_fl = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    f_cand = {
        "id": "ntc_w42_cand_undated",
        "version": 1,
        "notice_type": "candidate",
        "published_at": None,
        "observed_at": "2026-12-10T01:00:00Z",
        "recorded_at": "2026-12-10T01:00:00Z",
        "title": {"value": "某项目候选人公示"},
        "lots": [{"lot_key": "1", "bid_results": [{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "甲公司"}}]}],
    }
    f_fl = {
        "id": "ntc_w42_fail_pw",
        "version": 1,
        "notice_type": "failure",
        "published_at": {"value": t_fl.isoformat()},
        "observed_at": t_fl.isoformat(),
        "recorded_at": t_fl.isoformat(),
        "title": {"value": "某项目废标公告"},
        "lots": [{"lot_key": "1"}],
    }
    rows = resolve_cluster_line_activity(
        extract_award_lines(f_cand, source_id="s1", cluster_id="pcl_w42_fail")
        + extract_award_lines(f_fl, source_id="s1", cluster_id="pcl_w42_fail")
    )
    cand_rows = [r for r in rows if r["fact_id"] == "ntc_w42_cand_undated"]
    assert cand_rows and all(not r["is_project_active"] for r in cand_rows)

    # Lot-scoped later failure suppresses matching lot award
    f_aw2 = {
        "id": "ntc_w42_aw_lot2",
        "version": 1,
        "notice_type": "award",
        "published_at": {"value": t_aw.isoformat()},
        "observed_at": t_aw.isoformat(),
        "recorded_at": t_aw.isoformat(),
        "title": {"value": "某项目（2标段）中标公告"},
        "lots": [{"lot_key": "2", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "乙公司"}, "price": {"value": "200000", "currency": "CNY"}, "price_kind": "total"}]}],
    }
    f_fl2 = {
        "id": "ntc_w42_fl_lot2",
        "version": 1,
        "notice_type": "failure",
        "published_at": {"value": t_fl.isoformat()},
        "observed_at": t_fl.isoformat(),
        "recorded_at": t_fl.isoformat(),
        "title": {"value": "某项目（2标段）废标公告"},
        "lots": [{"lot_key": "2"}],
    }
    rows2 = resolve_cluster_line_activity(
        extract_award_lines(f_aw2, source_id="s1", cluster_id="pcl_w42_fail2")
        + extract_award_lines(f_fl2, source_id="s1", cluster_id="pcl_w42_fail2")
    )
    assert all(not r["is_project_active"] for r in rows2 if r["fact_id"] == "ntc_w42_aw_lot2")


def test_w42_ndrc_approval_code_not_high_entropy_project_code():
    code = "2608-440100-04-01-592772"
    assert is_ndrc_approval_code(code) is True
    assert is_ndrc_approval_code("ZFCG-2026-00123") is False
    # Existing normalize_project_code[:2] contract preserved for test_fingerprint.py:192
    assert normalize_project_code(code)[:2] == (code, code)
    rec = build_canonical_key_record(
        {
            "id": "ntc_w42_ndrc",
            "title": {"value": "台州湾某工程项目"},
            "project_code": {"value": code},
        },
        source_id="shanghai-government-procurement",
    )
    assert rec["code_high_entropy"] is False


def test_w42_early_amendment_correction_title_does_not_stick_as_lot_name():
    m_amend = {
        "id": "ntc_01W420000000000000000010",
        "version": 1,
        "source_id": "shanghai-government-procurement",
        "snapshot_ref": "snp_01W420000000000000000010",
        "notice_type": "amendment",
        "title": {"value": "自然资源“一张图”建设数据工程项目（平台建设）更正公告2", "prov": _EV},
        "published_at": {"value": "2026-11-25T00:00:00Z", "prov": _EV},
        "observed_at": "2026-11-25T01:00:00Z",
        "rights_tags": ["public:shanghai-government-procurement"],
        "classification": "public",
        "lots": [
            {"lot_key": "6", "name": {"value": "自然资源“一张图”建设数据工程项目（平台建设）更正公告2", "prov": _EV}},
        ],
    }
    m_aw6 = {
        "id": "ntc_01W420000000000000000011",
        "version": 1,
        "source_id": "shanghai-government-procurement",
        "snapshot_ref": "snp_01W420000000000000000011",
        "notice_type": "award",
        "title": {"value": "自然资源“一张图”建设数据工程项目（平台建设）第6包中标结果公告", "prov": _EV},
        "published_at": {"value": "2026-12-16T09:00:00Z", "prov": _EV},
        "observed_at": "2026-12-16T10:00:00Z",
        "rights_tags": ["public:shanghai-government-procurement"],
        "classification": "public",
        "award_amount": {"value": "2220000", "currency": "CNY", "prov": _EV},
        "lots": [
            {
                "lot_key": "6",
                "name": {"value": "数据治理平台模块", "prov": _EV},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "乙信息技术有限公司", "prov": _EV},
                        "price": {"value": "2220000", "currency": "CNY", "prov": _EV},
                    }
                ],
            }
        ],
    }
    proj = _build_project_body([m_amend, m_aw6], "pp_01W420000000000000000099")
    lot6 = next(l for l in proj["lots"] if l["lot_key"] == "6")
    assert lot6["name"]["value"] == "数据治理平台模块"
    assert "更正公告" not in lot6["name"]["value"]
    assert lot6["award_amount"]["value"] == "2220000"


def test_w45b_unlabelled_award_vs_lot2_retender_and_same_day_multilot_term():
    from miaoqia.domain_intelligence.domain.lifecycle import active_retender_after_award_stage

    # (a) Unlabelled single-lot award + explicit Lot 2 retender MUST NOT reopen as announced
    aw_unlab = {
        "id": "ntc_01W45B000000000000000001",
        "notice_type": "award",
        "title": {"value": "某单位医疗设备采购中标结果公告"},
        "published_at": {"value": "2026-12-01T08:00:00Z"},
        "observed_at": "2026-12-01T09:00:00Z",
        "lots": [{"lot_key": "1", "bid_results": [{"is_winner": True, "bidder": {"name_raw": "甲公司"}}]}],
    }
    td_lot2 = {
        "id": "ntc_01W45B000000000000000002",
        "notice_type": "tender",
        "title": {"value": "某单位医疗设备采购（第二标段）二次招标公告"},
        "published_at": {"value": "2026-12-10T08:00:00Z"},
        "observed_at": "2026-12-10T09:00:00Z",
        "lots": [{"lot_key": "2"}],
    }
    assert active_retender_after_award_stage([aw_unlab, td_lot2]) is None
    assert resolve_reopened_cluster_stage(
        "awarded",
        [
            {"notice_type": "award", "title": "某单位医疗设备采购中标结果公告", "published_at": "2026-12-01T08:00:00Z", "lot0_key": "1", "lot0_name": "", "lot_count": 1, "has_valid_pub_at": True},
            {"notice_type": "tender", "title": "某单位医疗设备采购（第二标段）二次招标公告", "published_at": "2026-12-10T08:00:00Z", "lot0_key": "2", "lot0_name": "第二标段", "lot_count": 1, "has_valid_pub_at": True},
        ],
        stage_fn=lambda m: "awarded" if m["notice_type"] == "award" else "announced",
        pub_ts_fn=lambda m: datetime.fromisoformat(m["published_at"].replace("Z", "+00:00")).timestamp(),
        has_future_bid_deadline_fn=lambda m: True,
        member_title_fn=lambda m: m["title"],
    ) == "awarded"

    # (b) Lot 1 awarded + Lot 2 failed + Lot 1 future-deadline rebid reopens to open/announced (pp_01M9G470P70K5XFYACYZRF40QA shape)
    from miaoqia.domain_intelligence.domain.lifecycle import derive_lot_status

    td_reopen_lot1 = {
        "id": "ntc_01W45B000000000000000003",
        "notice_type": "tender",
        "title": {"value": "某中心储备地块看管服务竞争性磋商公告"},
        "published_at": {"value": "2026-12-22T08:00:00Z"},
        "observed_at": "2026-12-22T09:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2027-01-04T09:00:00Z"}}]}],
    }
    assert derive_lot_status([aw_unlab, td_reopen_lot1], None) == "open"
    assert active_retender_after_award_stage(
        [aw_unlab, td_reopen_lot1],
        merged_lots=[{"lot_key": "1", "status": "open"}, {"lot_key": "2", "status": "failed"}],
    ) == "announced"

    # (c) Same-day untagged termination MUST NOT wipe multi-lot candidate lines, while still terminating single-lot
    t_same = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
    ml_rows = [
        {"line_id": "l_c1", "fact_id": "ntc_c", "source_id": "s", "notice_type": "candidate", "stage": "candidate", "stage_rank": 1, "lot_key_norm": "包1", "title": "某项目候选人公示", "published_at": t_same, "observed_at": t_same, "is_content_dup": False, "is_stage_active": True, "is_project_active": True, "is_budget_active": False, "superseded_by_line_id": None, "superseded_reason": None},
        {"line_id": "l_c2", "fact_id": "ntc_c", "source_id": "s", "notice_type": "candidate", "stage": "candidate", "stage_rank": 1, "lot_key_norm": "包2", "title": "某项目候选人公示", "published_at": t_same, "observed_at": t_same, "is_content_dup": False, "is_stage_active": True, "is_project_active": True, "is_budget_active": False, "superseded_by_line_id": None, "superseded_reason": None},
        {"line_id": "l_tm", "fact_id": "ntc_t", "source_id": "s", "notice_type": "termination", "stage": "other", "stage_rank": 0, "lot_key_norm": "1", "title": "某项目中止公告", "published_at": t_same, "observed_at": t_same, "is_content_dup": False, "is_stage_active": True, "is_project_active": True, "is_budget_active": False, "superseded_by_line_id": None, "superseded_reason": None},
    ]
    res_ml = {r["line_id"]: r for r in resolve_cluster_line_activity(ml_rows, excluded_sources=frozenset())}
    assert res_ml["l_c1"]["is_project_active"] is True
    assert res_ml["l_c2"]["is_project_active"] is True

    sl_rows = [
        {"line_id": "l_c1", "fact_id": "ntc_c", "source_id": "s", "notice_type": "candidate", "stage": "candidate", "stage_rank": 1, "lot_key_norm": "1", "title": "某项目候选人公示", "published_at": t_same, "observed_at": t_same, "is_content_dup": False, "is_stage_active": True, "is_project_active": True, "is_budget_active": False, "superseded_by_line_id": None, "superseded_reason": None},
        {"line_id": "l_tm", "fact_id": "ntc_t", "source_id": "s", "notice_type": "termination", "stage": "other", "stage_rank": 0, "lot_key_norm": "1", "title": "某项目中止公告", "published_at": t_same, "observed_at": t_same, "is_content_dup": False, "is_stage_active": True, "is_project_active": True, "is_budget_active": False, "superseded_by_line_id": None, "superseded_reason": None},
    ]
    res_sl = {r["line_id"]: r for r in resolve_cluster_line_activity(sl_rows, excluded_sources=frozenset())}
    assert res_sl["l_c1"]["is_project_active"] is False
    assert res_sl["l_tm"]["is_project_active"] is True


def test_w45b_all_failed_award_sole_live_lot_reopen_and_cjk_hyphen_lots():
    from miaoqia.domain_intelligence.domain.lifecycle import compute_project_stage
    from miaoqia.sdk.fingerprint import extract_explicit_lot_key

    # 1) All-failed award-typed result notice -> stage='failed' (pp_01MAGBBJRZXZSK33SP0KMMMVTQ shape)
    aw_all_failed = {
        "id": "ntc_01W45B000000000000000021",
        "notice_type": "award",
        "title": {"value": "大功率激光手术系统等医疗设备结果公告（采购包2、3）"},
        "published_at": {"value": "2026-12-18T08:00:00Z"},
        "observed_at": "2026-12-18T09:00:00Z",
        "lots": [
            {"lot_key": "2", "ending": {"ending_type": "failed_bid"}},
            {"lot_key": "3", "ending": {"ending_type": "failed_bid"}},
        ],
    }
    assert compute_project_stage([aw_all_failed], merged_lots=[{"lot_key": "2", "status": "failed"}, {"lot_key": "3", "status": "failed"}]) == "failed"

    # 2) Lot 1 awarded + Lot 2 failed + unlabelled Lot 1 future-deadline rebid -> announced (pp_01M9G470P70K5XFYACYZRF40QA shape)
    t_init = {
        "id": "ntc_01W45B000000000000000031",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某中心储备地块看管服务-竞争性磋商公告"},
        "published_at": {"value": "2026-12-08T08:00:00Z"},
        "observed_at": "2026-12-08T09:00:00Z",
        "lots": [{"lot_key": "1"}, {"lot_key": "2"}],
    }
    a_lot1 = {
        "id": "ntc_01W45B000000000000000032",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某中心储备地块看管服务-竞争性磋商成交公告"},
        "published_at": {"value": "2026-12-20T08:00:00Z"},
        "observed_at": "2026-12-20T09:00:00Z",
        "lots": [{"lot_key": "1", "bid_results": [{"is_winner": True, "stage": "award", "bidder": {"name_raw": "甲公司"}}]}],
    }
    f_lot2 = {
        "id": "ntc_01W45B000000000000000033",
        "version": 1,
        "notice_type": "failure",
        "title": {"value": "某中心储备地块看管服务-废标公告"},
        "published_at": {"value": "2026-12-20T08:00:00Z"},
        "observed_at": "2026-12-20T09:00:00Z",
        "lots": [{"lot_key": "2"}],
    }
    t_reopen = {
        "id": "ntc_01W45B000000000000000034",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某中心储备地块看管服务-竞争性磋商公告"},
        "published_at": {"value": "2026-12-21T08:00:00Z"},
        "observed_at": "2026-12-21T09:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2027-01-04T01:30:00Z"}}]}],
    }
    body_reopen = _build_project_body([t_init, a_lot1, f_lot2, t_reopen], "pp_01W45B000000000000000099")
    assert body_reopen["stage"] == "announced"
    st_map = {l["lot_key"]: l["status"] for l in body_reopen["lots"]}
    assert st_map["1"] == "open" and st_map["2"] == "failed"

    # 3) CJK-preceded hyphen lot tags (-1包 / -2包 / -3包), rejecting ASCII GZC-1包 & -1包装
    assert extract_explicit_lot_key("保定市第二医院医疗设备采购项目-1包（二次 ）招标公告") == "seg:1"
    assert extract_explicit_lot_key("保定市第二医院医疗设备采购项目-2包（三次）招标公告") == "seg:2"
    assert extract_explicit_lot_key("保定市第二医院医疗设备采购项目-3包中标公告") == "seg:3"
    assert extract_explicit_lot_key("某项目GZC-1包中标公告") is None
    assert extract_explicit_lot_key("某食品采购项目-1包装中标公告") is None
