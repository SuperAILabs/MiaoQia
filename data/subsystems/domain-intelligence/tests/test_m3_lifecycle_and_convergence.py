"""Unit and Real-PG tests for M3 LifecycleStagePolicy, phantom '1' suppression, multi-brand conservation, and CascadeReconciler."""
from __future__ import annotations
from pathlib import Path as _LegacyPath
import importlib.util as _legacy_ilu

def _load_legacy_resolve_cluster_line_activity():
    _spec = _legacy_ilu.spec_from_file_location("_legacy_line_activity", _LegacyPath(__file__).resolve().parent / "_legacy_line_activity.py")
    assert _spec is not None and _spec.loader is not None
    _mod = _legacy_ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    return _mod.resolve_cluster_line_activity

resolve_cluster_line_activity = _load_legacy_resolve_cluster_line_activity()

from datetime import datetime, timezone
from decimal import Decimal

from miaoqia.contracts import models
from miaoqia.domain_intelligence.application.projects import _build_project_body
from miaoqia.domain_intelligence.domain.award_lines import extract_award_brand_lines, extract_award_lines
from miaoqia.domain_intelligence.domain.lifecycle import LifecycleStagePolicy, compute_project_stage


def _prov(ev_ref: str = "ev_01J00000000000000000000001") -> dict:
    return {"evidence_ref": ev_ref}


def _make_notice(
    ntc_id: str,
    notice_type: str,
    title: str,
    *,
    pub: str = "2026-12-01T08:00:00Z",
    lots: list[dict] | None = None,
    budget: str | None = None,
    award_amount: str | None = None,
    contract: dict | None = None,
) -> dict:
    prov = _prov()
    out: dict = {
        "id": ntc_id,
        "version": 1,
        "schema_version": "1.2.0",
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "source_id": "guangzhou-ggzy",
        "source_key": f"k:{ntc_id}",
        "ordinal": 1,
        "snapshot_ref": "snp_01J00000000000000000000001",
        "revision_ref": "exr_01J00000000000000000000001",
        "rights_tags": ["public:test"],
        "classification": "public",
        "observed_at": pub,
        "recorded_at": pub,
        "published_at": pub,
        "notice_type": notice_type,
        "procurement_category": "works",
        "title": {"value": title, "prov": prov},
        "buyer": {"name_raw": "广州市净水有限公司", "prov": prov},
        "lots": lots or [],
    }
    if budget:
        out["budget"] = {"value": budget, "currency": "CNY", "prov": prov}
    if award_amount:
        out["award_amount"] = {"value": award_amount, "currency": "CNY", "prov": prov}
    if contract is not None:
        out["contract"] = contract
    return out


def test_lifecycle_phantom_lot1_suppressed_and_project_awarded():
    """Mirrors pp_01M9G3GT0F23FW6RQ3VN3K1WMN: 3 named awarded lots + phantom lot '1' tender shell -> awarded."""
    prov = _prov()
    tender = _make_notice(
        "ntc_01J00000000000000000000001",
        "tender",
        "某工程施工总承包招标公告",
        pub="2026-11-01T08:00:00Z",
        lots=[{"lot_key": "1", "name": {"value": "某工程施工总承包", "prov": prov}}],
        budget="16018000",
    )
    awards = [
        _make_notice(
            f"ntc_01J0000000000000000000000{idx}",
            "award",
            f"某工程施工总承包{lot_k}中标结果公告",
            pub="2026-11-20T08:00:00Z",
            lots=[{
                "lot_key": lot_k,
                "name": {"value": lot_k, "prov": prov},
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder": {"name_raw": f"中标单位{lot_k}有限公司", "prov": prov},
                    "price": {"value": "5000000", "currency": "CNY", "prov": prov},
                }],
            }],
        )
        for idx, lot_k in enumerate(("土建A标", "机电B标", "装修C标"), start=2)
    ]
    pp_id = "pp_01J00000000000000000000099"
    proj = _build_project_body([tender, *awards], pp_id)
    assert proj["stage"] == "awarded"
    lot_keys = {l.get("lot_key") for l in (proj.get("lots") or ())}
    assert "1" not in lot_keys
    assert len(proj["lots"]) == 3


def test_lifecycle_epc_utility_sublot_does_not_hijack_title_and_converges():
    """Mirrors pp_01M9BWW9D5VA0QRTGTXX0YA8DJ: EPC design-build + 临时用电 utility award."""
    prov = _prov()
    main_tender = _make_notice(
        "ntc_01J00000000000000000000011",
        "tender",
        "广州市净水工程设计-采购-施工总承包招标公告",
        pub="2026-11-01T08:00:00Z",
        budget="8920000000",
    )
    util_award = _make_notice(
        "ntc_01J00000000000000000000012",
        "award",
        "广州市净水工程-临时用电施工总承包中标公告",
        pub="2026-11-20T08:00:00Z",
        lots=[{
            "lot_key": "临时用电",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "广东电力建设有限公司", "prov": prov},
                "price": {"value": "12000000", "currency": "CNY", "prov": prov},
            }],
        }],
    )
    main_award = _make_notice(
        "ntc_01J00000000000000000000013",
        "award",
        "广州市净水工程设计-采购-施工总承包中标结果公告",
        pub="2026-12-01T08:00:00Z",
        lots=[{
            "lot_key": "施工总承包",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "中国建筑第八工程局有限公司", "prov": prov},
                "price": {"value": "8800000000", "currency": "CNY", "prov": prov},
            }],
        }],
    )
    selected = LifecycleStagePolicy.selected_title_member([util_award, main_tender, main_award])
    assert "临时用电" not in selected["title"]["value"]
    stage = compute_project_stage([main_tender, util_award, main_award])
    assert stage == "awarded"


def test_lifecycle_ancillary_supervision_and_partial_multilot_stay_announced():
    """Mirrors pp_01M91C0K3020V3C485AFX8AZJT (施工+监理) and genuine partial multi-lot."""
    prov = _prov()
    main_tender = _make_notice(
        "ntc_01J00000000000000000000021",
        "tender",
        "某产业园基础设施施工招标公告",
        pub="2026-11-01T08:00:00Z",
    )
    anc_award = _make_notice(
        "ntc_01J00000000000000000000022",
        "award",
        "某产业园基础设施施工监理中标结果公告",
        pub="2026-11-18T08:00:00Z",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "广东工程监理有限公司", "prov": prov},
                "price": {"value": "1200000", "currency": "CNY", "prov": prov},
            }],
        }],
    )
    assert compute_project_stage([main_tender, anc_award]) == "announced"

    # Genuine partial multi-lot: lot 1 awarded, lot 2 still open
    partial_lots = [
        {"lot_key": "1", "status": "awarded"},
        {"lot_key": "2", "status": "open"},
    ]
    lot1_award = _make_notice(
        "ntc_01J00000000000000000000023",
        "award",
        "某医院设备采购项目（标包1）中标公告",
        pub="2026-11-25T08:00:00Z",
        budget="5000000",
        award_amount="1000000",
    )
    main_tender["budget"] = {"value": "5000000", "currency": "CNY", "prov": prov}
    assert compute_project_stage([main_tender, lot1_award], merged_lots=partial_lots) == "announced"


