"""Batch A domain policies & real-PG ground-truth regressions documented from Round 24 evidence."""
from __future__ import annotations

import copy
import dataclasses
import types

from miaoqia import domain_intelligence
from miaoqia.domain_intelligence.api import Basis
from miaoqia.domain_intelligence.application import projects
from miaoqia.domain_intelligence.domain.bidder_merge import BidderMergePolicy
from miaoqia.domain_intelligence.domain.program_grouping import ProgramStemPolicy
from miaoqia.domain_intelligence.domain.project_lots import LotKeyCanonicalizer
from miaoqia.kernel import ids, reqctx
from miaoqia.sdk.fingerprint import normalize_core_title

from test_facts import plane  # noqa: F401
from test_projects import _materialize, _projects, _revisions


def _admit_all_public(conn, source_ids):
    return set(source_ids)


def test_bidder_merge_policy_dedups_candidates_and_upgrades_unit_price():
    """R24 provenance:
    - pp_01M9650H012W0GQ9MVCZDFDFHP (ntc_01M9650GZMKB8A00FCHHZ7EV1X): duplicate Rank 1 & Rank 3 candidates (one with price, one without).
    - pp_01M9TDRK51FY5BKB24W3WGJ78Q (ntc_01M97FQW2GB8E60XXYM1TCD5XM unit=24.7M + ntc_01M9MF1A6FMWXJ8DF18DGV3JZ9 total=98.8M).
    """
    prov = {"method": "rule", "extractor": "proc.result-notice@0.2.26", "confidence": 0.95, "evidence_ref": ids.new("ev")}
    cands: list[dict] = []
    idx: dict[str, int] = {}
    for br in [
        {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "中国电力工程顾问集团西北电力设计院有限公司", "prov": prov}, "price": {"value": "5582000000", "currency": "CNY", "prov": prov}, "price_kind": "total"},
        {"stage": "candidate", "rank": 3, "bidder": {"name_raw": "中国能源建设集团广东省电力设计研究院有限公司", "prov": prov}, "price": {"value": "5869990000", "currency": "CNY", "prov": prov}, "price_kind": "total"},
        {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "中国电力工程顾问集团西北电力设计院有限公司", "prov": prov}},
        {"stage": "candidate", "bidder": {"name_raw": "中国能源建设集团广东省电力设计研究院有限公司", "prov": prov}, "consortium_members": [{"name_raw": "成员单位甲", "prov": prov}]},
    ]:
        BidderMergePolicy.merge_candidate_row(cands, idx, br, source_notice_id="ntc_01M9650GZMKB8A00FCHHZ7EV1X", orig_lot_key="1")
    folded = BidderMergePolicy.fold_same_rank_candidate_consortiums(cands)
    assert len(folded) == 2
    assert folded[0]["price"]["value"] == "5582000000"
    assert folded[1]["rank"] == 3 and folded[1]["price"]["value"] == "5869990000"
    assert folded[1]["consortium_members"][0]["name_raw"] == "成员单位甲"

    # Unit price (price_kind="unit") arrives before total price (price_kind="total") and must upgrade to total 98.8M.
    wins: list[dict] = []
    w_idx: dict[str, int] = {}
    w_seen: set[tuple] = set()
    flat_idx: set[int] = set()
    BidderMergePolicy.merge_winner_row(wins, w_idx, w_seen, flat_idx, {
        "stage": "award",
        "is_winner": True,
        "bidder": {"name_raw": "上海联影医疗科技股份有限公司", "prov": prov},
        "price": {"value": "24700000", "currency": "CNY", "raw": "单价：24700000", "prov": prov},
        "price_kind": "unit",
        "price_kind_prov": prov,
    })
    BidderMergePolicy.merge_winner_row(wins, w_idx, w_seen, flat_idx, {
        "stage": "award",
        "is_winner": True,
        "bidder": {"name_raw": "上海联影医疗科技股份有限公司", "prov": prov},
        "price": {"value": "98800000", "currency": "CNY", "raw": "总价：98800000", "prov": prov},
        "price_kind": "total",
        "price_kind_prov": prov,
    })
    assert len(wins) == 1
    assert wins[0]["price"]["value"] == "98800000"
    assert wins[0]["price_kind"] == "total"

    # Derive explicit awarded_items sum when top-level price is omitted.
    wins2: list[dict] = []
    BidderMergePolicy.merge_winner_row(wins2, {}, set(), set(), {
        "stage": "award",
        "is_winner": True,
        "bidder": {"name_raw": "东软医疗系统股份有限公司", "prov": prov},
        "awarded_items": [
            {"name": {"value": "CT", "prov": prov}, "total_price": {"value": "66900000", "currency": "CNY", "prov": prov}},
        ],
    })
    assert wins2[0]["price"]["value"] == "66900000"


