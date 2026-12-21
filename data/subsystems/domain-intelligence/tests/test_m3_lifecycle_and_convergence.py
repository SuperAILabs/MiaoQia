"""Unit and Real-PG tests for M3 LifecycleStagePolicy, phantom '1' suppression, multi-brand conservation, and CascadeReconciler."""
from __future__ import annotations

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



