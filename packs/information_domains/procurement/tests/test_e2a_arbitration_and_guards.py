"""Targeted tests for Stage E2 Workstream E2-A (guards, money v4, voided notices, Tier-B unlock, field isolation)."""
from __future__ import annotations

from decimal import Decimal

from miaoqia.evidence.application import overlay_composer
from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.canon.amount_policy import should_prefer_max_price
from miaoqia.sdk.validation import evidence_links
from miaoqia_pack_procurement.extractors.llm_verified import verify_model_extraction
from miaoqia_pack_procurement.extractors.micro_arbiters import ProcurementEnrichmentCleaner
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.extractors.spec_filter import is_valid_model_or_spec
from miaoqia_pack_procurement.invariants import NoticeInvariantSpec


def test_spec_filter_rejects_generic_hardware_interfaces_as_model():
    assert is_valid_model_or_spec("1G千兆电口", is_model=True) is False
    assert is_valid_model_or_spec("2.5 寸3.84TB NVMe U.2", is_model=True) is False
    assert is_valid_model_or_spec("16GB RDIMM,DDR5,5600", is_model=True) is False
    assert is_valid_model_or_spec("BeneVision N15", is_model=True) is True
    assert is_valid_model_or_spec("uCT 760", is_model=True) is True
    assert is_valid_model_or_spec("HL-L5210DN", is_model=True) is True


def test_amount_policy_blocks_unit_ceiling_inversion():
    assert should_prefer_max_price(Decimal("4240000"), Decimal("40000")) is False
    assert should_prefer_max_price(Decimal("1000000"), Decimal("500000"), mp_raw="控制单价：500000元/台") is False
    assert should_prefer_max_price(
        Decimal("50000000"),
        Decimal("1000000"),
        budget_raw="项目总投资5000万元",
    ) is True


def test_notice_invariant_spec_v4_tight_ratio_and_macro_drop():
    fact_hi = {
        "budget": {"value": "100000", "currency": "CNY"},
        "max_price": {"value": "110000", "currency": "CNY"},
    }
    rep_hi = NoticeInvariantSpec.enforce_notice_money_invariants(fact_hi)
    assert "max_price" not in fact_hi
    assert any("dropped_notice_max_price:" in r for r in rep_hi)

    fact_ok = {
        "budget": {"value": "100000", "currency": "CNY"},
        "max_price": {"value": "104000", "currency": "CNY"},
    }
    rep_ok = NoticeInvariantSpec.enforce_notice_money_invariants(fact_ok)
    assert rep_ok == []
    assert fact_ok["max_price"]["value"] == "104000"

    doc = Document({
        "snapshot_ref": "snp_" + "M" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "本项目总投资：34.1亿元。"},
            {"index": 1, "kind": "paragraph", "text": "工程概算总投资：34.1亿元。"},
            {"index": 2, "kind": "paragraph", "text": "计划总投资：34.1亿元。"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.test@1.0.0")
    sp0 = NoticeInvariantSpec.verify_quote_span(doc, "34.1亿元", block=0)
    sp1 = NoticeInvariantSpec.verify_quote_span(doc, "34.1亿元", block=1)
    sp2 = NoticeInvariantSpec.verify_quote_span(doc, "34.1亿元", block=2)
    assert sp0 is not None and sp1 is not None and sp2 is not None
    fact_macro = {
        "budget": {"value": "3410000000", "currency": "CNY", "prov": ctx.prov(sp0, 1.0, method="rule")},
        "max_price": {"value": "3410000000", "currency": "CNY", "prov": ctx.prov(sp1, 1.0, method="rule")},
        "award_amount": {"value": "3410000000", "currency": "CNY", "prov": ctx.prov(sp2, 1.0, method="rule")},
    }
    NoticeInvariantSpec.enforce_notice_money_invariants(fact_macro, doc=doc, evidence_pool=ctx.evidence)
    assert "budget" not in fact_macro
    assert "max_price" not in fact_macro
    assert "award_amount" not in fact_macro


def test_llm_verified_rejects_macro_max_price_award_and_invalid_orgs():
    doc = Document({
        "snapshot_ref": "snp_" + "L" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{
            "index": 0,
            "kind": "paragraph",
            "text": "某某设备采购中标公告\n采购人：中国/迈瑞\n招标代理：对项目2025-XX-001\n项目总投资：5000万元\n",
        }],
    })
    ctx = ExtractionContext(doc, "proc.llm-verified@1.0.0")
    res = verify_model_extraction(
        doc,
        ctx,
        {
            "notice_type": "tender",
            "title_quote": "某某设备采购中标公告",
            "buyer_quote": "中国/迈瑞",
            "agency_quote": "对项目2025-XX-001",
            "max_price_quote": "5000万元",
            "award_amount_quote": "5000万元",
        },
        default_confidence=0.88,
        pure_invariant_mode=True,
    )
    assert res.facts
    fact = res.facts[0]
    assert "buyer" not in fact
    assert "agency" not in fact
    assert "max_price" not in fact
    assert "award_amount" not in fact
    warn_codes = {w["code"] for w in (fact.get("quality", {}).get("warnings") or res.warnings)}
    assert "UNVERIFIED_MODEL_ORG" in warn_codes


def test_body_level_voided_and_terminated_result_notices_p6_26_p6_35():
    # P6_26 style: award-titled notice with 0 winners and "二、项目终止的原因"
    doc_term = Document({
        "snapshot_ref": "snp_" + "T" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某县信息化项目中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某县卫生健康局"},
            {"index": 2, "kind": "paragraph", "text": "二、项目终止的原因\n采购任务取消"},
        ],
    })
    r_term = ResultNoticeExtractor().extract(doc_term, ExtractionContext(doc_term, "proc.result-notice@0.2.36"))
    assert r_term.facts
    assert r_term.facts[0]["notice_type"] == "termination"
    assert r_term.facts[0]["ending"]["ending_type"] == "terminated"
    assert not any(w["code"] == "NO_RESULT" for w in r_term.warnings)

    # P6_35 style: award-titled notice with 0 winners and "八、废标理由："
    doc_void = Document({
        "snapshot_ref": "snp_" + "V" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某医院检验设备采购结果公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市人民医院"},
            {"index": 2, "kind": "paragraph", "text": "八、废标理由：有效投标人不足三家"},
        ],
    })
    r_void = ResultNoticeExtractor().extract(doc_void, ExtractionContext(doc_void, "proc.result-notice@0.2.36"))
    assert r_void.facts
    assert r_void.facts[0]["notice_type"] == "failure"
    assert r_void.facts[0]["ending"]["ending_type"] == "voided"
    assert not any(w["code"] == "NO_RESULT" for w in r_void.warnings)

    # Tier-B overlay upgrade on 0-winner award notice
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "title": {"value": "某医院检验设备采购结果公告"},
        "lots": [{"lot_key": "1"}],
    }
    applied, _ = cleaner._apply_full_notice_overlay(
        composed,
        {
            "notice_type": "failure",
            "ending": {"ending_type": "voided", "reason": {"value": "有效投标人不足三家"}},
        },
    )
    assert "notice_type" in applied
    assert composed["notice_type"] == "failure"
    assert composed["ending"]["ending_type"] == "voided"