def test_lot_key_canonicalizer_single_lot_collapse_and_multi_lot_guard():
    """R24 provenance: pp_01M91CAW5XXHNEAZG636V32DEP (ntc_01M9HRS01ZB9YG4YFF5KJ5SFGZ)
    had Tender1 lot_key='定南县污水处理厂建设及旧厂提升改造项目', Tender2 lot_key='default', Award lot_key='1'.
    """
    prov = {"method": "rule", "extractor": "proc.tender-notice@0.5.8", "confidence": 0.95, "evidence_ref": ids.new("ev")}
    t1 = {
        "id": ids.new("ntc"),
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "定南县污水处理厂建设及旧厂提升改造项目招标公告", "prov": prov},
        "lots": [{"lot_key": "定南县污水处理厂建设及旧厂提升改造项目", "name": {"value": "定南县污水处理厂建设及旧厂提升改造项目", "prov": prov}}],
        "published_at": {"value": "2026-11-06T00:00:00Z", "precision": "second", "prov": prov},
    }
    t2 = {
        "id": ids.new("ntc"),
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "定南县污水处理厂建设及旧厂提升改造项目补充招标公告", "prov": prov},
        "lots": [{"lot_key": "default", "name": {"value": "定南县污水处理厂建设及旧厂提升改造项目", "prov": prov}}],
        "published_at": {"value": "2026-11-18T00:00:00Z", "precision": "second", "prov": prov},
    }
    aw = {
        "id": ids.new("ntc"),
        "version": 1,
        "notice_type": "award",
        "title": {"value": "定南县污水处理厂建设及旧厂提升改造项目中标结果公示", "prov": prov},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "中建三局集团有限公司", "prov": prov}}],
        }],
        "published_at": {"value": "2026-12-11T00:00:00Z", "precision": "second", "prov": prov},
    }
    body = projects._build_project_body([t1, t2, aw], ids.new("pp"))
    assert len(body["lots"]) == 1
    assert body["lots"][0]["lot_key"] == "1"
    assert body["stage"] == "awarded"

    # Negative control: genuine 2-lot tender where only 标段一 is awarded must remain 'announced'
    assert LotKeyCanonicalizer.is_unpartitioned_or_title_echo_lot_key("标段一", project_title="定南县污水处理厂建设及旧厂提升改造项目", total_lots=1) is False
    multi_lots = [{"lot_key": "标段一", "status": "awarded"}, {"lot_key": "标段二", "status": "open"}]
    assert projects.compute_project_stage([t1, aw], merged_lots=multi_lots) == "announced"


def test_normalize_core_title_strips_short_prefix_echo_and_preserves_distinct_lot():
    """R24 provenance: 中铁建工 dup pp_* (ntc_01M9V3806NP5A3W1MYQEFR912Q vs ntc_01M9VY5PQKGR3SVPCMKNJ22CMS)."""
    a = "穗港澳智造城项目09NGY-14地块勘察设计施工总承包工程中标结果公告"
    b = "穗港澳智造城项目09NGY-14地块勘察设计施工总承包工程中标结果公告-穗港澳智造城"
    assert normalize_core_title(a) == normalize_core_title(b)
    # Negative control: trailing lot token '-标段二' must NOT be collapsed into '-标段一'
    c = "某大桥建设工程中标结果公告-标段二"
    assert normalize_core_title(c) != normalize_core_title("某大桥建设工程中标结果公告")