def test_brand_allocation_policy_multi_brand_conservation():
    """Verify multi-brand award_lines extraction conserves total lot award amount without double-counting."""
    prov = _prov()
    fact = _make_notice(
        "ntc_01J00000000000000000000031",
        "award",
        "某三甲医院医学影像及检验设备中标公告",
        lots=[{
            "lot_key": "1",
            "items": [
                {"name": {"value": "彩超", "prov": prov}, "brand": {"value": "迈瑞", "prov": prov}, "total_price": {"value": "600000", "currency": "CNY", "prov": prov}},
                {"name": {"value": "监护仪", "prov": prov}, "brand": {"value": "飞利浦", "prov": prov}, "total_price": {"value": "400000", "currency": "CNY", "prov": prov}},
            ],
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "某医疗供应链有限公司", "prov": prov},
                "price": {"value": "1000000", "currency": "CNY", "prov": prov},
                "awarded_items": [
                    {"name": {"value": "彩超", "prov": prov}, "brand": {"value": "迈瑞", "prov": prov}, "total_price": {"value": "600000", "currency": "CNY", "prov": prov}},
                    {"name": {"value": "监护仪", "prov": prov}, "brand": {"value": "飞利浦", "prov": prov}, "total_price": {"value": "400000", "currency": "CNY", "prov": prov}},
                ],
            }],
        }],
    )
    fact["procurement_category"] = "goods"
    fact["award_amount"] = {"value": "1000000", "currency": "CNY", "prov": prov}
    lines = extract_award_lines(
        fact,
        source_id="guangzhou-ggzy",
        cluster_id="pcl_01J00000000000000000000001",
        project_id="pp_01J00000000000000000000001",
    )
    brand_lines = extract_award_brand_lines(
        fact,
        source_id="guangzhou-ggzy",
        cluster_id="pcl_01J00000000000000000000001",
        project_id="pp_01J00000000000000000000001",
        outcome_rows=lines,
    )
    assert len(lines) == 1
    assert len(brand_lines) == 2
    brand_sum = sum(Decimal(str(b["award_amount_cny"])) for b in brand_lines)
    assert brand_sum == Decimal("1000000")


def test_contract_with_same_day_termination_and_retender_reopens_to_announced():
    from miaoqia.domain_intelligence.domain.lifecycle import compute_project_stage

    members = [
        {
            "id": "ntc_1",
            "notice_type": "tender",
            "title": {"value": "某医院设备采购项目竞争性谈判公告"},
            "published_at": {"value": "2026-11-27T00:00:00+08:00"},
        },
        {
            "id": "ntc_2",
            "notice_type": "contract",
            "title": {"value": "某医院设备采购项目第二包合同公告"},
            "published_at": {"value": "2026-11-27T00:00:00+08:00"},
        },
        {
            "id": "ntc_3",
            "notice_type": "termination",
            "title": {"value": "某医院设备采购项目（第二包）终止公告"},
            "published_at": {"value": "2026-12-04T00:00:00+08:00"},
        },
        {
            "id": "ntc_4",
            "notice_type": "tender",
            "title": {"value": "某医院设备采购项目（二次）竞争性谈判公告"},
            "published_at": {"value": "2026-12-04T00:00:00+08:00"},
        },
    ]
    assert compute_project_stage(members) == "announced"

    # A genuine post-reopen contract/termination keeps stage terminal ('contracted').
    members_closed = [
        *members,
        {
            "id": "ntc_5",
            "notice_type": "termination",
            "title": {"value": "某医院设备采购项目（二次）终止公告"},
            "published_at": {"value": "2026-12-04T00:00:00+08:00"},
        },
    ]
    assert compute_project_stage(members_closed) == "contracted"

    members_later_term = [
        *members,
        {
            "id": "ntc_6",
            "notice_type": "failure",
            "title": {"value": "某医院设备采购项目废标公告"},
            "published_at": {"value": "2026-12-06T00:00:00+08:00"},
        },
    ]
    assert compute_project_stage(members_later_term) == "contracted"


def test_contract_with_earlier_observed_tender_termination_and_retender_reopens_to_announced():
    from miaoqia.domain_intelligence.domain.lifecycle import compute_project_stage

    members = [
        {
            "id": "ntc_r1_contract",
            "notice_type": "contract",
            "title": {"value": "某医院设备采购项目第二包合同公告"},
            "published_at": {"value": "2026-11-26T16:00:00Z"},
        },
        {
            "id": "ntc_r1_tender",
            "notice_type": "tender",
            "title": {"value": "某医院设备采购项目竞争性谈判公告"},
            "published_at": None,
            "observed_at": "2026-11-27T08:21:34Z",
            "lots": [
                {
                    "lot_key": "1",
                    "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-01T01:30:00Z"}}],
                }
            ],
        },
        {
            "id": "ntc_r1_term",
            "notice_type": "termination",
            "title": {"value": "某医院设备采购项目第二包终止公告"},
            "published_at": {"value": "2026-12-04T03:04:36Z"},
        },
        {
            "id": "ntc_r1_fail",
            "notice_type": "failure",
            "title": {"value": "某医院设备采购项目第三包废标公告"},
            "published_at": {"value": "2026-12-04T03:04:36Z"},
        },
        {
            "id": "ntc_r2_tender",
            "notice_type": "tender",
            "title": {"value": "某医院设备采购项目（二次）竞争性谈判公告"},
            "published_at": {"value": "2026-12-04T09:19:08Z"},
        },
    ]
    assert compute_project_stage(members) == "announced"

    members_reclosed = [
        *members,
        {
            "id": "ntc_r2_term",
            "notice_type": "termination",
            "title": {"value": "某医院设备采购项目（二次）终止公告"},
            "published_at": {"value": "2026-12-05T00:00:00Z"},
        },
    ]
    assert compute_project_stage(members_reclosed) == "contracted"


def test_batch5_lifecycle_terminal_and_reopen_parity():
    from miaoqia.domain_intelligence.domain.lifecycle import compute_project_stage

    # 1) Project-wide termination/failure closes multi-lot open tender
    proj_term_members = [
        {"id": "ntc_t1", "notice_type": "tender", "title": {"value": "某医院宣传项目竞争性磋商公告"}, "published_at": {"value": "2026-11-20T00:00:00Z"}, "lots": [{"lot_key": "1"}, {"lot_key": "2"}]},
        {"id": "ntc_f1", "notice_type": "failure", "title": {"value": "某医院宣传项目终止公告"}, "published_at": {"value": "2026-12-18T00:00:00Z"}, "lots": [{"lot_key": "1"}]},
    ]
    merged_open = [{"lot_key": "1", "status": "open"}, {"lot_key": "2", "status": "open"}]
    assert compute_project_stage(proj_term_members, merged_lots=merged_open) == "failed"

    # Lot-scoped termination on multi-lot project preserves other open lot
    lot_term_members = [
        {"id": "ntc_t2", "notice_type": "tender", "title": {"value": "某多包项目公告"}, "published_at": {"value": "2026-11-20T00:00:00Z"}, "lots": [{"lot_key": "1"}, {"lot_key": "2"}]},
        {"id": "ntc_f2", "notice_type": "failure", "title": {"value": "某多包项目（第二包）废标公告"}, "published_at": {"value": "2026-12-18T00:00:00Z"}, "lots": [{"lot_key": "2"}]},
    ]
    assert compute_project_stage(lot_term_members, merged_lots=merged_open) == "announced"

    # 2) Single-lot post-award failure with lots=[] -> failed
    aw_fail = [
        {"id": "ntc_aw", "notice_type": "award", "title": {"value": "某暖气改造项目中标结果公告"}, "published_at": {"value": "2026-12-01T00:00:00Z"}, "lots": [{"lot_key": "1"}]},
        {"id": "ntc_fl", "notice_type": "failure", "title": {"value": "某暖气改造项目废标公告"}, "published_at": {"value": "2026-12-10T00:00:00Z"}, "lots": []},
    ]
    assert compute_project_stage(aw_fail, merged_lots=[{"lot_key": "1", "status": "awarded"}]) == "failed"

    # 3) Same-day Round-2 rebid tender observed BEFORE Round-1 failure still reopens to announced
    same_day_reopen = [
        {"id": "ntc_r2", "notice_type": "tender", "title": {"value": "某质谱系统项目第2次公开招标公告"}, "published_at": {"value": "2026-12-04T00:00:00Z"}, "observed_at": "2026-12-05T00:59:16Z"},
        {"id": "ntc_r1_fail", "notice_type": "failure", "title": {"value": "某质谱系统项目第1次终止公告"}, "published_at": {"value": "2026-12-04T00:00:00Z"}, "observed_at": "2026-12-06T11:07:18Z"},
    ]
    assert compute_project_stage(same_day_reopen) == "announced"

    # 4) Undated 四次 tender observed after undated 三次 termination reopens to announced
    undated_reopen = [
        {"id": "ntc_u_term", "notice_type": "termination", "title": {"value": "某设备采购项目五包（三次）终止公告"}, "observed_at": "2026-11-30T17:44:26Z", "lots": [{"lot_key": "5"}]},
        {"id": "ntc_u_t4", "notice_type": "tender", "title": {"value": "某设备采购项目五包（四次）公开招标公告"}, "observed_at": "2026-12-07T12:05:00Z", "lots": [{"lot_key": "5"}]},
    ]
    assert compute_project_stage(undated_reopen) == "announced"

    # 5) Lot-scoped failure (lot=2) with same-day candidate on lot=1 -> candidate_published
    cand_lot_fail = [
        {"id": "ntc_c1", "notice_type": "candidate", "title": {"value": "某配送服务项目标段1中标候选人公示"}, "published_at": {"value": "2026-11-18T16:30:00Z"}, "lots": [{"lot_key": "1"}]},
        {"id": "ntc_f2", "notice_type": "failure", "title": {"value": "某配送服务项目标段2废标公告"}, "published_at": {"value": "2026-11-18T16:34:00Z"}, "lots": [{"lot_key": "2"}]},
    ]
    assert compute_project_stage(cand_lot_fail, merged_lots=[{"lot_key": "2", "status": "failed"}]) == "candidate_published"