def test_field_tier_protects_valid_buyer_and_unlocks_tier_c_fields():
    cleaner = ProcurementEnrichmentCleaner()
    doc = Document({
        "snapshot_ref": "snp_" + "A" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{
            "index": 0,
            "kind": "paragraph",
            "text": "采购人：某市第一人民医院 预算金额：100万元 预算金额：120万元 项目编号：OLD-01 NEW-02 医疗监护仪采购",
        }],
    })
    ctx = ExtractionContext(doc, "proc.test@1.0.0")
    sp_buyer = NoticeInvariantSpec.verify_quote_span(doc, "某市第一人民医院")
    sp_b_old = NoticeInvariantSpec.verify_quote_span(doc, "100万元")
    sp_b_new = NoticeInvariantSpec.verify_quote_span(doc, "120万元")
    sp_pc_old = NoticeInvariantSpec.verify_quote_span(doc, "OLD-01")
    sp_pc_new = NoticeInvariantSpec.verify_quote_span(doc, "NEW-02")
    sp_cat = NoticeInvariantSpec.verify_quote_span(doc, "医疗监护仪采购")
    assert all(x is not None for x in (sp_buyer, sp_b_old, sp_b_new, sp_pc_old, sp_pc_new, sp_cat))

    rule_fact = {
        "notice_type": "tender",
        "title": ctx.text(sp_cat, method="rule"),
        "buyer": {"name_raw": "某市第一人民医院", "prov": ctx.prov(sp_buyer, 1.0, method="rule")},
        "budget": {"value": "1000000", "currency": "CNY", "prov": ctx.prov(sp_b_old, 1.0, method="rule")},
        "project_code": {"value": "OLD-01", "prov": ctx.prov(sp_pc_old, 1.0, method="rule")},
        "lots": [{"lot_key": "1"}],
    }
    assert cleaner.field_tier("buyer", rule_fact["buyer"]) == "tier_a"
    assert cleaner.field_tier("budget", rule_fact["budget"]) == "tier_c"
    assert cleaner.field_tier("project_code", rule_fact["project_code"]) == "tier_c"
    assert cleaner.field_tier("lots", rule_fact["lots"]) == "tier_c"

    full_fact = {
        "notice_type": "tender",
        "buyer": {"name_raw": "某市第二人民医院", "prov": ctx.prov(sp_buyer, 0.9, method="model")},
        "budget": {"value": "1200000", "currency": "CNY", "prov": ctx.prov(sp_b_new, 0.9, method="model")},
        "project_code": {"value": "NEW-02", "prov": ctx.prov(sp_pc_new, 0.9, method="model")},
    }
    applied, blocked = cleaner._apply_full_notice_overlay(rule_fact, full_fact)
    assert "buyer" in blocked
    assert rule_fact["buyer"]["name_raw"] == "某市第一人民医院"
    assert "budget" in applied
    assert rule_fact["budget"]["value"] == "1200000"
    assert "project_code" in applied
    assert rule_fact["project_code"]["value"] == "NEW-02"