def test_program_stem_policy_and_parent_projects_related_candidates_real_pg(plane):
    """R24 provenance: 广州国际商业港 multi-package suite across main lots + ancillary监理/检测 + uscc/name split."""
    assert ProgramStemPolicy.matches_same_program(
        "广州国际商业港项目一期工程集中式商品交易2号市场设计施工总承包(标段一)",
        "广州国际商业港项目一期工程数字基础设施监理",
    )
    assert ProgramStemPolicy.matches_same_program(
        "广州国际商业港项目一期工程集中式商品交易2号市场设计施工总承包(标段一)",
        "广州国际商业港项目一期工程集中式商品交易2号市场设计施工总承包(标段二)",
    )
    # B1-fix regression: verify building/lot number alternation is independent (not concatenated to 标段X)
    assert "某市工业产业园" in ProgramStemPolicy.extract_program_stems("某市工业产业园2号楼施工总承包")
    assert "某市工业产业园" in ProgramStemPolicy.extract_program_stems("某市工业产业园3号楼施工总承包")
    assert ProgramStemPolicy.matches_same_program(
        "某市工业产业园2号楼施工总承包",
        "某市工业产业园3号楼施工总承包",
    )
    assert "某市科技广场" in ProgramStemPolicy.extract_program_stems("某市科技广场标段一")
    assert "某市科技广场" in ProgramStemPolicy.extract_program_stems("某市科技广场标段二")
    assert ProgramStemPolicy.matches_same_program(
        "某市科技广场标段一",
        "某市科技广场标段二",
    )
    # Negative control: generic unrelated city tenders or same hospital buying MRI vs office chairs must NOT match
    assert not ProgramStemPolicy.matches_same_program("某市人民医院核磁共振设备采购项目", "某市人民医院办公家具采购项目")
    assert not ProgramStemPolicy.matches_same_program("2026年某区道路提升改造工程", "2026年某区管网改造工程")

    _, dom_db, _, _, _ = plane
    tender, _ = _revisions(plane)
    buyer_uscc = "91440101MA9W123456"
    buyer_name = "广州国际商业港建设开发有限公司"

    f1 = copy.deepcopy(tender.facts[0])
    f1["title"]["value"] = "广州国际商业港项目一期工程集中式商品交易2号市场设计施工总承包（标段一）招标公告"
    f1["buyer"] = {"name_raw": buyer_name, "uscc": buyer_uscc, "prov": f1["buyer"]["prov"]}
    f1["project_code"] = {"value": "GZSYG-202601-SG01", "prov": f1["title"]["prov"]}
    f1["location"] = {"code": "440100", "name_raw": "广州市", "prov": f1["title"]["prov"]}
    rev_seg1 = dataclasses.replace(
        tender, source_id="guangzhou-ggzy", source_key="gz-syg-seg1",
        rights_tags=("public:guangzhou-ggzy",), facts=(f1,),
    )

    f2 = copy.deepcopy(tender.facts[0])
    f2["title"]["value"] = "广州国际商业港项目一期工程集中式商品交易2号市场设计施工总承包（标段二）招标公告"
    # Deliberately omit USCC on seg2 to verify buyer_name_norm bridging!
    f2["buyer"] = {"name_raw": buyer_name, "prov": f2["buyer"]["prov"]}
    f2["project_code"] = {"value": "GZSYG-202602-SG02", "prov": f2["title"]["prov"]}
    f2["location"] = {"code": "440100", "name_raw": "广州市", "prov": f2["title"]["prov"]}
    rev_seg2 = dataclasses.replace(
        tender, id=ids.new("exr"), snapshot_ref=ids.new("snp"),
        source_id="guangzhou-ggzy", source_key="gz-syg-seg2",
        rights_tags=("public:guangzhou-ggzy",), facts=(f2,),
    )

    f3 = copy.deepcopy(tender.facts[0])
    f3["title"]["value"] = "广州国际商业港项目一期工程数字基础设施监理招标公告"
    f3["buyer"] = {"name_raw": buyer_name, "prov": f3["buyer"]["prov"]}
    f3["project_code"] = {"value": "GZSYG-2026-JL01", "prov": f3["title"]["prov"]}
    f3["location"] = {"code": "440100", "name_raw": "广州市", "prov": f3["title"]["prov"]}
    rev_sup = dataclasses.replace(
        tender, id=ids.new("exr"), snapshot_ref=ids.new("snp"),
        source_id="guangzhou-ggzy", source_key="gz-syg-sup",
        rights_tags=("public:guangzhou-ggzy",), facts=(f3,),
    )

    f4 = copy.deepcopy(tender.facts[0])
    f4["title"]["value"] = "广州白云机场配套市政道路绿化养护采购项目招标公告"
    f4["buyer"] = {"name_raw": buyer_name, "uscc": buyer_uscc, "prov": f4["buyer"]["prov"]}
    f4["project_code"] = {"value": "GZSYG-2026-OTHER", "prov": f4["title"]["prov"]}
    f4["location"] = {"code": "440100", "name_raw": "广州市", "prov": f4["title"]["prov"]}
    rev_unrelated = dataclasses.replace(
        tender, id=ids.new("exr"), snapshot_ref=ids.new("snp"),
        source_id="guangzhou-ggzy", source_key="gz-syg-other",
        rights_tags=("public:guangzhou-ggzy",), facts=(f4,),
    )

    n1 = _materialize(plane, rev_seg1)[0]["id"]
    n2 = _materialize(plane, rev_seg2)[0]["id"]
    n3 = _materialize(plane, rev_sup)[0]["id"]
    n4 = _materialize(plane, rev_unrelated)[0]["id"]

    projs = _projects(plane)
    assert len(projs) == 4
    by_notice = {}
    for p in projs:
        for nid in p.get("notice_ids") or ():
            by_notice[nid] = p

    pid_seg1 = by_notice[n1]["id"]
    pid_seg2 = by_notice[n2]["id"]
    pid_sup = by_notice[n3]["id"]
    pid_unrel = by_notice[n4]["id"]

    class _StubProv:
        def resolve(self, closure, *, deadline=None):
            return [types.SimpleNamespace(dto=lambda: {"source_id": "guangzhou-ggzy", "tags": ["public:guangzhou-ggzy"]})]

    with reqctx.use(dataclasses.replace(reqctx.service("test-parent-projects"), purpose="object_page")):
        q = domain_intelligence.queries(dom_db, provenance=_StubProv(), allowed=lambda *_: True)
        p_seg1 = q.get_fact(pid_seg1, Basis("current")).fact
        related = q.related_project_candidates(p_seg1, Basis("current"))
        rel_map = {rp["id"]: rtype for rp, rtype, _ in related}
        assert rel_map.get(pid_seg2) == "sibling_scope"
        assert rel_map.get(pid_sup) == "child_ancillary"
        assert pid_unrel not in rel_map


def test_m22_fold_single_lot_award_consortiums_policy_and_negatives():
    from miaoqia.domain_intelligence.domain.bidder_merge import BidderMergePolicy

    raw_winners = [
        {"stage": "award", "is_winner": True, "bidder": {"name_raw": "中铁二十三局集团有限公司"}},
        {"stage": "award", "is_winner": True, "bidder": {"name_raw": "中建港航局集团有限公司"}},
        {"stage": "award", "is_winner": True, "bidder": {"name_raw": "机械工业第六设计研究院有限公司"}},
    ]
    award_amt = {"value": "2023346444.20", "currency": "CNY"}

    # Positive: single-lot EPC works + single award_amount folds 3 winners into 1 + 2 members without mutating inputs.
    folded = BidderMergePolicy.fold_single_lot_award_consortiums(
        raw_winners,
        title="深泽县滹沱河沿岸绿色科创产业园区建设项目工程总承包（二次）中标结果公告",
        procurement_category="works",
        total_lots=1,
        notice_award_amount=award_amt,
    )
    assert len(folded) == 1
    assert folded[0]["bidder"]["name_raw"] == "中铁二十三局集团有限公司"
    assert [m["name_raw"] for m in folded[0]["consortium_members"]] == [
        "中建港航局集团有限公司",
        "机械工业第六设计研究院有限公司",
    ]
    assert folded[0]["price"] == award_amt
    assert "consortium_members" not in raw_winners[0]

    # Negative 1: multi-lot never folds
    assert len(BidderMergePolicy.fold_single_lot_award_consortiums(
        raw_winners, title="某园区工程总承包中标结果公告", procurement_category="works", total_lots=2, notice_award_amount=award_amt
    )) == 3
    # Negative 2: framework/multi-winner title never folds
    assert len(BidderMergePolicy.fold_single_lot_award_consortiums(
        raw_winners, title="某园区工程总承包框架入围供应商库公告", procurement_category="works", total_lots=1, notice_award_amount=award_amt
    )) == 3
    # Negative 3: goods without consortium cue never folds
    assert len(BidderMergePolicy.fold_single_lot_award_consortiums(
        raw_winners, title="某医疗设备采购中标结果公告", procurement_category="goods", total_lots=1, notice_award_amount=award_amt
    )) == 3
    # Negative 4: distinct prices never fold
    distinct_winners = [
        {"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲建筑有限公司"}, "price": {"value": "20000000", "currency": "CNY"}},
        {"stage": "award", "is_winner": True, "bidder": {"name_raw": "乙市政有限公司"}, "price": {"value": "18000000", "currency": "CNY"}},
    ]
    assert len(BidderMergePolicy.fold_single_lot_award_consortiums(
        distinct_winners, title="某市政道路施工中标公告", procurement_category="works", total_lots=1
    )) == 2