def test_batch6_lifecycle_amend_portal_date_and_cst_parity():
    from miaoqia.domain_intelligence.domain.lifecycle import compute_project_stage

    # 1) amendment titled 成交结果更正公告 followed by later failure -> failed
    res_amend_fail = [
        {"id": "ntc_ra", "notice_type": "amendment", "title": {"value": "某无人警局设备采购项目成交结果更正公告"}, "published_at": {"value": "2026-11-24T00:00:00Z"}, "lots": [{"lot_key": "1"}]},
        {"id": "ntc_rf", "notice_type": "failure", "title": {"value": "某无人警局设备采购项目废标公告"}, "published_at": {"value": "2026-12-04T00:00:00Z"}, "lots": [{"lot_key": "1"}]},
    ]
    assert compute_project_stage(res_amend_fail, merged_lots=[]) == "failed"

    # 2) _portal_published_at parity: pp_01M91CM1 same-day 二次 rebid vs failure (obs reversed)
    cm1 = [
        {"id": "t1", "notice_type": "tender", "title": {"value": "灌溉水渠项目磋商公告"}, "published_at": {"value": "2026-11-16T12:31:00Z"}, "observed_at": "2026-12-15T05:09:50Z"},
        {"id": "t2", "notice_type": "tender", "title": {"value": "灌溉水渠项目二次竞争性磋商公告"}, "published_at": None, "_portal_published_at": "2026-11-29T16:00:00Z", "observed_at": "2026-11-30T11:13:18Z"},
        {"id": "f1", "notice_type": "failure", "title": {"value": "灌溉水渠项目废标公告"}, "published_at": None, "_portal_published_at": "2026-11-29T16:00:00Z", "observed_at": "2026-11-30T11:23:08Z"},
    ]
    assert compute_project_stage(cm1) == "announced"

    # 3) _portal_published_at parity: pp_01M9FAJV 第三次 > 第二次 failure
    fajv = [
        {"id": "f2", "notice_type": "failure", "title": {"value": "餐厨毛油销售（第二次）流标公示"}, "published_at": {"value": "2026-12-01T16:00:00Z"}, "observed_at": "2026-12-02T08:54:25Z"},
        {"id": "t3", "notice_type": "tender", "title": {"value": "餐厨毛油销售（第三次）招标公告"}, "published_at": None, "_portal_published_at": "2026-12-03T16:00:00Z", "observed_at": "2026-12-04T10:55:42Z"},
    ]
    assert compute_project_stage(fajv) == "announced"

    # 4) _portal_published_at parity: pp_01M9SRJY undated tender after undated failure
    srjy = [
        {"id": "f", "notice_type": "failure", "title": {"value": "农村安全饮水水质检测项目竞争性磋商的废标公告"}, "published_at": None, "_portal_published_at": "2026-12-13T16:00:00Z", "observed_at": "2026-12-14T07:51:58Z"},
        {"id": "t", "notice_type": "tender", "title": {"value": "农村安全饮水水质检测项目竞争性磋商公告"}, "published_at": None, "_portal_published_at": "2026-12-17T16:00:00Z", "observed_at": "2026-12-17T17:41:46Z"},
    ]
    assert compute_project_stage(srjy) == "announced"

    # 5) _portal_published_at parity: pp_01M9G35K failure after award (obs reversed)
    g35k = [
        {"id": "a1", "notice_type": "award", "title": {"value": "交通基础设施项目结果公告"}, "published_at": None, "_portal_published_at": "2026-10-26T16:00:00Z", "observed_at": "2026-12-10T20:04:18Z"},
        {"id": "f1", "notice_type": "failure", "title": {"value": "交通基础设施项目废标公告"}, "published_at": None, "_portal_published_at": "2026-11-03T16:00:00Z", "observed_at": "2026-12-07T17:39:53Z"},
    ]
    assert compute_project_stage(g35k, merged_lots=[{"lot_key": "1", "status": "awarded"}]) == "failed"

    # 6) Single-lot scoped tender (with 4-row table) + termination of same lot -> terminated (pp_01M91CSB)
    csb = [
        {"id": "t1", "notice_type": "tender", "title": {"value": "回流数据对接服务项目-标包一询比公告"}, "published_at": {"value": "2026-11-29T15:24:00Z"}, "lots": [{"lot_key": "1"}, {"lot_key": "2"}, {"lot_key": "3"}, {"lot_key": "4"}]},
        {"id": "tm", "notice_type": "termination", "title": {"value": "回流数据对接服务项目-标包一询比终止公告"}, "published_at": {"value": "2026-12-03T09:16:00Z"}, "lots": [{"lot_key": "1"}]},
    ]
    assert compute_project_stage(csb, merged_lots=[{"lot_key": "1", "status": "terminated"}, {"lot_key": "2", "status": "open"}]) == "terminated"

    # 7) CST day boundary + single surviving candidate real lot (pp_01M9X23Z)
    x23z = [
        {"id": "c2", "notice_type": "candidate", "title": {"value": "智慧监测服务采购项目成交候选人公示"}, "published_at": {"value": "2026-12-14T16:00:00Z"}, "lots": [{"lot_key": "2"}]},
        {"id": "f1", "notice_type": "failure", "title": {"value": "智慧监测服务采购项目（标包1）第一次询比失败公示"}, "published_at": {"value": "2026-12-15T14:26:00Z"}, "lots": [{"lot_key": "1"}]},
    ]
    assert compute_project_stage(x23z, merged_lots=[{"lot_key": "2", "status": "candidate_published"}]) == "candidate_published"

    # 8) has_prior_round=True (split_active_round advanced round_idx=1) reopens same-day 二次 tender (pp_01M91CM1)
    cm1_r2 = [
        {"id": "t2", "notice_type": "tender", "title": {"value": "灌溉水渠项目二次竞争性磋商公告"}, "published_at": None, "_portal_published_at": "2026-11-29T16:00:00Z", "observed_at": "2026-11-30T11:13:18Z"},
        {"id": "f1", "notice_type": "failure", "title": {"value": "灌溉水渠项目废标公告"}, "published_at": None, "_portal_published_at": "2026-11-29T16:00:00Z", "observed_at": "2026-11-30T11:23:08Z"},
    ]
    assert compute_project_stage(cm1_r2, has_prior_round=True) == "announced"

    # 9) Non-rebid post-award contract amendment after partial-lot termination stays in Round 0 -> awarded (pp_01M9DB6A)
    from miaoqia.domain_intelligence.domain.lifecycle import split_active_round

    db6a = [
        {"id": "ntc_t0", "notice_type": "tender", "title": {"value": "[磋商]社保、企业与电子数据审计项目审计服务采购项目竞争性磋商公告"}, "published_at": {"value": "2026-11-26T16:00:00Z"}, "observed_at": "2026-12-13T21:16:30Z", "lots": [{"lot_key": "1"}, {"lot_key": "2"}, {"lot_key": "3"}]},
        {"id": "ntc_t3", "notice_type": "tender", "title": {"value": "[磋商]社保、企业与电子数据审计项目审计服务采购项目03包竞争性磋商公告"}, "published_at": {"value": "2026-12-08T16:00:00Z"}, "observed_at": "2026-12-09T12:07:00Z", "lots": [{"lot_key": "3"}]},
        {"id": "ntc_a12", "notice_type": "award", "title": {"value": "社保、企业与电子数据审计项目审计服务采购项目01包、02包成交公告"}, "published_at": {"value": "2026-12-08T16:00:00Z"}, "observed_at": "2026-12-09T12:38:58Z", "lots": [{"lot_key": "1"}]},
        {"id": "ntc_f3", "notice_type": "failure", "title": {"value": "社保、企业与电子数据审计项目审计服务采购项目03包终止公告"}, "published_at": {"value": "2026-12-08T16:00:00Z"}, "observed_at": "2026-12-09T12:39:01Z", "lots": [{"lot_key": "3"}]},
        {"id": "ntc_am", "notice_type": "amendment", "title": {"value": "[更正]社保、企业与电子数据审计项目审计服务采购项目政府采购合同变更公告"}, "published_at": None, "_portal_published_at": "2026-12-15T16:00:00Z", "observed_at": "2026-12-16T04:59:33Z", "lots": [{"lot_key": "1"}]},
    ]
    r_idx, active_m = split_active_round(db6a)
    assert r_idx == 0
    assert compute_project_stage(active_m) == "awarded"

    # 10) Earlier lot-1 candidate stays active despite later lot-scoped 005标段 failure (pp_01M9K324)
    k324 = [
        {"id": "ntc_c1", "notice_type": "candidate", "title": {"value": "财务中介机构备选库招标项目-中标候选人公示"}, "published_at": {"value": "2026-12-11T09:50:00Z"}, "lots": [{"lot_key": "1"}]},
        {"id": "ntc_f5", "notice_type": "failure", "title": {"value": "财务中介机构备选库招标项目【重新招标】005标段 产权交易机构-流标公告"}, "published_at": {"value": "2026-12-21T07:54:00Z"}, "lots": [{"lot_key": "5"}]},
    ]
    assert compute_project_stage(k324, merged_lots=[{"lot_key": "5", "status": "failed"}]) == "candidate_published"