def test_overlay_composer_field_level_fault_isolation():
    cleaner = ProcurementEnrichmentCleaner()
    doc = Document({
        "snapshot_ref": "snp_" + "I" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{
            "index": 0,
            "kind": "paragraph",
            "text": "某市第一人民医院监护仪采购公告 预算金额：120万元 张三 13800138000",
        }],
    })
    ctx = ExtractionContext(doc, "proc.test@1.0.0")
    sp_title = NoticeInvariantSpec.verify_quote_span(doc, "某市第一人民医院监护仪采购公告")
    sp_buyer = NoticeInvariantSpec.verify_quote_span(doc, "某市第一人民医院")
    sp_bgt = NoticeInvariantSpec.verify_quote_span(doc, "120万元")
    sp_cat = NoticeInvariantSpec.verify_quote_span(doc, "监护仪")
    sp_phone = NoticeInvariantSpec.verify_quote_span(doc, "13800138000")
    assert all(x is not None for x in (sp_title, sp_buyer, sp_bgt, sp_cat, sp_phone))

    rule_fact = {
        "notice_type": "tender",
        "title": ctx.text(sp_title, method="rule"),
        "buyer": {"name_raw": "某市第一人民医院", "prov": ctx.prov(sp_buyer, 1.0, method="rule")},
        "lots": [{"lot_key": "1"}],
    }
    rule_ev = dict(ctx.evidence)
    ov_ctx = ExtractionContext(doc, "proc.overlay-v3.test@3.0.0")
    bad_prov = ov_ctx.prov(sp_phone, 0.9, method="model")
    full_ov = {
        "full_notice_fact": {
            "notice_type": "tender",
            "budget": {"value": "1200000", "currency": "CNY", "prov": ov_ctx.prov(sp_bgt, 0.9, method="model")},
            "subject_categories": [{
                "category": {
                    "scheme": "miaoqia:procurement-subject",
                    "scheme_version": "1.0.0",
                    "code": "medical_equipment",
                    "confidence": 0.9,
                },
                "prov": ov_ctx.prov(sp_cat, 0.9, method="model"),
                "scope": "notice_subject",
                "source_field": "/title/value",
            }],
            # Deliberately corrupt contact literal (mismatches quote span -> semantic validator error)
            "contacts": [{"role": "buyer", "phone": "00000000000", "phone_prov": bad_prov}],
        }
    }
    comp = overlay_composer.compose(
        doc,
        rule_fact,
        [full_ov],
        cleaner_port=cleaner,
        rule_evidence=rule_ev,
        overlay_evidence=ov_ctx.evidence,
    )
    assert comp.fell_back_to_rule is False, comp.validation_errors
    assert any("contacts" in p for p in comp.isolated_fields)
    assert "phone" not in comp.composed_fact["contacts"][0]
    assert comp.composed_fact["budget"]["value"] == "1200000"
    assert comp.composed_fact["subject_categories"][0]["category"]["code"] == "medical_equipment"
    ev_refs = {ref for _, ref in evidence_links([comp.composed_fact])}
    assert ev_refs <= set(comp.evidence.keys())


def test_phase1_weak_rule_buyer_override_and_corrupt_org_detection():
    """Phase 1: corrupt rule buyers (CJK space, role tag, glued orgs) and weak HTML buyers lose to verified LLM."""
    cleaner = ProcurementEnrichmentCleaner()
    cases = [
        (
            "华能（浙江）能源开发有限公司海风项目招标公告",
            "华能（浙江）能源开发有 限公司",
            "华能（浙江）能源开发有限公司",
        ),
        (
            "封丘县人民医院医疗设备采购公告",
            "封丘县人民医院（异议受理单位）",
            "封丘县人民医院",
        ),
        (
            "中国电建集团江西省水电工程局有限公司变压器采购公告",
            "国家电网有限公司",
            "中国电建集团江西省水电工程局有限公司",
        ),
        (
            "成都市郫都区市政改造工程招标公告",
            "成都市郫都区城镇建设技术服务中心",
            "成都市西汇投资集团有限公司",
        ),
        (
            "朝阳通信服务项目招标公告",
            "中国电信股份有限公司朝阳分公司、中国电信集团有限公司朝阳分公司",
            "中国电信股份有限公司朝阳分公司",
        ),
    ]
    for title_txt, rule_buyer, llm_buyer in cases:
        doc = Document({
            "snapshot_ref": "snp_" + "r" * 26,
            "pipeline_version": "test@1.0.0",
            "media_type": "text/html",
            "blocks": [
                {"index": 0, "kind": "heading", "text": title_txt},
                {"index": 1, "kind": "paragraph", "text": f"招标人：{rule_buyer}；{llm_buyer}"},
            ],
        })
        ctx = ExtractionContext(doc, "proc.test@1.0.0")
        sp_title = NoticeInvariantSpec.verify_quote_span(doc, title_txt)
        sp_rb = NoticeInvariantSpec.verify_quote_span(doc, rule_buyer)
        sp_lb = NoticeInvariantSpec.verify_quote_span(doc, llm_buyer)
        assert sp_title and sp_rb and sp_lb
        rule_fact = {
            "notice_type": "tender",
            "title": ctx.text(sp_title, method="rule"),
            "buyer": {"name_raw": rule_buyer, "prov": ctx.prov(sp_rb, 1.0, method="rule")},
            "lots": [{"lot_key": "1"}],
        }
        ov_ctx = ExtractionContext(doc, "proc.overlay-v3.test@3.0.0")
        full_ov = {
            "full_notice_fact": {
                "notice_type": "tender",
                "buyer": {"name_raw": llm_buyer, "prov": ov_ctx.prov(sp_lb, 0.95, method="model")},
            }
        }
        comp = overlay_composer.compose(
            doc,
            rule_fact,
            [full_ov],
            cleaner_port=cleaner,
            rule_evidence=dict(ctx.evidence),
            overlay_evidence=ov_ctx.evidence,
        )
        assert comp.fell_back_to_rule is False, comp.validation_errors
        assert comp.composed_fact["buyer"]["name_raw"] == llm_buyer, (title_txt, comp.composed_fact["buyer"])


