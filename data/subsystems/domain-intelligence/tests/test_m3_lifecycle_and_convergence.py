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