def test_batch_a_lot_suffix_and_voided_status():
    from miaoqia.sdk.title_parser import normalize_subproject_stem
    from miaoqia.domain_intelligence.domain.lifecycle import derive_lot_status
    from miaoqia.domain_intelligence.domain.award_lines import extract_award_lines
    from miaoqia.domain_intelligence.domain.notice_projection import _derive_award_amount_cny

    # 1) Trailing /标段 suffix strips cleanly so open/awarded sub-lots merge
    assert normalize_subproject_stem("西侧生态工程施工/标段") == "西侧生态工程施工"
    assert normalize_subproject_stem("东侧管网改造／标包") == "东侧管网改造"

    # 2) ending_type="voided" resolves lot status to "failed"
    assert derive_lot_status([], lot_ending={"ending_type": "voided"}) == "failed"

    # 3) Voided lot never emits award lines and never inherits notice_award_cny
    award_fact = {
        "id": "ntc_01TESTVOID0000000000000001",
        "version": 1,
        "notice_type": "award",
        "observed_at": "2026-12-10T01:00:00Z",
        "recorded_at": "2026-12-10T01:05:00Z",
        "title": {"value": "测试多标包设备采购中标公告", "prov": {"evidence_ref": "ev_01"}},
        "award_amount": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": "ev_02"}},
        "lots": [
            {
                "lot_key": "1",
                "name": {"value": "第1包"},
                "ending": {"ending_type": "voided", "lot_keys": ["1"]},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "测试中标公司A"},
                        "price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": "ev_03"}},
                        "price_kind": "total",
                    }
                ],
            },
            {
                "lot_key": "2",
                "name": {"value": "第2包"},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "测试中标公司A"},
                        "price": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": "ev_03"}},
                        "price_kind": "total",
                    }
                ],
            },
        ],
    }
    rows = extract_award_lines(award_fact, source_id="ccgp", cluster_id="pcl_01", project_id="pp_01")
    assert [r["lot_key_norm"] for r in rows] == ["2"]
    assert _derive_award_amount_cny(award_fact) == Decimal("1000000")

    # 4) Same-notice single-winner clone across distinct lot keys collapses to 1 active row
    from datetime import datetime, timezone
    pub = datetime(2026, 12, 10, tzinfo=timezone.utc)
    cloned = [
        {
            "line_id": "al_1", "fact_id": "ntc_c", "source_id": "ccgp", "stage": "award", "stage_rank": 2,
            "lot_key_norm": "1", "lot_name": "分包1", "is_lead": True, "winner_name": "克隆供应商有限公司",
            "lot_amount_cny": Decimal("500000"), "effective_amount_cny": Decimal("500000"),
            "amount_evidence_ref": "ev_same", "published_at": pub,
        },
        {
            "line_id": "al_2", "fact_id": "ntc_c", "source_id": "ccgp", "stage": "award", "stage_rank": 2,
            "lot_key_norm": "2", "lot_name": "分包2", "is_lead": True, "winner_name": "克隆供应商有限公司",
            "lot_amount_cny": Decimal("500000"), "effective_amount_cny": Decimal("500000"),
            "amount_evidence_ref": "ev_same", "published_at": pub,
        },
    ]
    res = resolve_cluster_line_activity(cloned)
    active = [r for r in res if r["is_project_active"]]
    assert len(active) == 1
    assert active[0]["lot_key_norm"] == "2"
    inactive = [r for r in res if not r["is_project_active"]]
    assert inactive[0]["superseded_reason"] == "same_stage_duplicate"

    # 5) Same-province exact high-entropy code (>=8 chars) stitches across cities (e.g. 340100 vs 340700)
    from miaoqia.domain_intelligence.application.projects import _is_project_compatible_for_stitch
    prev_p = {
        "classification": "public",
        "rights_tags": ["public:anhui-ggzy-construction"],
        "project_code": {"value": "2026BFAGZ51397"},
        "title": {"value": "铜陵至商城高速公路房建工程施工招标公告"},
        "buyer": {"name_raw": "合肥交投合桐高速公路有限公司"},
        "location": {"code": "340100"},
        "published_at": {"value": "2026-11-20T08:00:00Z"},
    }
    next_n = {
        "classification": "public",
        "rights_tags": ["public:hefei-ggzy-engineer"],
        "project_code": {"value": "2026BFAGZ51397"},
        "title": {"value": "铜陵至商城高速公路房建工程施工中标结果公示"},
        "buyer": {"name_raw": "合肥交投合桐高速公路有限公司"},
        "location": {"code": "340700"},
        "published_at": {"value": "2026-12-05T08:00:00Z"},
    }
    assert _is_project_compatible_for_stitch(
        prev_p, next_n, notice_scope="main", notice_sub=None, max_days=365.0, allow_cross_source_public=True,
    ) is True
    # Cross-province with same HE code remains rejected
    other_prov_n = {
        **next_n,
        "rights_tags": ["public:zhejiang-ggzy"],
        "location": {"code": "330100", "name_raw": "杭州市"},
    }
    assert _is_project_compatible_for_stitch(
        prev_p, other_prov_n, notice_scope="main", notice_sub=None, max_days=365.0, allow_cross_source_public=True,
    ) is False