def test_phase1_buyer_override_guards_agency_and_legit_village_committee():
    """P1-2c: never replace buyer with agency (even in title) or override formal 村民委员会; bare 下邵村 still upgrades."""
    cleaner = ProcurementEnrichmentCleaner()
    # 1. Agency in title MUST NOT override weak-rule buyer
    doc_ag = Document({
        "snapshot_ref": "snp_" + "a" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "华信招标代理有限公司关于某设备采购公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市中心医院；代理机构：华信招标代理有限公司"},
        ],
    })
    ctx_ag = ExtractionContext(doc_ag, "proc.test@1.0.0")
    sp_t = NoticeInvariantSpec.verify_quote_span(doc_ag, "华信招标代理有限公司关于某设备采购公告")
    sp_b = NoticeInvariantSpec.verify_quote_span(doc_ag, "某市中心医院")
    sp_a = NoticeInvariantSpec.verify_quote_span(doc_ag, "华信招标代理有限公司")
    assert sp_t and sp_b and sp_a
    rule_ag = {
        "notice_type": "tender",
        "title": ctx_ag.text(sp_t, method="rule"),
        "buyer": {"name_raw": "某市中心医院", "prov": ctx_ag.prov(sp_b, 1.0, method="rule")},
        "agency": {"name_raw": "华信招标代理有限公司", "prov": ctx_ag.prov(sp_a, 1.0, method="rule")},
        "lots": [{"lot_key": "1"}],
    }
    ov_ag = ExtractionContext(doc_ag, "proc.overlay-v3.test@3.0.0")
    comp_ag = overlay_composer.compose(
        doc_ag,
        rule_ag,
        [{"full_notice_fact": {
            "notice_type": "tender",
            "buyer": {"name_raw": "华信招标代理有限公司", "prov": ov_ag.prov(sp_a, 0.95, method="model")},
        }}],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx_ag.evidence),
        overlay_evidence=ov_ag.evidence,
    )
    assert comp_ag.composed_fact["buyer"]["name_raw"] == "某市中心医院"

    # 2. Legitimate 村民委员会 MUST NOT be overridden via c_is_sub_admin
    doc_vc = Document({
        "snapshot_ref": "snp_" + "v" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "农村饮水安全改造项目招标公告"},
            {"index": 1, "kind": "paragraph", "text": "招标人：青溪镇青山村民委员会；实施单位：某建设有限公司"},
        ],
    })
    ctx_vc = ExtractionContext(doc_vc, "proc.test@1.0.0")
    sp_vt = NoticeInvariantSpec.verify_quote_span(doc_vc, "农村饮水安全改造项目招标公告")
    sp_vb = NoticeInvariantSpec.verify_quote_span(doc_vc, "青溪镇青山村民委员会")
    sp_vo = NoticeInvariantSpec.verify_quote_span(doc_vc, "某建设有限公司")
    assert sp_vt and sp_vb and sp_vo
    rule_vc = {
        "notice_type": "tender",
        "title": ctx_vc.text(sp_vt, method="rule"),
        "buyer": {"name_raw": "青溪镇青山村民委员会", "prov": ctx_vc.prov(sp_vb, 1.0, method="rule")},
        "lots": [{"lot_key": "1"}],
    }
    ov_vc = ExtractionContext(doc_vc, "proc.overlay-v3.test@3.0.0")
    comp_vc = overlay_composer.compose(
        doc_vc,
        rule_vc,
        [{"full_notice_fact": {
            "notice_type": "tender",
            "buyer": {"name_raw": "某建设有限公司", "prov": ov_vc.prov(sp_vo, 0.95, method="model")},
        }}],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx_vc.evidence),
        overlay_evidence=ov_vc.evidence,
    )
    assert comp_vc.composed_fact["buyer"]["name_raw"] == "青溪镇青山村民委员会"

    # 3. Bare village place leak 下邵村 IS still overridden by 武义县白洋投资管理有限公司
    doc_xs = Document({
        "snapshot_ref": "snp_" + "w" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "工业园配套道路项目招标公告"},
            {"index": 1, "kind": "paragraph", "text": "地点：下邵村；招标人：武义县白洋投资管理有限公司"},
        ],
    })
    ctx_xs = ExtractionContext(doc_xs, "proc.test@1.0.0")
    sp_xt = NoticeInvariantSpec.verify_quote_span(doc_xs, "工业园配套道路项目招标公告")
    sp_xb = NoticeInvariantSpec.verify_quote_span(doc_xs, "下邵村")
    sp_xo = NoticeInvariantSpec.verify_quote_span(doc_xs, "武义县白洋投资管理有限公司")
    assert sp_xt and sp_xb and sp_xo
    rule_xs = {
        "notice_type": "tender",
        "title": ctx_xs.text(sp_xt, method="rule"),
        "buyer": {"name_raw": "下邵村", "prov": ctx_xs.prov(sp_xb, 1.0, method="rule")},
        "lots": [{"lot_key": "1"}],
    }
    ov_xs = ExtractionContext(doc_xs, "proc.overlay-v3.test@3.0.0")
    comp_xs = overlay_composer.compose(
        doc_xs,
        rule_xs,
        [{"full_notice_fact": {
            "notice_type": "tender",
            "buyer": {"name_raw": "武义县白洋投资管理有限公司", "prov": ov_xs.prov(sp_xo, 0.95, method="model")},
        }}],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx_xs.evidence),
        overlay_evidence=ov_xs.evidence,
    )
    assert comp_xs.composed_fact["buyer"]["name_raw"] == "武义县白洋投资管理有限公司"