def test_m22_fold_same_rank_candidate_shared_price_policy():
    from miaoqia.domain_intelligence.domain.bidder_merge import BidderMergePolicy

    shared_cands = [
        {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "甲建设有限公司"}, "price": {"value": "5800000", "currency": "CNY"}},
        {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "乙设计院有限公司"}, "price": {"value": "5800000.00", "currency": "CNY"}},
        {"stage": "candidate", "rank": 2, "bidder": {"name_raw": "丙建筑有限公司"}, "price": {"value": "6100000", "currency": "CNY"}},
    ]
    folded = BidderMergePolicy.fold_same_rank_candidate_consortiums(shared_cands)
    assert len(folded) == 2
    assert [m["name_raw"] for m in folded[0]["consortium_members"]] == ["乙设计院有限公司"]

    distinct_cands = [
        {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "甲建设有限公司"}, "price": {"value": "5800000", "currency": "CNY"}},
        {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "乙设计院有限公司"}, "price": {"value": "5900000", "currency": "CNY"}},
    ]
    assert len(BidderMergePolicy.fold_same_rank_candidate_consortiums(distinct_cands)) == 2


def test_batch_e_project_stage_awarded_threshold_and_eligibility_hygiene():
    from miaoqia.domain_intelligence.application.projects import (
        _sanitize_lot_conditions,
        compute_project_stage,
    )
    from miaoqia.domain_intelligence.domain.notice_projection import extract_search_metadata_fields

    # 1. Multi-lot tender budget ~ 99.95% covered by award stays "awarded", while unbudgeted stays "announced".
    members = [
        {
            "id": "ntc_01JAAAAAAAAAAAAAAAAAAAAA01",
            "notice_type": "tender",
            "budget": {"value": "441600000", "currency": "CNY"},
            "lots": [{"lot_key": "标段一"}, {"lot_key": "标段二"}],
        },
        {
            "id": "ntc_01JAAAAAAAAAAAAAAAAAAAAA02",
            "notice_type": "award",
            "award_amount": {"value": "441400000", "currency": "CNY"},
            "lots": [{"lot_key": "标段一", "status": "awarded"}],
        },
    ]
    assert compute_project_stage(members) == "awarded"

    unbudgeted = [
        {"id": "ntc_01JAAAAAAAAAAAAAAAAAAAAA03", "notice_type": "tender", "lots": [{"lot_key": "标段一"}, {"lot_key": "标段二"}]},
        {"id": "ntc_01JAAAAAAAAAAAAAAAAAAAAA04", "notice_type": "award", "lots": [{"lot_key": "标段一", "status": "awarded"}]},
    ]
    assert compute_project_stage(unbudgeted, merged_lots=[
        {"lot_key": "标段一", "status": "awarded"},
        {"lot_key": "标段二", "status": "open"},
    ]) == "announced"

    # 2. _sanitize_lot_conditions cleans imported_products checkboxes and drops empty unchecked boilerplate.
    cleaned = _sanitize_lot_conditions(
        {"imported_products": {"value": "□允许 ■不允许", "currency": "ignored"}},
        notice_type="tender",
    )
    assert cleaned is not None and cleaned["imported_products"]["value"] == "不允许"
    dropped = _sanitize_lot_conditions(
        {"imported_products": {"value": "□允许进口"}},
        notice_type="tender",
    )
    assert dropped is None

    # 3. extract_search_metadata_fields promotes day-precision midnight doc_obtain_end + derives consortium/SME from requirements.
    proj = extract_search_metadata_fields({
        "notice_type": "tender",
        "title": {"value": "某医院检验设备采购招标公告"},
        "lots": [{
            "lot_key": "1",
            "deadlines": [{
                "type": "doc_obtain_end",
                "at": {"value": "2026-12-10T16:00:00Z", "precision": "day"},
            }],
            "requirements": [
                {"text": {"value": "3.2"}},
                {"text": {"value": "本项目不接受联合体投标。"}},
                {"text": {"value": "本项目专门面向中小企业采购。"}},
            ],
        }],
    })
    assert proj["doc_obtain_end_at"].isoformat() == "2026-12-11T15:59:59+00:00"
    assert proj["consortium_allowed"] is False
    assert proj["sme_reserved"] is True

    # 4. Promoted day-precision doc_obtain_end clamps to same-lot morning bid_submission,
    # and negative SME requirement clause yields sme_reserved=False.
    from miaoqia.domain_intelligence.domain.notice_projection import derive_project_effective_deadlines

    clamped = extract_search_metadata_fields({
        "notice_type": "tender",
        "title": {"value": "深圳市某医院设备采购招标公告"},
        "lots": [{
            "lot_key": "1",
            "deadlines": [
                {"type": "doc_obtain_end", "at": {"value": "2026-12-10T16:00:00Z", "precision": "day"}},
                {"type": "bid_submission", "at": {"value": "2026-12-11T01:00:00Z", "precision": "minute"}},
            ],
            "requirements": [
                {"text": {"value": "9.本项目不专门面向中小企业采购"}},
            ],
        }],
    })
    assert clamped["doc_obtain_end_at"].isoformat() == "2026-12-11T01:00:00+00:00"
    assert clamped["bid_submission_at"].isoformat() == "2026-12-11T01:00:00+00:00"
    assert clamped["sme_reserved"] is False

    eff = derive_project_effective_deadlines("announced", [{
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAAA09",
        "notice_type": "tender",
        "published_at": {"value": "2026-12-01T00:00:00Z", "precision": "second"},
        "lots": [{
            "lot_key": "1",
            "deadlines": [
                {"type": "doc_obtain_end", "at": {"value": "2026-12-10T16:00:00Z", "precision": "day"}},
                {"type": "bid_submission", "at": {"value": "2026-12-11T01:00:00Z", "precision": "minute"}},
            ],
        }],
    }])
    assert eff == {
        "bid_submission_at": "2026-12-11T01:00:00Z",
        "doc_obtain_end_at": "2026-12-11T01:00:00Z",
    }

    # Already-promoted 23:59:59+08:00 (15:59:59Z) precision="day" doc_obtain_end also clamps to bid_submission.
    clamped_promoted = extract_search_metadata_fields({
        "notice_type": "tender",
        "title": {"value": "深圳市某医院设备采购招标公告"},
        "lots": [{
            "lot_key": "1",
            "deadlines": [
                {"type": "doc_obtain_end", "at": {"value": "2026-12-11T15:59:59Z", "precision": "day"}},
                {"type": "bid_submission", "at": {"value": "2026-12-11T01:00:00Z", "precision": "minute"}},
            ],
        }],
    })
    assert clamped_promoted["doc_obtain_end_at"].isoformat() == "2026-12-11T01:00:00+00:00"
    eff_promoted = derive_project_effective_deadlines("announced", [{
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAAA10",
        "notice_type": "tender",
        "published_at": {"value": "2026-12-01T00:00:00Z", "precision": "second"},
        "lots": [{
            "lot_key": "1",
            "deadlines": [
                {"type": "doc_obtain_end", "at": {"value": "2026-12-11T15:59:59Z", "precision": "day"}},
                {"type": "bid_submission", "at": {"value": "2026-12-11T01:00:00Z", "precision": "minute"}},
            ],
        }],
    }])
    assert eff_promoted == {
        "bid_submission_at": "2026-12-11T01:00:00Z",
        "doc_obtain_end_at": "2026-12-11T01:00:00Z",
    }