def test_r34_batch_e0_phantom_candidate_published_lots():
    """Phantom unpartitioned 1:candidate_published alongside awarded real/all lots resolves to awarded."""
    base_members = [
        {"id": "ntc_a1", "notice_type": "award", "title": {"value": "测试多标包设备采购中标公告"}},
    ]
    assert compute_project_stage(
        base_members,
        merged_lots=[
            {"lot_key": "1", "status": "candidate_published"},
            {"lot_key": "标包1", "status": "awarded"},
            {"lot_key": "标包2", "status": "awarded"},
        ],
    ) == "awarded"
    assert compute_project_stage(
        base_members,
        merged_lots=[
            {"lot_key": "all", "status": "awarded"},
            {"lot_key": "1", "status": "candidate_published"},
            {"lot_key": "D4113031303000016001002", "status": "candidate_published"},
        ],
    ) == "awarded"
    # Genuine partial multi-lot remains candidate_published
    partial_members = [
        {"id": "ntc_a2", "notice_type": "award", "title": {"value": "测试多标包设备采购中标公告"}},
        {"id": "ntc_c2", "notice_type": "candidate", "title": {"value": "测试多标包设备采购候选人公示"}},
    ]
    assert compute_project_stage(
        partial_members,
        merged_lots=[
            {"lot_key": "seg:1", "status": "awarded"},
            {"lot_key": "phase:1", "status": "candidate_published"},
        ],
    ) == "candidate_published"


def test_r34_batch_e1_structural_closures():
    """Verify all Batch E1 structural closures with zero new regexes."""
    from datetime import datetime, timezone
    from miaoqia.domain_intelligence.application.backfill import _is_same_project_for_consolidation
    from miaoqia.domain_intelligence.application.projects import _is_project_compatible_for_stitch
    from miaoqia.domain_intelligence.domain.notice_projection import extract_notice_current

    # 1) notice_code fallback + same raw location cross-source exact HE stitch + central-vs-provincial HE stitch
    prev_nc = {
        "classification": "public",
        "rights_tags": ["public:beijing-ggzy"],
        "notice_code": {"value": "105F0SG202600048"},
        "title": {"value": "朝阳区平房乡黄杉木店道路及配套工程中标候选人公示"},
        "buyer": {"name_raw": "北京市朝阳区新经纬土地开发有限责任公司"},
        "location": {"code": "230108", "name_raw": "平房区"},
        "published_at": {"value": "2026-12-15T00:00:00+08:00"},
    }
    next_nat = {
        "classification": "public",
        "rights_tags": ["public:national-public-resources"],
        "project_code": {"value": "105F0SG202600048"},
        "title": {"value": "朝阳区平房乡黄杉木店道路及配套工程中标候选人公示"},
        "buyer": {"name_raw": "北京市朝阳区新经纬土地开发有限责任公司"},
        "location": {"code": "230108", "name_raw": "平房区"},
        "published_at": {"value": "2026-12-15T16:52:00+08:00"},
    }
    assert _is_project_compatible_for_stitch(
        prev_nc, next_nat, notice_scope="main", notice_sub=None, max_days=365.0, allow_cross_source_public=True,
    ) is True

    # Same-source central (100000) vs provincial (320321) exact HE code
    prev_central = {
        "classification": "public",
        "rights_tags": ["public:china-tower-cg"],
        "project_code": {"value": "JSZB-2026-20540"},
        "title": {"value": "中国铁塔2026年至2027年无源室分监控产品招标公告"},
        "buyer": {"name_raw": "中国铁塔股份有限公司"},
        "location": {"code": "100000"},
        "published_at": {"value": "2026-11-10T00:00:00+08:00"},
    }
    next_prov = {
        **prev_central,
        "location": {"code": "320321"},
        "published_at": {"value": "2026-11-25T00:00:00+08:00"},
    }
    assert _is_project_compatible_for_stitch(
        prev_central, next_prov, notice_scope="main", notice_sub=None, max_days=365.0, allow_cross_source_public=False,
    ) is True

    # 2) Short identical & short contained core titles in _is_same_project_for_consolidation
    t_short = {
        "project_code": {"value": "11010526210200032753-XM001"},
        "title": {"value": "担架工项目公开招标公告更正公告"},
    }
    n_short = {
        "project_code": {"value": "11010526210200032753-XM001"},
        "title": {"value": "[朝阳区]担架工项目公开招标公告更正公告"},
    }
    assert _is_same_project_for_consolidation(t_short, n_short, notice_core_title=None, match_rule="exact_code") is True

    t_disj = {"project_code": {"value": "CGXM-SD10070140-2026120654"}, "title": {"value": "中盐化工wrj202612080074螺栓"}}
    n_disj = {"project_code": {"value": "CGXM-SD10070140-2026120654"}, "title": {"value": "中盐化工wrj202612080076防坠器"}}
    assert _is_same_project_for_consolidation(t_disj, n_disj, notice_core_title=None, match_rule="exact_code") is False

    # 3) Project-wide failure supersedes multi-lot active tenders/awards
    d1 = datetime(2026, 11, 30, tzinfo=timezone.utc)
    d2 = datetime(2026, 12, 18, tzinfo=timezone.utc)
    ml_fail = [
        {
            "line_id": "al_t2", "fact_id": "ntc_t", "source_id": "s", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
            "lot_key_norm": "2", "title": "某项目招标公告", "published_at": d1, "observed_at": d1,
        },
        {
            "line_id": "al_t3", "fact_id": "ntc_t", "source_id": "s", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
            "lot_key_norm": "3", "title": "某项目招标公告", "published_at": d1, "observed_at": d1,
        },
        {
            "line_id": "al_f1", "fact_id": "ntc_f", "source_id": "s", "notice_type": "failure", "stage": "other", "stage_rank": -1,
            "lot_key_norm": "1", "title": "某项目流标公告", "published_at": d2, "observed_at": d2,
        },
    ]
    res_ml = resolve_cluster_line_activity(ml_fail)
    assert [r["line_id"] for r in res_ml if r["is_project_active"]] == ["al_f1"]
    assert all(r["superseded_reason"] == "terminated_or_failed" for r in res_ml if r["line_id"] in ("al_t2", "al_t3"))

    # 4) Same-day rebid observed strictly BEFORE failure (no prior non-term) stays failed
    d_same = datetime(2026, 12, 9, tzinfo=timezone.utc)
    o_early = datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc)
    o_late = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
    sd_fail = [
        {
            "line_id": "al_rb", "fact_id": "ntc_rb", "source_id": "s", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
            "lot_key_norm": "1", "title": "某医院CT采购项目（二次）公开招标公告", "published_at": d_same, "observed_at": o_early,
        },
        {
            "line_id": "al_fl", "fact_id": "ntc_fl", "source_id": "s", "notice_type": "failure", "stage": "other", "stage_rank": -1,
            "lot_key_norm": "1", "title": "某医院CT采购项目废标公告", "published_at": d_same, "observed_at": o_late,
        },
    ]
    res_sd = resolve_cluster_line_activity(sd_fail)
    assert [r["line_id"] for r in res_sd if r["is_project_active"]] == ["al_fl"]

    # 5) extract_notice_current inherits categories from extract_search_metadata_fields
    proj_med = extract_notice_current(
        {
            "id": "ntc_01MED000000000000000000001",
            "version": 1,
            "notice_type": "tender",
            "observed_at": "2026-12-21T01:00:00Z",
            "recorded_at": "2026-12-21T01:00:00Z",
            "title": {"value": "浙江国际招投标有限公司关于嘉兴市秀洲区王江泾医院中央监护系统（1拖16）的公开招标公告"},
        },
        source_id="zhejiang-government-procurement",
    )
    assert "medical_equipment" in proj_med["categories"]

    # 6) Batch E2: same-day rebid mirror observed AFTER failure reopens even when earlier mirror won dedup
    o_mid = datetime(2026, 12, 10, 19, 30, tzinfo=timezone.utc)
    sd_mirror = [
        {
            "line_id": "al_rb_early", "fact_id": "ntc_rb_a", "source_id": "s1", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
            "lot_key_norm": "3", "title": "某项目03包公开招标公告（重新招标）", "published_at": d_same, "observed_at": o_early,
        },
        {
            "line_id": "al_rb_late", "fact_id": "ntc_rb_b", "source_id": "s2", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
            "lot_key_norm": "3", "title": "[区]某项目03包公开招标公告（重新招标）", "published_at": d_same, "observed_at": o_late,
        },
        {
            "line_id": "al_fl_mid", "fact_id": "ntc_fl_m", "source_id": "s1", "notice_type": "failure", "stage": "other", "stage_rank": -1,
            "lot_key_norm": "3", "title": "某项目03包废标公告", "published_at": d_same, "observed_at": o_mid,
        },
    ]
    res_mir = resolve_cluster_line_activity(sd_mirror)
    assert any(r["is_project_active"] and r["stage"] == "tender" for r in res_mir)
    assert not any(r["is_project_active"] and r["notice_type"] == "failure" for r in res_mir)

    # 7) Batch E2: lot-scoped termination (2标段终止公告) never supersedes Lot-1 tender
    lot_iso = [
        {
            "line_id": "al_l1", "fact_id": "ntc_l1", "source_id": "s1", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
            "lot_key_norm": "1", "title": "某高压线路迁改项目施工招标公告", "published_at": d1, "observed_at": d1,
        },
        {
            "line_id": "al_l2_term", "fact_id": "ntc_l2", "source_id": "s1", "notice_type": "termination", "stage": "other", "stage_rank": -1,
            "lot_key_norm": "2", "title": "某高压线路迁改项目2标段终止公告", "published_at": d2, "observed_at": d2,
        },
    ]
    res_iso = resolve_cluster_line_activity(lot_iso)
    assert {r["line_id"] for r in res_iso if r["is_project_active"]} == {"al_l1", "al_l2_term"}