def test_phase1_bidirectional_notice_type_arbitration():
    """Phase 1 (with real schema `bidder` key): award<->candidate, award guard, tender/amendment->award/contract."""
    cleaner = ProcurementEnrichmentCleaner()
    # 1. award (no valid award bidder) -> candidate
    doc1 = Document({
        "snapshot_ref": "snp_" + "c" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "天津某机电设备项目评标结果公示"},
            {"index": 1, "kind": "paragraph", "text": "第一中标候选人：甲机电有限公司，投标报价：120万元"},
        ],
    })
    ctx1 = ExtractionContext(doc1, "proc.test@1.0.0")
    sp_t1 = NoticeInvariantSpec.verify_quote_span(doc1, "天津某机电设备项目评标结果公示")
    sp_w1 = NoticeInvariantSpec.verify_quote_span(doc1, "甲机电有限公司")
    sp_p1 = NoticeInvariantSpec.verify_quote_span(doc1, "120万元")
    assert sp_t1 and sp_w1 and sp_p1
    rule_fact1 = {
        "notice_type": "award",
        "title": ctx1.text(sp_t1, method="rule"),
        "award_amount": {"value": "1200000", "currency": "CNY", "prov": ctx1.prov(sp_p1, 0.9, method="rule")},
        "lots": [{"lot_key": "1"}],
    }
    ov_ctx1 = ExtractionContext(doc1, "proc.overlay-v3.test@3.0.0")
    full_ov1 = {
        "full_notice_fact": {
            "notice_type": "candidate",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "id": ov_ctx1.new_id("bdr", "1", "candidate", "甲机电有限公司"),
                    "stage": "candidate",
                    "rank": 1,
                    "is_winner": False,
                    "bidder": {"name_raw": "甲机电有限公司", "prov": ov_ctx1.prov(sp_w1, 0.95, method="model")},
                    "price": {"value": "1200000", "currency": "CNY", "prov": ov_ctx1.prov(sp_p1, 0.95, method="model")},
                }],
            }],
        }
    }
    comp1 = overlay_composer.compose(
        doc1,
        rule_fact1,
        [full_ov1],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx1.evidence),
        overlay_evidence=ov_ctx1.evidence,
    )
    assert comp1.fell_back_to_rule is False, comp1.validation_errors
    assert comp1.composed_fact["notice_type"] == "candidate"
    assert "award_amount" not in comp1.composed_fact

    # 1b. P0 negative guard: award ALREADY having valid award `bidder` MUST NOT downgrade to candidate!
    doc1b = Document({
        "snapshot_ref": "snp_" + "e" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某医院监护仪项目中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "中标供应商：甲医疗有限公司，中标金额：120万元"},
        ],
    })
    ctx1b = ExtractionContext(doc1b, "proc.test@1.0.0")
    sp_t1b = NoticeInvariantSpec.verify_quote_span(doc1b, "某医院监护仪项目中标结果公告")
    sp_w1b = NoticeInvariantSpec.verify_quote_span(doc1b, "甲医疗有限公司")
    sp_p1b = NoticeInvariantSpec.verify_quote_span(doc1b, "120万元")
    assert sp_t1b and sp_w1b and sp_p1b
    rule_fact1b = {
        "notice_type": "award",
        "title": ctx1b.text(sp_t1b, method="rule"),
        "award_amount": {"value": "1200000", "currency": "CNY", "prov": ctx1b.prov(sp_p1b, 0.95, method="rule")},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": ctx1b.new_id("bdr", "1", "award", "甲医疗有限公司"),
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "甲医疗有限公司", "prov": ctx1b.prov(sp_w1b, 0.95, method="rule")},
                "price": {"value": "1200000", "currency": "CNY", "prov": ctx1b.prov(sp_p1b, 0.95, method="rule")},
            }],
        }],
    }
    ov_ctx1b = ExtractionContext(doc1b, "proc.overlay-v3.test@3.0.0")
    comp1b = overlay_composer.compose(
        doc1b,
        rule_fact1b,
        [{"full_notice_fact": {
            "notice_type": "candidate",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "id": ov_ctx1b.new_id("bdr", "1", "candidate", "甲医疗有限公司"),
                    "stage": "candidate",
                    "rank": 1,
                    "is_winner": False,
                    "bidder": {"name_raw": "甲医疗有限公司", "prov": ov_ctx1b.prov(sp_w1b, 0.9, method="model")},
                }],
            }],
        }}],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx1b.evidence),
        overlay_evidence=ov_ctx1b.evidence,
    )
    assert comp1b.fell_back_to_rule is False, comp1b.validation_errors
    assert comp1b.composed_fact["notice_type"] == "award"
    assert comp1b.composed_fact["award_amount"]["value"] == "1200000"

    # 1c. candidate -> award (real `bidder` key, no 候选人 in title)
    ov_ctx1c = ExtractionContext(doc1b, "proc.overlay-v3.test@3.0.0")
    rule_fact1c = {
        "notice_type": "candidate",
        "title": ctx1b.text(sp_t1b, method="rule"),
        "lots": [{"lot_key": "1"}],
    }
    comp1c = overlay_composer.compose(
        doc1b,
        rule_fact1c,
        [{"full_notice_fact": {
            "notice_type": "award",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "id": ov_ctx1c.new_id("bdr", "1", "award", "甲医疗有限公司"),
                    "stage": "award",
                    "is_winner": True,
                    "bidder": {"name_raw": "甲医疗有限公司", "prov": ov_ctx1c.prov(sp_w1b, 0.95, method="model")},
                    "price": {"value": "1200000", "currency": "CNY", "prov": ov_ctx1c.prov(sp_p1b, 0.95, method="model")},
                }],
            }],
        }}],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx1b.evidence),
        overlay_evidence=ov_ctx1c.evidence,
    )
    assert comp1c.fell_back_to_rule is False, comp1c.validation_errors
    assert comp1c.composed_fact["notice_type"] == "award"

    # 1d. tender -> award (no prior bid_results)
    rule_fact1d = {
        "notice_type": "tender",
        "title": ctx1b.text(sp_t1b, method="rule"),
        "lots": [{"lot_key": "1"}],
    }
    comp1d = overlay_composer.compose(
        doc1b,
        rule_fact1d,
        [{"full_notice_fact": {
            "notice_type": "award",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "id": ov_ctx1c.new_id("bdr", "1", "award", "甲医疗有限公司"),
                    "stage": "award",
                    "is_winner": True,
                    "bidder": {"name_raw": "甲医疗有限公司", "prov": ov_ctx1c.prov(sp_w1b, 0.95, method="model")},
                    "price": {"value": "1200000", "currency": "CNY", "prov": ov_ctx1c.prov(sp_p1b, 0.95, method="model")},
                }],
            }],
        }}],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx1b.evidence),
        overlay_evidence=ov_ctx1c.evidence,
    )
    assert comp1d.fell_back_to_rule is False, comp1d.validation_errors
    assert comp1d.composed_fact["notice_type"] == "award"

    # 1e. P1-1: amendment -> award MUST clear mutually exclusive `amendment`
    rule_fact1e = {
        "notice_type": "amendment",
        "title": ctx1b.text(sp_t1b, method="rule"),
        "amendment": {"amends_notice_ids": [], "changes": []},
        "lots": [{"lot_key": "1"}],
    }
    comp1e = overlay_composer.compose(
        doc1b,
        rule_fact1e,
        [{"full_notice_fact": {
            "notice_type": "award",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "id": ov_ctx1c.new_id("bdr", "1", "award", "甲医疗有限公司"),
                    "stage": "award",
                    "is_winner": True,
                    "bidder": {"name_raw": "甲医疗有限公司", "prov": ov_ctx1c.prov(sp_w1b, 0.95, method="model")},
                    "price": {"value": "1200000", "currency": "CNY", "prov": ov_ctx1c.prov(sp_p1b, 0.95, method="model")},
                }],
            }],
        }}],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx1b.evidence),
        overlay_evidence=ov_ctx1c.evidence,
    )
    assert comp1e.fell_back_to_rule is False, comp1e.validation_errors
    assert comp1e.composed_fact["notice_type"] == "award"
    assert "amendment" not in comp1e.composed_fact

    # 2. tender -> contract AND amendment -> contract (clearing `amendment`)
    doc2 = Document({
        "snapshot_ref": "snp_" + "d" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某医院信息化维保项目合同公告"},
            {"index": 1, "kind": "paragraph", "text": "供应商：乙信息有限公司，合同金额：80万元"},
        ],
    })
    ctx2 = ExtractionContext(doc2, "proc.test@1.0.0")
    sp_t2 = NoticeInvariantSpec.verify_quote_span(doc2, "某医院信息化维保项目合同公告")
    sp_s2 = NoticeInvariantSpec.verify_quote_span(doc2, "乙信息有限公司")
    sp_a2 = NoticeInvariantSpec.verify_quote_span(doc2, "80万元")
    assert sp_t2 and sp_s2 and sp_a2
    rule_fact2 = {
        "notice_type": "tender",
        "title": ctx2.text(sp_t2, method="rule"),
        "lots": [{"lot_key": "1"}],
    }
    ov_ctx2 = ExtractionContext(doc2, "proc.overlay-v3.test@3.0.0")
    full_ov2 = {
        "full_notice_fact": {
            "notice_type": "contract",
            "contract": {
                "supplier": {"name_raw": "乙信息有限公司", "prov": ov_ctx2.prov(sp_s2, 0.95, method="model")},
                "amount": {"value": "800000", "currency": "CNY", "prov": ov_ctx2.prov(sp_a2, 0.95, method="model")},
            },
        }
    }
    comp2 = overlay_composer.compose(
        doc2,
        rule_fact2,
        [full_ov2],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx2.evidence),
        overlay_evidence=ov_ctx2.evidence,
    )
    assert comp2.fell_back_to_rule is False, comp2.validation_errors
    assert comp2.composed_fact["notice_type"] == "contract"
    assert comp2.composed_fact["contract"]["amount"]["value"] == "800000"

    rule_fact2_amd = {
        "notice_type": "amendment",
        "title": ctx2.text(sp_t2, method="rule"),
        "amendment": {"amends_notice_ids": [], "changes": []},
        "lots": [{"lot_key": "1"}],
    }
    comp2_amd = overlay_composer.compose(
        doc2,
        rule_fact2_amd,
        [full_ov2],
        cleaner_port=cleaner,
        rule_evidence=dict(ctx2.evidence),
        overlay_evidence=ov_ctx2.evidence,
    )
    assert comp2_amd.fell_back_to_rule is False, comp2_amd.validation_errors
    assert comp2_amd.composed_fact["notice_type"] == "contract"
    assert "amendment" not in comp2_amd.composed_fact