def test_build_project_body_collapses_k1_candidate_into_alphanumeric_lot():
    """Collapsing default lot k:1 candidate rows into alphanumeric lot ZCB1 must pass source_notice_id/orig_lot_key cleanly."""
    ev_ref = ids.new("ev")
    prov = {"method": "rule", "extractor": "proc.result-notice@0.2.28", "confidence": 0.95, "evidence_ref": ev_ref}
    t_prov = {"method": "rule", "extractor": "proc.tender-notice@0.5.22", "confidence": 0.95, "evidence_ref": ids.new("ev")}
    pid = ids.new("pp")
    nid1 = ids.new("ntc")
    nid2 = ids.new("ntc")

    tender = {
        "id": nid1,
        "version": 1,
        "revision_ref": ids.new("exr"),
        "info_domain": "INF-PROC",
        "notice_type": "tender",
        "title": {"value": "某铁路配套工程施工招标公告", "prov": t_prov},
        "buyer": {"name_raw": "某铁路建设有限公司", "prov": t_prov},
        "published_at": {"value": "2026-12-01T00:00:00Z", "precision": "second", "prov": t_prov},
        "lots": [{"lot_key": "ZCB1", "name": {"value": "配套工程", "prov": t_prov}}],
    }
    cand = {
        "id": nid2,
        "version": 1,
        "revision_ref": ids.new("exr"),
        "info_domain": "INF-PROC",
        "notice_type": "candidate",
        "title": {"value": "某铁路配套工程施工中标候选人公示", "prov": prov},
        "buyer": {"name_raw": "某铁路建设有限公司", "prov": prov},
        "published_at": {"value": "2026-12-10T00:00:00Z", "precision": "second", "prov": prov},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "candidate",
                "rank": 1,
                "bidder": {"name_raw": "中铁七局集团有限公司", "prov": prov},
                "price": {"value": "12000000", "currency": "CNY", "prov": prov},
                "price_kind": "total",
            }],
        }],
    }
    body = projects._build_project_body([tender, cand], pid)
    assert len(body["lots"]) == 1
    assert body["lots"][0]["lot_key"] == "ZCB1"
    cands = body["lots"][0]["candidates"]
    assert len(cands) == 1
    assert cands[0]["bidder"]["name_raw"] == "中铁七局集团有限公司"
    assert cands[0]["price"]["value"] == "12000000"
    assert cands[0]["rank"] == 1