def test_batch_f_p01_partial_rebid_and_p02_award_conservation():
    """Batch F regressions: multi-lot partial rebid preservation, implicit lot 1 split, single-lot reopen parity, and award conservation."""
    from decimal import Decimal
    from miaoqia.domain_intelligence.application.projects import _build_project_body
    from miaoqia.domain_intelligence.domain.award_lines import extract_award_lines

    # 1) Multi-lot partial rebid (pp_01M91C06349S9SVYVX0N2XBJP8 shape): untagged (二次) tender MUST NOT wipe awarded lots 2/3/4
    m_tender = {
        "id": "ntc_01BF0000000000000000000001",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某研究院2026年专用仪器设备采购（第一批）公开招标公告"},
        "published_at": {"value": "2026-11-10T00:00:00Z"},
        "observed_at": "2026-11-10T01:00:00Z",
        "lots": [{"lot_key": str(i)} for i in (1, 2, 3, 4)],
    }
    m_award = {
        "id": "ntc_01BF0000000000000000000002",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某研究院2026年专用仪器设备采购（第一批）结果公告（采购包2、3、4）"},
        "published_at": {"value": "2026-12-03T00:00:00Z"},
        "observed_at": "2026-12-03T01:00:00Z",
        "lots": [
            {"lot_key": "2", "award_amount": {"value": "1590000", "currency": "CNY"}, "winners": [{"bidder": {"name_raw": "甲公司"}, "price": {"value": "1590000", "currency": "CNY"}}]},
            {"lot_key": "3", "award_amount": {"value": "1399960", "currency": "CNY"}, "winners": [{"bidder": {"name_raw": "乙公司"}, "price": {"value": "1399960", "currency": "CNY"}}]},
            {"lot_key": "4", "award_amount": {"value": "1749000", "currency": "CNY"}, "winners": [{"bidder": {"name_raw": "丙公司"}, "price": {"value": "1749000", "currency": "CNY"}}]},
        ],
    }
    m_rebid = {
        "id": "ntc_01BF0000000000000000000003",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某研究院2026年专用仪器设备采购（第一批）(二次)公开招标公告"},
        "published_at": {"value": "2026-12-16T00:00:00Z"},
        "observed_at": "2026-12-16T01:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2027-01-10T01:00:00Z"}}]}],
    }
    body_multi = _build_project_body([m_tender, m_award, m_rebid], "pp_01BF0000000000000000000001")
    assert body_multi["lots"], "untagged partial rebid must never wipe awarded lots into lots=[]"
    lot_statuses = {l["lot_key"]: l["status"] for l in body_multi["lots"]}
    assert lot_statuses.get("2") == "awarded"
    assert lot_statuses.get("3") == "awarded"
    assert lot_statuses.get("4") == "awarded"
    assert lot_statuses.get("1") == "open"

    # 2) Implicit lot 1 award + explicit 标项二重新采购 (pp_01M98R9X6S1EEENNGQ30KMCGB1 shape)
    p_t1 = {
        "id": "ntc_01BF0000000000000000000011",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某区人民政府复议应诉法律服务项目竞争性磋商公告"},
        "published_at": {"value": "2026-11-20T00:00:00Z"},
        "observed_at": "2026-11-20T01:00:00Z",
        "lots": [{"lot_key": "1"}],
    }
    p_a1 = {
        "id": "ntc_01BF0000000000000000000012",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某区人民政府复议应诉法律服务项目中标(成交)结果公告"},
        "published_at": {"value": "2026-12-04T00:00:00Z"},
        "observed_at": "2026-12-04T01:00:00Z",
        "lots": [{"lot_key": "1", "winners": [{"bidder": {"name_raw": "丁律所"}}]}],
    }
    p_t2 = {
        "id": "ntc_01BF0000000000000000000013",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某区人民政府复议应诉法律服务项目（标项二重新采购）竞争性磋商公告"},
        "published_at": {"value": "2026-12-07T00:00:00Z"},
        "observed_at": "2026-12-07T01:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-18T01:30:00Z"}}]}],
    }
    body_imp = _build_project_body([p_t1, p_a1, p_t2], "pp_01BF0000000000000000000002")
    assert len(body_imp["lots"]) == 2
    assert {l["status"] for l in body_imp["lots"]} == {"awarded", "open"}

    # 3) Single-lot retender after award supersedes Round-1 award in award_lines
    d_t1 = datetime(2026, 11, 9, 0, 0, tzinfo=timezone.utc)
    d_a1 = datetime(2026, 12, 17, 9, 46, tzinfo=timezone.utc)
    d_t2 = datetime(2026, 12, 21, 2, 27, tzinfo=timezone.utc)
    reopen_lines = [
        {
            "line_id": "al_t1", "fact_id": "ntc_t1", "source_id": "s1", "notice_type": "tender",
            "stage": "tender", "stage_rank": 0, "lot_key_norm": "1",
            "title": "某监管数据服务公开招标公告", "published_at": d_t1, "observed_at": d_t1,
            "budget_cny": Decimal("2725000"),
        },
        {
            "line_id": "al_a1", "fact_id": "ntc_a1", "source_id": "s1", "notice_type": "award",
            "stage": "award", "stage_rank": 2, "lot_key_norm": "1",
            "title": "某监管数据服务结果公告（采购包1）", "published_at": d_a1, "observed_at": d_a1,
        },
        {
            "line_id": "al_t2", "fact_id": "ntc_t2", "source_id": "s1", "notice_type": "tender",
            "stage": "tender", "stage_rank": 0, "lot_key_norm": "1",
            "title": "某监管数据服务(二次)公开招标公告", "published_at": d_t2, "observed_at": d_t2,
            "bid_submission_at": datetime(2027, 1, 18, 1, 0, tzinfo=timezone.utc),
        },
    ]
    res_reopen = resolve_cluster_line_activity(reopen_lines)
    active_ids = [r["line_id"] for r in res_reopen if r["is_project_active"]]
    assert active_ids == ["al_t2"]
    by_id = {r["line_id"]: r for r in res_reopen}
    assert by_id["al_a1"]["superseded_reason"] == "reopened_next_round"

    # 4) [P0-2] Cross-lot clone with DIFFERENT amount_evidence_ref collapses to 1 row
    clone_fact = {
        "id": "ntc_01BF0000000000000000000021",
        "version": 1,
        "notice_type": "award",
        "observed_at": "2026-12-10T01:00:00Z",
        "recorded_at": "2026-12-10T01:00:00Z",
        "title": {"value": "祝桥开办-便携式彩色多普勒超声诊断仪中标结果公告"},
        "award_amount": {"value": "797000", "currency": "CNY", "prov": {"evidence_ref": "ev_V3DPN3A69T6CA5K6B213CY1WDH"}},
        "lots": [
            {
                "lot_key": "祝桥开办-便携式彩色多普勒超声诊断仪1",
                "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "bidder": {"name_raw": "上海乐辰医疗器械有限公司"},
                    "price": {"value": "797000", "currency": "CNY", "prov": {"evidence_ref": "ev_V3DPN3A69T6CA5K6B213CY1WDH"}},
                }],
            },
            {
                "lot_key": "祝桥开办-便携式彩色多普勒超声诊断仪2",
                "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "bidder": {"name_raw": "上海乐辰医疗器械有限公司"},
                    "price": {"value": "797000", "currency": "CNY", "prov": {"evidence_ref": "ev_AQKPCJH5RYA721CBB3YBWRQQ5S"}},
                }],
            },
        ],
    }
    clone_rows = extract_award_lines(clone_fact, source_id="shanghai-government-procurement", cluster_id="pcl_01BF0000000000000000000021")
    assert len(clone_rows) == 1
    assert clone_rows[0]["effective_amount_cny"] == Decimal("797000")

    # 5) [P0-2] Single-lot multi-bidder quote leak keeps only the unique winner matching notice_award
    leak_fact = {
        "id": "ntc_01BF0000000000000000000022",
        "version": 1,
        "notice_type": "award",
        "observed_at": "2026-12-10T01:00:00Z",
        "recorded_at": "2026-12-10T01:00:00Z",
        "title": {"value": "某医院试点建设项目采购结果公告"},
        "award_amount": {"value": "836138.54", "currency": "CNY"},
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "侨城建安"}, "price": {"value": "797755.76", "currency": "CNY"}},
                    {"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "华昇路桥"}, "price": {"value": "896130.75", "currency": "CNY"}},
                    {"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "卓航装饰"}, "price": {"value": "836138.54", "currency": "CNY"}},
                    {"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "汉京建设"}, "price": {"value": "750536.16", "currency": "CNY"}},
                ],
            }
        ],
    }
    leak_rows = extract_award_lines(leak_fact, source_id="shenzhen-ggzy", cluster_id="pcl_01BF0000000000000000000022")
    assert len(leak_rows) == 1
    assert leak_rows[0]["winner_name"] == "卓航装饰"
    assert leak_rows[0]["effective_amount_cny"] == Decimal("836138.54")