def test_phase2_anti_truncation_slices_continuation_merge_and_schema():
    """Phase 2: 30k-char/120-row single pass, 260-row continuation slices, mock multi-slice merge, strict JSON schema."""
    from miaoqia.evidence.infrastructure.llm_proposer import resolve_strict_pydantic_model
    from openai.lib._pydantic import to_strict_json_schema
    from miaoqia_pack_procurement.extractors.llm_schemas import (
        ProcurementExtractionCandidate,
        TableContinuationCandidate,
    )
    from miaoqia_pack_procurement.extractors.micro_arbiters import (
        _build_full_notice_digest_slices,
        _is_corrupt_rule_org_name,
    )

    # 1. Strict OpenAI JSON schemas compile with additionalProperties: false
    for sc in (ProcurementExtractionCandidate, TableContinuationCandidate):
        schema = to_strict_json_schema(resolve_strict_pydantic_model(sc))
        assert schema["additionalProperties"] is False

    # 2. 120-row table (~24k chars) stays 100% untruncated in a single pass
    rows_120 = [[{"text": "包号"}, {"text": "中标单位"}, {"text": "金额"}]]
    for i in range(1, 121):
        rows_120.append([{"text": f"包{i}"}, {"text": f"公司{i}有限公司"}, {"text": f"{i * 10}万元"}])
    doc_120 = Document({
        "snapshot_ref": "snp_" + "m" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "多标段设备采购中标结果公告"},
            {"index": 1, "kind": "table", "rows": rows_120},
        ],
    })
    p120, c120 = _build_full_notice_digest_slices(doc_120)
    assert c120 == []
    assert "[row 120]" in p120

    # 3. Oversized 260-row table (>48k chars) triggers primary (0..199) + continuation slice preserving table header & [row 200..260]
    rows_260 = [[{"text": "包号"}, {"text": "中标单位"}, {"text": "金额"}, {"text": "规格参数"}]]
    spec_pad = "核心设备规格参数及三年原厂维保交付标准说明" * 7
    for i in range(1, 261):
        rows_260.append([{"text": f"包{i}"}, {"text": f"华测{i}科技有限公司"}, {"text": f"{i + 100}万元"}, {"text": spec_pad}])
    doc_260 = Document({
        "snapshot_ref": "snp_" + "n" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "大型集采260包中标结果公告"},
            {"index": 1, "kind": "table", "rows": rows_260},
        ],
    })
    p260, c260 = _build_full_notice_digest_slices(doc_260)
    assert len(c260) >= 1
    assert "[row 1]" in p260
    assert "[CONTINUATION SLICE 1]" in c260[0]
    assert "[block 1 table]" in c260[0]
    assert "[row 0] 包号 | 中标单位 | 金额 | 规格参数" in c260[0]
    assert any("[row 259]" in sl for sl in c260)

    # 4. arbitrate_micro runs continuation pass, accumulates tokens, merges late-row lots & verifies verbatim
    calls: list[str] = []

    class _MockSliceProposer:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort=None):
            calls.append(text_format.__name__)
            if text_format is ProcurementExtractionCandidate:
                return (
                    {
                        "is_procurement_notice": True,
                        "notice_type": "award",
                        "title_quote": "大型集采260包中标结果公告",
                        "lots": [{
                            "lot_key": "包1",
                            "bid_results": [{
                                "stage": "award",
                                "is_winner": True,
                                "bidder_quote": "华测1科技有限公司",
                                "price_quote": "101万元",
                            }],
                        }],
                    },
                    {"input_tokens": 1000, "output_tokens": 200, "reasoning_tokens": 50},
                    120,
                    None,
                )
            return (
                {
                    "lots": [{
                        "lot_key": "包259",
                        "bid_results": [{
                            "stage": "award",
                            "is_winner": True,
                            "bidder_quote": "华测259科技有限公司",
                            "price_quote": "359万元",
                        }],
                    }],
                    "contract_items": [],
                },
                {"input_tokens": 400, "output_tokens": 100, "reasoning_tokens": 20},
                80,
                None,
            )

    cleaner = ProcurementEnrichmentCleaner()
    from miaoqia.evidence.application.overlay_composer import _GroupMirrorProposer

    # Wrap mock proposer inside the REAL _GroupMirrorProposer to verify P0-1 cache keying + mirror replay
    group_prop = _GroupMirrorProposer(_MockSliceProposer())
    group_prop.set_current_kind("full_notice_enrichment")
    res = cleaner.arbitrate_micro(
        "full_notice_enrichment",
        doc_260,
        {"notice_type": "award"},
        group_prop,
    )
    assert res["status"] == "ok"
    assert res["prompt_ver"] == "full-notice@3.1.0"
    assert group_prop.had_live_call is True
    assert calls == ["ProcurementExtractionCandidate", "TableContinuationCandidate"]
    assert res["usage"] == {"input_tokens": 1400, "output_tokens": 300, "reasoning_tokens": 70}
    assert res["latency_ms"] == 200
    lot_keys = [lt["lot_key"] for lt in res["overlay_facts"]["full_notice_fact"]["lots"]]
    assert "包1" in lot_keys and "包259" in lot_keys

    # Mirror replay hits cache for BOTH primary & continuation slices (0 extra inner calls, had_live_call=False)
    group_prop.set_current_kind("full_notice_enrichment")
    res_mirror = cleaner.arbitrate_micro(
        "full_notice_enrichment",
        doc_260,
        {"notice_type": "award"},
        group_prop,
    )
    assert res_mirror["status"] == "ok"
    assert group_prop.had_live_call is False
    assert calls == ["ProcurementExtractionCandidate", "TableContinuationCandidate"]
    assert res_mirror["usage"] == {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}

    # P1-1: _merge_continuation_raw_candidate keeps unit-price-only distinct items and initializes missing contract
    from miaoqia_pack_procurement.extractors.micro_arbiters import _merge_continuation_raw_candidate

    merged_c = _merge_continuation_raw_candidate(
        {"notice_type": "contract", "contract": None, "lots": []},
        {
            "lots": [],
            "contract_items": [
                {"name_quote": "导管", "brand_quote": "A", "model_quote": "M1", "spec_quote": "S1", "quantity_quote": "10", "unit_price_quote": "100元", "total_price_quote": None},
                {"name_quote": "导管", "brand_quote": "A", "model_quote": "M1", "spec_quote": "S2", "quantity_quote": "10", "unit_price_quote": "120元", "total_price_quote": None},
            ],
        },
    )
    assert isinstance(merged_c["contract"], dict)
    assert len(merged_c["contract"]["items"]) == 2

    # Award notice with single winner routes continuation contract_items into awarded_items (no fake contract)
    merged_aw = _merge_continuation_raw_candidate(
        {
            "notice_type": "award",
            "contract": None,
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder_quote": "新疆星科盈风科技有限公司",
                    "price_quote": "547672.89元",
                    "awarded_items": [
                        {"name_quote": "双刹轮子", "brand_quote": "安特莱", "model_quote": None, "spec_quote": "静音", "quantity_quote": "1", "unit_price_quote": "39.6", "total_price_quote": None},
                    ],
                }],
            }],
        },
        {
            "lots": [],
            "contract_items": [
                {"name_quote": "气调压阀", "brand_quote": "啄木鸟", "model_quote": "通用", "spec_quote": None, "quantity_quote": "1", "unit_price_quote": "478.5", "total_price_quote": None},
            ],
        },
    )
    assert merged_aw.get("contract") is None
    assert len(merged_aw["lots"][0]["bid_results"][0]["awarded_items"]) == 2

    # P1-2: stop_event cancels continuation slices cleanly without dropping primary pass
    import threading

    cancel_ev = threading.Event()
    cancel_ev.set()
    cancel_calls: list[str] = []

    class _CancelCheckProposer:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort=None):
            cancel_calls.append(text_format.__name__)
            return (
                {
                    "is_procurement_notice": True,
                    "notice_type": "award",
                    "title_quote": "大型集采260包中标结果公告",
                    "lots": [],
                },
                {"input_tokens": 100, "output_tokens": 20, "reasoning_tokens": 5},
                10,
                None,
            )

    res_cancel = cleaner.arbitrate_micro(
        "full_notice_enrichment",
        doc_260,
        {"notice_type": "award"},
        _CancelCheckProposer(),
        stop_event=cancel_ev,
    )
    assert cancel_calls == ["ProcurementExtractionCandidate"]
    assert any("cancelled" in r for r in res_cancel["invariant_repairs"])

    # 5. Phase 1 carryover: ASCII-comma glued buyer is flagged corrupt
    assert _is_corrupt_rule_org_name("山东金城建设有限公司,中建八局第二建设有限公司,烟台兴路建设工程有限责任公司") is True
    assert _is_corrupt_rule_org_name("山东金城建设有限公司") is False