def test_m43_cluster_finer_region_inheritance_and_duplicate_rank_normalization():
    from miaoqia.domain_intelligence.domain.bidder_merge import BidderMergePolicy

    # 1. _pick_project_location upgrades *0000 iff all finer same-province members agree on one prefecture
    prov = {"method": "rule", "extractor": "proc.test@0.1.0", "confidence": 0.95, "evidence_ref": ids.new("ev")}
    cq_m1 = {
        "id": ids.new("ntc"),
        "title": {"value": "重庆市某医院设备招标公告", "prov": prov},
        "location": {"code": "500000", "name_raw": "重庆市", "prov": prov},
    }
    cq_m2 = {
        "id": ids.new("ntc"),
        "title": {"value": "重庆市江北区某医院设备中标公告", "prov": prov},
        "location": {"code": "500105", "name_raw": "江北区", "prov": prov},
    }
    upgraded = projects._pick_project_location([cq_m1, cq_m2])
    assert upgraded is not None and upgraded["code"] == "500105"

    # Conflicting prefectures (340100 vs 340200) must NOT pick either city
    ah_m1 = {"id": ids.new("ntc"), "title": {"value": "安徽省某项目", "prov": prov}, "location": {"code": "340000", "name_raw": "安徽省", "prov": prov}}
    ah_m2 = {"id": ids.new("ntc"), "title": {"value": "合肥市某项目", "prov": prov}, "location": {"code": "340100", "name_raw": "合肥市", "prov": prov}}
    ah_m3 = {"id": ids.new("ntc"), "title": {"value": "芜湖市某项目", "prov": prov}, "location": {"code": "340200", "name_raw": "芜湖市", "prov": prov}}
    kept_prov = projects._pick_project_location([ah_m1, ah_m2, ah_m3])
    assert kept_prov is not None and kept_prov["code"] == "340000"

    # 2. Duplicate non-consortium ranks [1, 1, 3, 3, 4] normalize monotonically without breaking [1, 3]
    folded = BidderMergePolicy.fold_same_rank_candidate_consortiums([
        {"stage": "candidate", "rank": 1, "_source_notice_id": "ntc_1", "_orig_lot_key": "1", "bidder": {"name_raw": "甲公司"}, "price": {"value": "100", "currency": "CNY"}},
        {"stage": "candidate", "rank": 1, "_source_notice_id": "ntc_2", "_orig_lot_key": "1", "bidder": {"name_raw": "乙公司"}, "price": {"value": "200", "currency": "CNY"}},
        {"stage": "candidate", "rank": 3, "_source_notice_id": "ntc_1", "_orig_lot_key": "1", "bidder": {"name_raw": "丙公司"}},
        {"stage": "candidate", "rank": 3, "_source_notice_id": "ntc_2", "_orig_lot_key": "1", "bidder": {"name_raw": "丁公司"}},
        {"stage": "candidate", "rank": 4, "_source_notice_id": "ntc_2", "_orig_lot_key": "1", "bidder": {"name_raw": "戊公司"}},
    ])
    ranks = [c["rank"] for c in folded]
    assert len(ranks) == len(set(ranks)) == 5 and ranks == [1, 2, 3, 4, 5]