def test_batch_f2_p01_edge_cases():
    """Batch F2 regressions: all-awarded multi-lot untagged tender, partial failure+rebid, content_dup reopen, doc_obtain_end_at, fact_lot_count, and title-matched termination."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body

    # 1) All-awarded multi-lot project + later untagged (第二次招标) tender stays 'awarded' (pp_01M9AK8AKD833K4E4NKZ59W4QV shape)
    ak_aw = {
        "id": "ntc_01BF2000000000000000000001", "version": 1, "notice_type": "award",
        "title": {"value": "新桥镇公益林养护服务中标结果公告"},
        "published_at": {"value": "2026-12-08T09:10:00Z"}, "observed_at": "2026-12-08T10:00:00Z",
        "lots": [
            {"lot_key": "包件二", "winners": [{"bidder": {"name_raw": "甲公司"}}]},
            {"lot_key": "包件三", "winners": [{"bidder": {"name_raw": "乙公司"}}]},
        ],
    }
    ak_re = {
        "id": "ntc_01BF2000000000000000000002", "version": 1, "notice_type": "tender",
        "title": {"value": "新桥镇公益林养护服务（第二次招标）公告"},
        "published_at": {"value": "2026-12-10T08:19:00Z"}, "observed_at": "2026-12-10T09:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-21T05:30:00Z"}}]}],
    }
    body_ak = _build_project_body([ak_aw, ak_re], "pp_01BF2000000000000000000001")
    assert body_ak["stage"] == "awarded"
    assert len(body_ak["lots"]) == 2

    # 2) Partial-lot failure + rebid after multi-lot award does NOT wipe awarded lots into lots=[] (pp_01M9JAY7SSTC1N4MV2FY9H4AXY shape)
    jy_aw = {
        "id": "ntc_01BF2000000000000000000011", "version": 1, "notice_type": "award",
        "title": {"value": "幼儿园玩教具采购项目（1包、2包、3包）中标公告"},
        "published_at": {"value": "2026-12-10T16:00:00Z"}, "observed_at": "2026-12-11T00:00:00Z",
        "lots": [
            {"lot_key": "1包", "winners": [{"bidder": {"name_raw": "A"}}]},
            {"lot_key": "2包", "winners": [{"bidder": {"name_raw": "B"}}]},
            {"lot_key": "3包", "winners": [{"bidder": {"name_raw": "C"}}]},
        ],
    }
    jy_fl = {
        "id": "ntc_01BF2000000000000000000012", "version": 1, "notice_type": "failure",
        "title": {"value": "幼儿园玩教具采购项目4包废标公告"},
        "published_at": {"value": "2026-12-10T16:00:00Z"}, "observed_at": "2026-12-11T01:00:00Z",
        "lots": [{"lot_key": "4"}],
    }
    jy_re = {
        "id": "ntc_01BF2000000000000000000013", "version": 1, "notice_type": "tender",
        "title": {"value": "幼儿园玩教具采购项目（4包、5包）二次公开招标公告"},
        "published_at": {"value": "2026-12-13T16:00:00Z"}, "observed_at": "2026-12-14T00:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2027-01-05T01:00:00Z"}}]}],
    }
    body_jy = _build_project_body([jy_aw, jy_fl, jy_re], "pp_01BF2000000000000000000002")
    assert body_jy["lots"] and any(l["status"] == "awarded" for l in body_jy["lots"])

    # 3) content_dup tender with future bid_submission_at newer than award promotes & reopens (pp_01M91C1HJSTR0S57EB29M701W8 shape)
    d1 = datetime(2026, 10, 30, 0, 0, tzinfo=timezone.utc)
    d_aw = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
    d_re = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
    dup_reopen = [
        {"line_id": "al_t1", "fact_id": "ntc_t1", "source_id": "s1", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
         "lot_key_norm": "1", "title": "囚食采购公告", "published_at": d1, "observed_at": d1, "bid_submission_at": datetime(2026, 11, 23, tzinfo=timezone.utc)},
        {"line_id": "al_aw", "fact_id": "ntc_aw", "source_id": "s1", "notice_type": "award", "stage": "award", "stage_rank": 2,
         "lot_key_norm": "1", "title": "囚食中标公告", "published_at": d_aw, "observed_at": d_aw},
        {"line_id": "al_t2", "fact_id": "ntc_t2", "source_id": "s1", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
         "lot_key_norm": "1", "is_content_dup": True, "title": "囚食采购公告", "published_at": d_re, "observed_at": d_re,
         "bid_submission_at": datetime(2027, 1, 11, tzinfo=timezone.utc)},
    ]
    res_dup = resolve_cluster_line_activity(dup_reopen)
    assert [r["line_id"] for r in res_dup if r["is_project_active"]] == ["al_t2"]

    # 4) doc_obtain_end_at mirror preferred over deadline-less mirror (pp_01M9NFSPV965WXXDD0P4KXYSVS shape)
    doc_reopen = [
        {"line_id": "al_aw", "fact_id": "ntc_aw", "source_id": "s1", "notice_type": "award", "stage": "award", "stage_rank": 2,
         "lot_key_norm": "1", "title": "大米加工厂中标公告", "published_at": d_aw, "observed_at": d_aw},
        {"line_id": "al_t_noddl", "fact_id": "ntc_tn", "source_id": "s2", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
         "lot_key_norm": "1", "title": "大米加工厂招标公告", "published_at": d_re, "observed_at": d_re},
        {"line_id": "al_t_doc", "fact_id": "ntc_td", "source_id": "s1", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
         "lot_key_norm": "1", "title": "大米加工厂招标公告", "published_at": d_re, "observed_at": d_re,
         "doc_obtain_end_at": datetime(2026, 12, 25, tzinfo=timezone.utc)},
    ]
    res_doc = resolve_cluster_line_activity(doc_reopen)
    assert [r["line_id"] for r in res_doc if r["is_project_active"]] == ["al_t_doc"]

    # 5) fact_lot_count >= 2 prevents untagged tender from wiping surviving award (pp_01M9G4056MTNCJ8GJKACE0PYND shape)
    ml_guard = [
        {"line_id": "al_aw", "fact_id": "ntc_aw", "source_id": "s1", "notice_type": "award", "stage": "award", "stage_rank": 2,
         "lot_key_norm": "1", "fact_lot_count": 2, "title": "医疗设备采购项目十三中标公告", "published_at": d_aw, "observed_at": d_aw},
        {"line_id": "al_t2", "fact_id": "ntc_t2", "source_id": "s1", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
         "lot_key_norm": "1", "title": "医疗设备采购项目六十（第二次）公告", "published_at": d_re, "observed_at": d_re,
         "bid_submission_at": datetime(2027, 1, 7, tzinfo=timezone.utc)},
    ]
    res_ml = resolve_cluster_line_activity(ml_guard)
    assert [r["line_id"] for r in res_ml if r["is_project_active"]] == ["al_aw"]

    # 6) Title lot-key match on lot-scoped termination fallback supersedes matching lot tender (pp_01M91CK8BFDS2CFBFEY7ZMV0SP shape)
    term_title_match = [
        {"line_id": "al_t", "fact_id": "ntc_t", "source_id": "s1", "notice_type": "tender", "stage": "tender", "stage_rank": 0,
         "lot_key_norm": "1", "title": "某项目-标包二询比公告", "published_at": d1, "observed_at": d1},
        {"line_id": "al_tm", "fact_id": "ntc_tm", "source_id": "s1", "notice_type": "termination", "stage": "other", "stage_rank": -1,
         "lot_key_norm": "2", "title": "某项目-标包二询比终止公告", "published_at": d_aw, "observed_at": d_aw},
    ]
    res_tt = resolve_cluster_line_activity(term_title_match)
    assert [r["line_id"] for r in res_tt if r["is_project_active"]] == ["al_tm"]


def test_batch_f3_other_lot_mirror_never_pollutes_seen_discs():
    """Batch F3: two mirrors of another lot's re-tender never trigger reopened_after_award on the awarded lot."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body

    # Case A: pp_01M9FRKWYT81T2A1Q8SP2QNGVB shape (award seg:1 + failure seg:2 + two mirrors seg:2)
    fr_aw = {
        "id": "ntc_01BF3000000000000000000001", "version": 1, "notice_type": "award",
        "title": {"value": "2026年中小学计算机采购项目（第一包：台式计算机及办公软件）中标公告"},
        "published_at": {"value": "2026-12-09T16:00:00Z"}, "observed_at": "2026-12-10T00:00:00Z",
        "lots": [{"lot_key": "1", "winners": [{"bidder": {"name_raw": "甲公司"}}]}],
    }
    fr_fl = {
        "id": "ntc_01BF3000000000000000000002", "version": 1, "notice_type": "failure",
        "title": {"value": "2026年中小学计算机采购项目（第二包：多媒体设备）废标公告"},
        "published_at": {"value": "2026-12-09T16:00:00Z"}, "observed_at": "2026-12-10T01:00:00Z",
        "lots": [{"lot_key": "2"}],
    }
    fr_t1 = {
        "id": "ntc_01BF3000000000000000000003", "version": 1, "notice_type": "tender",
        "title": {"value": "2026年中小学计算机采购项目（第二包：多媒体设备）公开招标公告"},
        "published_at": {"value": "2026-12-10T16:00:00Z"}, "observed_at": "2026-12-11T00:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2027-01-06T01:00:00Z"}}]}],
    }
    fr_t2 = {
        "id": "ntc_01BF3000000000000000000004", "version": 1, "notice_type": "tender",
        "title": {"value": "[石景山区]2026年中小学计算机采购项目（第二包：多媒体设备）公开招标公告"},
        "published_at": {"value": "2026-12-10T16:00:00Z"}, "observed_at": "2026-12-11T01:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2027-01-06T01:00:00Z"}}]}],
    }
    body_fr = _build_project_body([fr_aw, fr_fl, fr_t1, fr_t2], "pp_01BF3000000000000000000001")
    assert len(body_fr["lots"]) == 2
    assert {l["status"] for l in body_fr["lots"]} == {"awarded", "open"}

    # Case B: pp_01M9W9RH16YFZD3Z0TVEJ5PS7Y shape (award None + failure seg:2 + two mirrors seg:2)
    wr_fl = {
        "id": "ntc_01BF3000000000000000000011", "version": 1, "notice_type": "failure",
        "title": {"value": "某医院污水处理站监测服务采购项目02包废标公告"},
        "published_at": {"value": "2026-12-09T16:00:00Z"}, "observed_at": "2026-12-10T00:00:00Z",
        "lots": [{"lot_key": "2"}],
    }
    wr_aw = {
        "id": "ntc_01BF3000000000000000000012", "version": 1, "notice_type": "award",
        "title": {"value": "Z1306002609532301某医院污水处理站监测服务采购项目结果公告"},
        "published_at": {"value": "2026-12-10T03:21:00Z"}, "observed_at": "2026-12-10T04:00:00Z",
        "lots": [{"lot_key": "1", "winners": [{"bidder": {"name_raw": "乙公司"}}]}],
    }
    wr_t1 = {
        "id": "ntc_01BF3000000000000000000013", "version": 1, "notice_type": "tender",
        "title": {"value": "某医院污水处理站监测服务采购项目02包（二次）竞争性磋商公告"},
        "published_at": {"value": "2026-12-10T16:00:00Z"}, "observed_at": "2026-12-11T00:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-29T01:15:00Z"}}]}],
    }
    wr_t2 = {
        "id": "ntc_01BF3000000000000000000014", "version": 1, "notice_type": "tender",
        "title": {"value": "某医院污水处理站监测服务采购项目02包（二次）竞争性磋商公告"},
        "published_at": {"value": "2026-12-11T07:34:00Z"}, "observed_at": "2026-12-11T08:00:00Z",
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-29T01:15:00Z"}}]}],
    }
    body_wr = _build_project_body([wr_fl, wr_aw, wr_t1, wr_t2], "pp_01BF3000000000000000000002")
    assert len(body_wr["lots"]) == 2
    assert {l["status"] for l in body_wr["lots"]} == {"awarded", "open"}