def test_ws2b_consortium_lead_key_contract_supersede_and_multi_contract_sum():
    from miaoqia.domain_intelligence.application.projects import _lot_award_amount
    from miaoqia.domain_intelligence.domain.bidder_merge import BidderMergePolicy

    # 1. Comma / semicolon / dunhao / parenthetical consortium strings all map to the lead org key.
    lead = BidderMergePolicy.canonical_lead_org_key("上海申厚建设咨询事务所有限公司")
    assert BidderMergePolicy.canonical_lead_org_key("上海申厚建设咨询事务所有限公司,上海中洲会计师事务所有限公司") == lead
    assert BidderMergePolicy.canonical_lead_org_key("众安集团有限公司;浙江大瓯港建设集团有限公司") == BidderMergePolicy.canonical_lead_org_key("众安集团有限公司")
    assert BidderMergePolicy.canonical_lead_org_key("杭州同盈禾医疗器械有限公司、杭州沃克医疗器械有限公司") == BidderMergePolicy.canonical_lead_org_key("杭州同盈禾医疗器械有限公司")
    assert BidderMergePolicy.canonical_lead_org_key("中国市政工程西南设计研究总院有限公司（大连市勘察测绘研究院集团有限公司）") == BidderMergePolicy.canonical_lead_org_key("中国市政工程西南设计研究总院有限公司")

    # Merging award lead + contract comma-consortium must keep 1 winner row (never double count).
    ev = {"method": "rule", "extractor": "proc.test@0.1.0", "confidence": 0.95, "evidence_ref": ids.new("ev")}
    winners: list[dict] = []
    idx_map: dict[str, int] = {}
    win_seen: set[tuple] = set()
    flat_idx: set[int] = set()
    BidderMergePolicy.merge_winner_row(
        winners, idx_map, win_seen, flat_idx,
        {"id": "bdr_1", "stage": "award", "is_winner": True, "bidder": {"name_raw": "上海申厚建设咨询事务所有限公司", "prov": ev}, "price": {"value": "1012350", "currency": "CNY", "prov": ev}},
        source_stage="award",
    )
    BidderMergePolicy.merge_contract_supplier_row(
        winners, idx_map, win_seen,
        entry_id="lot_1",
        supplier={"name_raw": "上海申厚建设咨询事务所有限公司,上海中洲会计师事务所有限公司", "prov": ev},
        ctr_price={"value": "1012350", "currency": "CNY", "prov": ev},
        ctr_pk=None, ctr_pk_prov=None, ctr_items=None,
        row_id_fn=lambda k: f"bdr_{hash(k) & 0xFFFF}",
    )
    assert len(winners) == 1
    assert winners[0]["price"]["value"] == "1012350"

    # 2. Single-lot award -> contract with different supplier name & <=5% price supersedes in place.
    w2: list[dict] = []
    i2: dict[str, int] = {}
    s2: set[tuple] = set()
    BidderMergePolicy.merge_winner_row(
        w2, i2, s2, set(),
        {"id": "bdr_2", "stage": "award", "is_winner": True, "bidder": {"name_raw": "舟山市莲航船舶修造有限公司", "prov": ev}, "price": {"value": "1277210", "currency": "CNY", "prov": ev}},
        source_stage="award",
    )
    BidderMergePolicy.merge_contract_supplier_row(
        w2, i2, s2,
        entry_id="lot_2",
        supplier={"name_raw": "舟山市三江船舶修造有限公司", "prov": ev},
        ctr_price={"value": "1276584", "currency": "CNY", "prov": ev},
        ctr_pk=None, ctr_pk_prov=None, ctr_items=None,
        row_id_fn=lambda k: "bdr_2b",
    )
    assert len(w2) == 1
    assert w2[0]["bidder"]["name_raw"] == "舟山市三江船舶修造有限公司"
    assert w2[0]["price"]["value"] == "1276584"

    # Multi-winner title or >5% diff must NOT supersede in place.
    w3: list[dict] = []
    i3: dict[str, int] = {}
    s3: set[tuple] = set()
    BidderMergePolicy.merge_winner_row(
        w3, i3, s3, set(),
        {"id": "bdr_3", "stage": "award", "is_winner": True, "bidder": {"name_raw": "甲公司", "prov": ev}, "price": {"value": "1000000", "currency": "CNY", "prov": ev}},
        source_stage="award",
    )
    BidderMergePolicy.merge_contract_supplier_row(
        w3, i3, s3,
        entry_id="lot_3",
        supplier={"name_raw": "乙公司", "prov": ev},
        ctr_price={"value": "1000000", "currency": "CNY", "prov": ev},
        ctr_pk=None, ctr_pk_prov=None, ctr_items=None,
        row_id_fn=lambda k: "bdr_3b",
        is_multi_winner_title=True,
    )
    assert len(w3) == 2

    # 3. _lot_award_amount sums multiple contract winners even when price_kind is omitted (None).
    multi_ctr = [
        {"bidder": {"name_raw": "甲药业有限公司"}, "price": {"value": "4400000", "currency": "CNY", "prov": ev}},
        {"bidder": {"name_raw": "乙药业有限公司"}, "price": {"value": "3300000", "currency": "CNY", "prov": ev}},
        {"bidder": {"name_raw": "丙药业有限公司"}, "price": {"value": "3300000", "currency": "CNY", "prov": ev}},
    ]
    amt = _lot_award_amount(multi_ctr, 1, None)
    assert amt is not None and amt["value"] == "11000000"


def test_bootstrap_core_title_unwraps_central_soe_brackets():
    from miaoqia.domain_intelligence.application.projects import _bootstrap_core_title

    t1 = "（谈判采购）【四川省会东县多功能绿色浮选厂（年处理100万吨低品位磷矿）项目工程勘察钻探服务/7140-PS202612200234】采购公告"
    got1 = _bootstrap_core_title(t1, "tender")
    assert "四川省会东县多功能绿色浮选厂" in got1 and len(got1) >= 20

    t2 = "【华能上海分公司上海电力检修公司2027年度机组检修维护借工框架协议服务】招标公告"
    assert _bootstrap_core_title(t2, "tender") == "华能上海分公司上海电力检修公司2027年度机组检修维护借工框架协议服务"

    assert _bootstrap_core_title("【招标公告】", "tender") == ""

    t_amd = "（询比采购）【河南骏化合成氨10月-雾化喷头两套/7272-PS202610150174】采购变更公告（第5号）"
    assert _bootstrap_core_title(t_amd, "amendment") == ""


def test_contract_amount_over_50b_cny_not_promoted_to_project():
    from miaoqia.domain_intelligence.application.projects import _build_project_body

    ev = {"evidence_ref": "ev_" + "A" * 26, "confidence": 0.9, "method": "model", "extractor": "proc.llm-cleaner@0.8.0"}

    def _contract_notice(nid: str, amount_val: str) -> dict:
        return {
            "id": nid,
            "version": 1,
            "snapshot_ref": "snp_" + "B" * 26,
            "revision_ref": "exr_" + "C" * 26,
            "rights_tags": ["public"],
            "observed_at": "2026-12-11T04:00:00Z",
            "published_at": {"value": "2026-12-11T04:00:00Z", "precision": "day", "prov": ev},
            "notice_type": "contract",
            "title": {"value": "四川省南充市营山县2026年中央财政国土绿化项目一标段合同公告", "prov": ev},
            "buyer": {"name_raw": "营山县林业局", "prov": ev},
            "contract": {
                "id": "ctr_" + "D" * 26,
                "supplier": {"name_raw": "四川烁骏建筑工程有限公司", "prov": ev},
                "amount": {"value": amount_val, "currency": "CNY", "raw": amount_val, "prov": ev},
            },
            "lots": [{"lot_key": "1", "name": {"value": "一标段", "prov": ev}}],
        }

    pid = "pp_" + "E" * 26
    bad_body = _build_project_body([_contract_notice("ntc_" + "1" * 26, "169892841500")], pid)
    assert "award_amount" not in bad_body
    assert "award_amount" not in bad_body["lots"][0]
    assert bad_body["lots"][0]["winners"][0]["bidder"]["name_raw"] == "四川烁骏建筑工程有限公司"
    assert "price" not in bad_body["lots"][0]["winners"][0]

    good_body = _build_project_body([_contract_notice("ntc_" + "2" * 26, "16989284.15")], pid)
    assert good_body["award_amount"]["value"] == "16989284.15"
    assert good_body["lots"][0]["award_amount"]["value"] == "16989284.15"
    assert good_body["lots"][0]["winners"][0]["price"]["value"] == "16989284.15"


def test_batch_f4_lot_award_amount_and_unnumbered_contract_routing():
    from miaoqia.domain_intelligence.application.projects import _collect_group_project_lots, _lot_award_amount

    ev = {"evidence_ref": "ev_" + "A" * 26, "confidence": 0.95, "method": "rule", "extractor": "proc.test@0.1.0"}
    winners = [
        {"bidder": {"name_raw": "甲公司"}, "price": {"value": "1000000", "currency": "CNY", "prov": ev}},
        {"bidder": {"name_raw": "乙公司"}, "price": {"value": "2000000", "currency": "CNY", "prov": ev}},
        {"bidder": {"name_raw": "丙公司"}, "price": {"value": "3000000", "currency": "CNY", "prov": ev}},
    ]
    # Partial contracts (1M + 2M = 3M) < sum(winners) (6M): must NOT truncate lot.award_amount below winner sum.
    partial_ctr = {"value": "3000000", "currency": "CNY", "prov": ev}
    got_partial = _lot_award_amount(winners, 1, None, contract_award=partial_ctr, has_multi_distinct_contracts=True)
    assert got_partial is not None and got_partial["value"] == "6000000"

    # Full contracts (7M) >= sum(winners) (6M): returns contract_award.
    full_ctr = {"value": "7000000", "currency": "CNY", "prov": ev}
    got_full = _lot_award_amount(winners, 1, None, contract_award=full_ctr, has_multi_distinct_contracts=True)
    assert got_full is not None and got_full["value"] == "7000000"

    # Multi-lot project: unnumbered contract notices route to matching named sibling lots via contract.supplier.
    award_notice = {
        "id": "ntc_" + "1" * 26,
        "version": 1,
        "notice_type": "award",
        "published_at": {"value": "2026-11-16T00:00:00Z", "precision": "day", "prov": ev},
        "observed_at": "2026-11-16T01:00:00Z",
        "title": {"value": "某卫健局设备采购项目中标公告", "prov": ev},
        "lots": [
            {
                "lot_key": "1",
                "name": {"value": "标项一", "prov": ev},
                "bid_results": [{"id": "bdr_1", "stage": "award", "is_winner": True, "bidder": {"name_raw": "甲医疗有限公司", "prov": ev}, "price": {"value": "2480000", "currency": "CNY", "prov": ev}}],
            },
            {
                "lot_key": "2",
                "name": {"value": "标项二", "prov": ev},
                "bid_results": [{"id": "bdr_2", "stage": "award", "is_winner": True, "bidder": {"name_raw": "乙医疗有限公司", "prov": ev}, "price": {"value": "1199700", "currency": "CNY", "prov": ev}}],
            },
            {
                "lot_key": "3",
                "name": {"value": "标项三", "prov": ev},
                "bid_results": [{"id": "bdr_3", "stage": "award", "is_winner": True, "bidder": {"name_raw": "丙医疗有限公司", "prov": ev}, "price": {"value": "2398000", "currency": "CNY", "prov": ev}}],
            },
        ],
    }
    ctr_lot2 = {
        "id": "ntc_" + "2" * 26,
        "version": 1,
        "notice_type": "contract",
        "published_at": {"value": "2026-12-09T00:00:00Z", "precision": "day", "prov": ev},
        "observed_at": "2026-12-09T01:00:00Z",
        "title": {"value": "某卫健局设备采购合同公告", "prov": ev},
        "contract": {
            "id": "ctr_" + "2" * 26,
            "supplier": {"name_raw": "乙医疗有限公司", "prov": ev},
            "amount": {"value": "1199700", "currency": "CNY", "prov": ev},
        },
        "lots": [{"lot_key": "1"}],
    }
    ctr_lot3 = {
        "id": "ntc_" + "3" * 26,
        "version": 1,
        "notice_type": "contract",
        "published_at": {"value": "2026-12-09T00:00:00Z", "precision": "day", "prov": ev},
        "observed_at": "2026-12-09T01:00:00Z",
        "title": {"value": "某卫健局设备采购合同公告", "prov": ev},
        "contract": {
            "id": "ctr_" + "3" * 26,
            "supplier": {"name_raw": "丙医疗有限公司", "prov": ev},
            "amount": {"value": "2398000", "currency": "CNY", "prov": ev},
        },
        "lots": [{"lot_key": "1"}],
    }
    lots, _, _ = _collect_group_project_lots([award_notice, ctr_lot2, ctr_lot3], "pp_" + "F" * 26, 1)
    by_lk = {l["lot_key"]: l for l in lots}
    assert len(by_lk["1"]["winners"]) == 1 and by_lk["1"]["award_amount"]["value"] == "2480000"
    assert len(by_lk["2"]["winners"]) == 1 and by_lk["2"]["award_amount"]["value"] == "1199700"
    assert len(by_lk["3"]["winners"]) == 1 and by_lk["3"]["award_amount"]["value"] == "2398000"





