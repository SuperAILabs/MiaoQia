"""采购公告 Extract-then-Verify（llm_verified）测试。"""
import copy
from functools import partial
from pathlib import Path

import pytest

from miaoqia.sdk import Document, ExtractionContext, verify_quote_span
from miaoqia.sdk.corpus import _validator
from miaoqia.sdk.validation import evidence_links, validate_extraction as validate_integrity, validate_field_quotes
from miaoqia_pack_procurement.extractors.llm_verified import (
    ModelVerifiedNoticeExtractor,
    is_complete_notice_fact,
    merge_verified_fact,
    verify_model_extraction,
)
from miaoqia_pack_procurement.validation import validate

ROOT = Path(__file__).resolve().parents[4]
validate_extraction = partial(validate_integrity, semantic_validator=validate)

AWARD_DOC = Document({
    "snapshot_ref": "snp_" + "A" * 26,
    "pipeline_version": "doc.html-dev@0.1.0",
    "media_type": "text_html",
    "blocks": [
        {"index": 0, "kind": "heading", "text": "某市智慧水务平台升级项目中标结果公告"},
        {"index": 1, "kind": "paragraph", "text": "项目编号：ZJ-2026-0881"},
        {"index": 2, "kind": "paragraph", "text": "采购人：江山市水务有限公司（统一社会信用代码：91330881MA28F1234X）"},
        {"index": 3, "kind": "paragraph", "text": "预算金额：350 万元；中标汇总金额：318.6 万元"},
        {
            "index": 4,
            "kind": "table",
            "rows": [
                [{"text": "标包"}, {"text": "中标供应商"}, {"text": "信用代码"}, {"text": "中标金额"}],
                [
                    {"text": "1"},
                    {"text": "新兴铸管股份有限公司"},
                    {"text": "91130000104365226A"},
                    {"text": "318.6 万元"},
                ],
            ],
        },
        {"index": 5, "kind": "paragraph", "text": "联合体成员单位：江苏移动信息系统集成有限公司"},
        {"index": 6, "kind": "paragraph", "text": "折扣费率报价：92.5%；无效信用代码：12345；备用明细：详见附件"},
    ],
})


def _with_public_meta(fact: dict, doc: Document) -> dict:
    return {
        "id": "ntc_" + "1" * 26,
        "schema_version": "1.2.0",
        "version": 1,
        "info_domain": "INF-PROC",
        "snapshot_ref": doc.snapshot_ref,
        "revision_ref": "exr_" + "1" * 26,
        "rights_tags": ["public-official-review"],
        "classification": "public",
        "observed_at": "2026-11-22T00:00:00Z",
        "recorded_at": "2026-11-22T00:01:00Z",
        **fact,
    }


def test_valid_model_candidate_produces_schema_and_evidence_valid_notice(monkeypatch):
    monkeypatch.chdir(ROOT)
    validator, _ = _validator("domains/procurement/notice.schema.json")

    candidate = {
        "notice_type": "award",
        "title_quote": "某市智慧水务平台升级项目中标结果公告",
        "project_code_quote": "ZJ-2026-0881",
        "buyer_quote": "江山市水务有限公司",
        "buyer_uscc_quote": "91330881MA28F1234X",
        "budget_quote": "350 万元",
        "award_amount_quote": {"quote": "318.6 万元", "hint_block": 3},
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "result_kind": "contract_award",
                        "rank": 1,
                        "bidder_quote": {"quote": "新兴铸管股份有限公司", "hint_block": 4},
                        "bidder_uscc_quote": "91130000104365226A",
                        "price_quote": {"quote": "318.6 万元", "hint_block": 4},
                        "price_kind": "total",
                        "consortium_member_quotes": ["江苏移动信息系统集成有限公司"],
                    }
                ],
            }
        ],
    }

    ex = ModelVerifiedNoticeExtractor(lambda _doc: candidate)
    assert ex.id == "proc.llm-verified"
    assert ex.version == "0.1.0"
    assert ex.fact_types == ("tendering.notice",)
    assert ex.applies(AWARD_DOC, {})

    ctx = ExtractionContext(AWARD_DOC, f"{ex.id}@{ex.version}")
    res = ex.extract(AWARD_DOC, ctx)

    assert res.warnings == []
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert not validate_extraction(AWARD_DOC, res.facts, ctx.evidence)
    assert not validate_field_quotes(
        AWARD_DOC, res.facts, ctx.evidence, {"name_raw": ("prov", None), "uscc": ("uscc_prov", None)}
    )
    schema_errors = list(validator.iter_errors(_with_public_meta(fact, AWARD_DOC)))
    assert schema_errors == []

    # Verify method="model" and sha256 quote_hash on all registered evidence.
    assert fact["title"]["prov"]["method"] == "model"
    assert fact["buyer"]["prov"]["method"] == "model"
    assert fact["buyer"]["uscc"] == "91330881MA28F1234X"
    assert fact["buyer"]["uscc_prov"]["method"] == "model"
    br = fact["lots"][0]["bid_results"][0]
    assert br["bidder"]["name_raw"] == "新兴铸管股份有限公司"
    assert br["bidder"]["uscc"] == "91130000104365226A"
    assert br["bidder"]["uscc_prov"]["method"] == "model"
    assert br["price"]["value"] == "3186000"
    assert br["price"]["prov"]["method"] == "model"
    assert br["price_kind"] == "total"
    assert br["price_kind_prov"]["method"] == "model"
    assert [m["name_raw"] for m in br["consortium_members"]] == ["江苏移动信息系统集成有限公司"]
    assert all(ref["quote_hash"].startswith("sha256:") for ref in ctx.evidence.values())
    # hint_block disambiguated table cell block 4 vs paragraph block 3
    assert ctx.evidence[fact["award_amount"]["prov"]["evidence_ref"]]["locator"]["block"] == 3
    assert ctx.evidence[br["price"]["prov"]["evidence_ref"]]["locator"]["block"] == 4


def test_hallucinated_and_tampered_quotes_are_omitted_and_never_enter_evidence():
    candidate = {
        "notice_type": "award",
        "title_quote": "某市智慧水务平台升级项目中标结果公告",
        "buyer_quote": "江山市水务集团股份有限公司",       # tampered name
        "budget_quote": "999 万元",                         # fabricated amount
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "bidder_quote": "新兴铸管有限公司",  # paraphrased / missing 股份
                        "price_quote": "318.6 万元",
                    },
                    {
                        "stage": "award",
                        "bidder_quote": "新兴铸管股份有限公司",
                        "bidder_uscc_quote": "91130000104365226B",  # tampered last char
                        "price_quote": "500 万元",                   # inflated price
                        "consortium_member_quotes": ["不存在的联合体公司"],
                    },
                ],
            }
        ],
    }

    ctx = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")
    res = verify_model_extraction(AWARD_DOC, ctx, candidate)
    fact = res.facts[0]

    assert not validate_extraction(AWARD_DOC, res.facts, ctx.evidence)
    assert "buyer" not in fact
    assert "budget" not in fact
    results = fact["lots"][0]["bid_results"]
    assert len(results) == 1
    assert results[0]["bidder"]["name_raw"] == "新兴铸管股份有限公司"
    assert "uscc" not in results[0]["bidder"]
    assert "price" not in results[0]
    assert "consortium_members" not in results[0]

    codes = [w["code"] for w in res.warnings]
    assert codes.count("UNVERIFIED_MODEL_QUOTE") == 6
    assert fact["quality"]["status"] == "warning"
    assert fact["quality"]["warnings"] == res.warnings

    # Only verified verbatim quotes (title + real bidder) entered ctx.evidence
    quoted_texts = {AWARD_DOC.quote(ref["locator"]) for ref in ctx.evidence.values()}
    assert quoted_texts == {"某市智慧水务平台升级项目中标结果公告", "新兴铸管股份有限公司"}


def test_percentage_invalid_uscc_pending_attachment_and_candidate_stage():
    candidate = {
        "notice_type": "candidate",
        "title_quote": "某市智慧水务平台升级项目中标结果公告",
        "budget_quote": "92.5%",                            # percentage must not become money
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",                   # model wrongly said award on candidate notice
                        "is_winner": True,                  # model wrongly set is_winner=True
                        "rank": 1,
                        "bidder_quote": "新兴铸管股份有限公司",
                        "bidder_uscc_quote": "12345",       # verbatim in doc but invalid 18-char USCC
                        "price_quote": "92.5%",             # percentage rate quote
                    },
                    {
                        "stage": "candidate",
                        "bidder_quote": "详见附件",          # must never become an org
                    },
                ],
            }
        ],
    }

    ctx = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")
    res = verify_model_extraction(AWARD_DOC, ctx, candidate)
    fact = res.facts[0]

    assert not validate_extraction(AWARD_DOC, res.facts, ctx.evidence)
    assert "budget" not in fact
    assert fact["result_details_pending"] is True
    results = fact["lots"][0]["bid_results"]
    assert len(results) == 1
    br = results[0]
    assert br["stage"] == "candidate"
    assert "is_winner" not in br
    assert "price" not in br
    assert "uscc" not in br["bidder"]
    assert "uscc_prov" not in br["bidder"]

    warning_codes = {w["code"] for w in res.warnings}
    assert {"UNVERIFIED_MODEL_MONEY", "UNVERIFIED_MODEL_USCC", "RESULT_DETAILS_PENDING"} <= warning_codes
    quoted_texts = {AWARD_DOC.quote(ref["locator"]) for ref in ctx.evidence.values()}
    assert "92.5%" not in quoted_texts
    assert "12345" not in quoted_texts
    assert "详见附件" not in quoted_texts


def test_missing_or_hallucinated_title_emits_zero_facts_and_zero_orphan_evidence():
    for title_quote in (None, "完全不存在的幻觉标题"):
        ctx = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")
        candidate = {
            "notice_type": "tender",
            "buyer_quote": "江山市水务有限公司",
            "budget_quote": "350 万元",
        }
        if title_quote is not None:
            candidate["title_quote"] = title_quote
        res = verify_model_extraction(AWARD_DOC, ctx, candidate)
        assert res.facts == []
        assert ctx.evidence == {}
        assert any(w["code"] == "MISSING_REQUIRED_FIELD" and w["field_path"] == "/title" for w in res.warnings)


def test_contract_success_and_partial_failure_leaves_zero_orphan_evidence(monkeypatch):
    monkeypatch.chdir(ROOT)
    validator, _ = _validator("domains/procurement/notice.schema.json")

    # Success case
    ctx_ok = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")
    res_ok = verify_model_extraction(AWARD_DOC, ctx_ok, {
        "notice_type": "contract",
        "title_quote": "某市智慧水务平台升级项目中标结果公告",
        "buyer_quote": "江山市水务有限公司",
        "contract": {
            "supplier_quote": "新兴铸管股份有限公司",
            "supplier_uscc_quote": "91130000104365226A",
            "amount_quote": "318.6 万元",
        },
    })
    assert res_ok.warnings == []
    assert len(res_ok.facts) == 1
    assert not validate_extraction(AWARD_DOC, res_ok.facts, ctx_ok.evidence)
    assert list(validator.iter_errors(_with_public_meta(res_ok.facts[0], AWARD_DOC))) == []
    assert res_ok.facts[0]["contract"]["supplier"]["name_raw"] == "新兴铸管股份有限公司"
    assert res_ok.facts[0]["contract"]["amount"]["value"] == "3186000"

    # Partial failure: supplier verified, amount hallucinated -> 0 facts, 0 orphan evidence
    ctx_bad = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")
    res_bad = verify_model_extraction(AWARD_DOC, ctx_bad, {
        "notice_type": "contract",
        "title_quote": "某市智慧水务平台升级项目中标结果公告",
        "buyer_quote": "江山市水务有限公司",
        "contract": {
            "supplier_quote": "新兴铸管股份有限公司",
            "amount_quote": "9999 万元",  # hallucinated
        },
    })
    assert res_bad.facts == []
    assert ctx_bad.evidence == {}
    codes = {w["code"] for w in res_bad.warnings}
    assert {"UNVERIFIED_MODEL_QUOTE", "MISSING_REQUIRED_FIELD"} <= codes


def test_award_and_candidate_without_verified_results_emit_zero_facts_and_zero_evidence():
    for notice_type in ("award", "candidate"):
        ctx = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")
        res = verify_model_extraction(AWARD_DOC, ctx, {
            "notice_type": notice_type,
            "title_quote": "某市智慧水务平台升级项目中标结果公告",
            "buyer_quote": "江山市水务有限公司",
            "lots": [{"lot_key": "1", "bid_results": [{"stage": notice_type, "bidder_quote": "幻觉供应商有限公司"}]}],
        })
        assert res.facts == []
        assert ctx.evidence == {}
        assert any(w["code"] == "MISSING_REQUIRED_FIELD" and w["field_path"] == "/lots" for w in res.warnings)


def test_pending_attachment_rejected_in_buyer_and_contract_supplier():
    ctx_tender = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")
    res_tender = verify_model_extraction(AWARD_DOC, ctx_tender, {
        "notice_type": "tender",
        "title_quote": "某市智慧水务平台升级项目中标结果公告",
        "buyer_quote": "详见附件",
    })
    assert len(res_tender.facts) == 1
    assert "buyer" not in res_tender.facts[0]
    assert any(w["code"] == "RESULT_DETAILS_PENDING" and w["field_path"] == "/buyer" for w in res_tender.warnings)
    assert {AWARD_DOC.quote(ref["locator"]) for ref in ctx_tender.evidence.values()} == {
        "某市智慧水务平台升级项目中标结果公告"
    }

    ctx_contract = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")
    res_contract = verify_model_extraction(AWARD_DOC, ctx_contract, {
        "notice_type": "contract",
        "title_quote": "某市智慧水务平台升级项目中标结果公告",
        "contract": {
            "supplier_quote": "详见附件",
            "amount_quote": "318.6 万元",
        },
    })
    assert res_contract.facts == []
    assert ctx_contract.evidence == {}
    assert any(w["code"] == "RESULT_DETAILS_PENDING" and w["field_path"] == "/contract/supplier" for w in res_contract.warnings)


def test_framework_shortlist_forces_is_winner_false():
    ctx = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")
    res = verify_model_extraction(AWARD_DOC, ctx, {
        "notice_type": "award",
        "title_quote": "某市智慧水务平台升级项目中标结果公告",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "result_kind": "framework_shortlist",
                "is_winner": True,  # must be coerced to False
                "rank": 1,
                "bidder_quote": "新兴铸管股份有限公司",
            }],
        }],
    })
    assert len(res.facts) == 1
    assert not validate_extraction(AWARD_DOC, res.facts, ctx.evidence)
    br = res.facts[0]["lots"][0]["bid_results"][0]
    assert br["result_kind"] == "framework_shortlist"
    assert br["is_winner"] is False


def test_malformed_candidates_and_invalid_confidence():
    ctx = ExtractionContext(AWARD_DOC, "proc.llm-verified@0.1.0")

    # Non-dict candidate
    res_non_dict = verify_model_extraction(AWARD_DOC, ctx, ["not-a-dict"])  # type: ignore[arg-type]
    assert res_non_dict.facts == [] and ctx.evidence == {}
    assert res_non_dict.warnings[0]["code"] == "INVALID_MODEL_CANDIDATE"

    # Invalid notice_type
    res_bad_type = verify_model_extraction(AWARD_DOC, ctx, {"notice_type": "unknown"})
    assert res_bad_type.facts == [] and ctx.evidence == {}
    assert res_bad_type.warnings[0]["code"] == "INVALID_MODEL_CANDIDATE"

    # Non-list lots and negative hint_block still safely fall back
    res_neg_hint = verify_model_extraction(AWARD_DOC, ctx, {
        "notice_type": "tender",
        "title_quote": {"quote": "某市智慧水务平台升级项目中标结果公告", "hint_block": -5},
        "lots": "not-a-list",
    })
    assert len(res_neg_hint.facts) == 1
    assert res_neg_hint.facts[0]["lots"] == [{"lot_key": "1"}]

    # Bool / out-of-range / NaN default_confidence rejected in both function and extractor init
    for bad_conf in (True, False, -0.1, 1.1, float("nan")):
        with pytest.raises(ValueError):
            verify_model_extraction(AWARD_DOC, ctx, {}, default_confidence=bad_conf)
        with pytest.raises(ValueError):
            ModelVerifiedNoticeExtractor(lambda _d: None, default_confidence=bad_conf)


def test_subject_categories_intent_and_taxonomy_schema_valid(monkeypatch):
    monkeypatch.chdir(ROOT)
    validator, _ = _validator("domains/procurement/notice.schema.json")

    doc = Document({
        "snapshot_ref": "snp_" + "B" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市医院智慧医疗软件及医疗设备采购意向公开"},
            {"index": 1, "kind": "paragraph", "text": "采购单位：某市人民医院"},
            {"index": 2, "kind": "paragraph", "text": "预算金额：480 万元"},
            {"index": 3, "kind": "paragraph", "text": "地点：浙江省杭州市"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.1.0")
    res = verify_model_extraction(doc, ctx, {
        "notice_type": "intent",
        "procurement_category": "goods",
        "trading_system": "government_procurement",
        "title_quote": "某市医院智慧医疗软件及医疗设备采购意向公开",
        "buyer_quote": "某市人民医院",
        "budget_quote": "480 万元",
        "location_quote": "浙江省杭州市",
        "subject_categories": [
            {"code": "it_software", "evidence_quote": "智慧医疗软件"},
            {"code": "medical_equipment", "evidence_quote": "医疗设备"},
            {"code": "it_software", "evidence_quote": "智慧医疗软件"},  # duplicate code deduplicated
            {"code": "unknown_code", "evidence_quote": "智慧医疗软件"},  # rejected
            {"code": "office_supplies", "evidence_quote": "不存在的办公用品采购"},  # ungrounded -> rejected
        ],
    })
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert fact["notice_type"] == "intent"
    assert fact["procurement_category"] == "goods"
    assert fact["trading_system"] == "government_procurement"
    codes = [item["category"]["code"] for item in fact["subject_categories"]]
    assert codes == ["it_software", "medical_equipment"]
    for item in fact["subject_categories"]:
        assert item["scope"] == "notice_subject"
        assert item["source_field"] == "/title/value"
        assert item["category"]["scheme"] == "miaoqia:procurement-subject"
        assert item["category"]["scheme_version"] == "1.0.0"
        assert "name_raw" not in item["category"]
        assert item["prov"]["method"] == "model"

    assert not validate_extraction(doc, res.facts, ctx.evidence)
    assert list(validator.iter_errors(_with_public_meta(fact, doc))) == []


def test_non_procurement_returns_empty_without_evidence():
    ctx = ExtractionContext(AWARD_DOC, "proc.llm-cleaner@0.1.0")
    res = verify_model_extraction(AWARD_DOC, ctx, {"non_procurement": True})
    assert res.facts == []
    assert ctx.evidence == {}
    assert any(w["code"] == "NON_PROCUREMENT_DOCUMENT" for w in res.warnings)


def test_merge_verified_fact_enriches_without_overwriting_rules_or_orphaning_evidence(monkeypatch):
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors.llm_verified import (
        is_complete_notice_fact,
        merge_verified_fact,
    )

    monkeypatch.chdir(ROOT)
    validator, _ = _validator("domains/procurement/notice.schema.json")

    # Rule extractor found title + buyer (no USCC) + MISSING_KEY_FIELD(/budget) + NO_RESULT on an award notice.
    rule_ctx = ExtractionContext(AWARD_DOC, "proc.result-notice@0.2.1")
    title_span = next(AWARD_DOC.units()).span(0, len("某市智慧水务平台升级项目中标结果公告"))
    buyer_unit = [u for u in AWARD_DOC.units() if u.block == 2][0]
    pos = buyer_unit.text.index("江山市水务有限公司")
    buyer_span = buyer_unit.span(pos, pos + len("江山市水务有限公司"))
    base_fact = {
        "notice_type": "award",
        "title": rule_ctx.text(title_span, confidence=0.95, method="rule"),
        "buyer": rule_ctx.org(buyer_span, confidence=0.95, method="rule"),
        "lots": [{"lot_key": "1"}],
        "quality": {
            "status": "warning",
            "warnings": [
                {"code": "NO_RESULT", "field_path": "/lots", "message": "未识别中标人"},
                {"code": "MISSING_KEY_FIELD", "field_path": "/budget", "message": "缺少预算"},
            ],
        },
    }
    assert not is_complete_notice_fact(base_fact)

    llm_ctx = ExtractionContext(AWARD_DOC, "proc.llm-cleaner@0.1.0")
    llm_res = verify_model_extraction(
        AWARD_DOC,
        llm_ctx,
        {
            "notice_type": "tender",  # enrichment mode must preserve base_fact notice_type="award"
            "title_quote": "某市智慧水务平台升级项目中标结果公告",
            "buyer_quote": "江山市水务有限公司",
            "buyer_uscc_quote": "91330881MA28F1234X",
            "budget_quote": "350 万元",
            "award_amount_quote": "318.6 万元",
            "procurement_category": "services",
            "trading_system": "government_procurement",
            "subject_categories": [{"code": "it_software", "evidence_quote": "智慧水务平台"}],
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "rank": 1,
                    "bidder_quote": "新兴铸管股份有限公司",
                    "price_quote": "318.6 万元",
                }],
            }],
        },
        base_fact=base_fact,
        base_evidence=rule_ctx.evidence,
    )
    assert len(llm_res.facts) == 1

    merged, pruned_ev, added = merge_verified_fact(
        base_fact, rule_ctx.evidence, llm_res.facts[0], llm_ctx.evidence, doc=AWARD_DOC
    )
    assert merged["notice_type"] == "award"
    assert merged["title"]["prov"]["method"] == "rule"  # deterministic rule preserved!
    assert merged["buyer"]["prov"]["method"] == "rule"  # deterministic rule preserved!
    assert merged["buyer"]["uscc"] == "91330881MA28F1234X"  # USCC enriched!
    assert merged["buyer"]["uscc_prov"]["method"] == "model"
    assert merged["budget"]["value"] == "3500000"
    assert merged["award_amount"]["value"] == "3186000"
    assert [c["category"]["code"] for c in merged["subject_categories"]] == ["it_software"]
    assert merged["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "新兴铸管股份有限公司"
    assert "quality" not in merged  # NO_RESULT & MISSING_KEY_FIELD(/budget) cleanly resolved!
    assert set(added) >= {
        "buyer.uscc", "budget", "award_amount", "procurement_category",
        "trading_system", "subject_categories", "lots.bid_results",
    }
    assert is_complete_notice_fact(merged)
    # Zero orphan evidence references!
    referenced = {ref for _, ref in evidence_links([merged])}
    assert set(pruned_ev.keys()) == referenced
    assert not validate_extraction(AWARD_DOC, [merged], pruned_ev)
    assert list(validator.iter_errors(_with_public_meta(merged, AWARD_DOC))) == []


def test_subject_categories_rejects_untrusted_hint_block_outside_title():
    doc = Document({
        "snapshot_ref": "snp_" + "C" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市智慧水务平台招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市水务局"},
            {"index": 2, "kind": "paragraph", "text": "本项目为智慧水务平台建设"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.1.0")
    res = verify_model_extraction(doc, ctx, {
        "notice_type": "tender",
        "title_quote": "某市智慧水务平台招标公告",
        "subject_categories": [
            # Untrusted hint_block=2 pointing to body block 2 MUST be ignored and anchored strictly to title block 0.
            {"code": "it_software", "evidence_quote": {"quote": "智慧水务平台", "hint_block": 2}},
        ],
    })
    assert len(res.facts) == 1
    cat_item = res.facts[0]["subject_categories"][0]
    ev_ref = cat_item["prov"]["evidence_ref"]
    loc = ctx.evidence[ev_ref]["locator"]
    assert loc["block"] == 0
    assert loc["char_start"] == 2 and loc["char_end"] == 8
    assert doc.quote(loc) == "智慧水务平台"


def test_merge_verified_fact_preserves_lot_ending_and_deterministic_lot_fields():
    from miaoqia_pack_procurement.extractors.llm_verified import merge_verified_fact

    # Case 1: base lot has deterministic ending + conditions -> LLM winner must NOT wipe ending or conditions.
    rule_ctx = ExtractionContext(AWARD_DOC, "proc.result-notice@0.2.1")
    title_span = next(AWARD_DOC.units()).span(0, len("某市智慧水务平台升级项目中标结果公告"))
    base_with_ending = {
        "notice_type": "award",
        "title": rule_ctx.text(title_span, confidence=0.95, method="rule"),
        "lots": [{
            "lot_key": "1",
            "ending": {"ending_type": "failed"},
            "conditions": {"note": "rule_condition"},
        }],
    }
    llm_ctx = ExtractionContext(AWARD_DOC, "proc.llm-cleaner@0.1.0")
    llm_res = verify_model_extraction(
        AWARD_DOC,
        llm_ctx,
        {
            "notice_type": "award",
            "title_quote": "某市智慧水务平台升级项目中标结果公告",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "rank": 1,
                    "bidder_quote": "新兴铸管股份有限公司",
                }],
            }],
        },
        base_fact=base_with_ending,
        base_evidence=rule_ctx.evidence,
    )
    merged_end, _ev_end, added_end = merge_verified_fact(
        base_with_ending, rule_ctx.evidence, llm_res.facts[0], llm_ctx.evidence, doc=AWARD_DOC
    )
    assert "lots.bid_results" not in added_end
    assert merged_end["lots"][0]["ending"] == {"ending_type": "failed"}
    assert merged_end["lots"][0]["conditions"] == {"note": "rule_condition"}
    assert "bid_results" not in merged_end["lots"][0]

    # Case 2: base lot has deterministic budget/conditions (NO ending) -> bid_results merges onto lot without losing budget/conditions.
    budget_unit = [u for u in AWARD_DOC.units() if u.block == 3][0]
    b_pos = budget_unit.text.index("350 万元")
    lot_budget = rule_ctx.money(budget_unit.span(b_pos, b_pos + len("350 万元")), method="rule")
    base_with_meta = {
        "notice_type": "award",
        "title": rule_ctx.text(title_span, confidence=0.95, method="rule"),
        "lots": [{
            "lot_key": "1",
            "budget": lot_budget,
            "conditions": {"note": "rule_condition"},
        }],
    }
    merged_meta, ev_meta, added_meta = merge_verified_fact(
        base_with_meta, rule_ctx.evidence, llm_res.facts[0], llm_ctx.evidence, doc=AWARD_DOC
    )
    assert "lots.bid_results" in added_meta
    assert merged_meta["lots"][0]["budget"]["value"] == "3500000"
    assert merged_meta["lots"][0]["conditions"] == {"note": "rule_condition"}
    assert merged_meta["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "新兴铸管股份有限公司"
    assert not validate_extraction(AWARD_DOC, [merged_meta], ev_meta)


def test_rich_fields_org_prefix_stripping_and_stage0_intent_buyer(monkeypatch):
    from miaoqia.sdk.normalize import html_to_document
    from miaoqia_pack_procurement.extractors.intent_notice import IntentNoticeExtractor

    monkeypatch.chdir(ROOT)
    validator, _ = _validator("domains/procurement/notice.schema.json")

    doc = Document({
        "snapshot_ref": "snp_" + "D" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "九江市湖口县安防监控及弱电智能化建设公开招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：湖口县城市建设投资有限公司；资金来源：财政资金"},
            {"index": 2, "kind": "paragraph", "text": "预算金额：300万元；投标保证金：3万元；投标截止时间：2026年12月20日09:30"},
            {"index": 3, "kind": "paragraph", "text": "采购标的：高清红外监控摄像头，数量50台，工期：90日历天"},
            {"index": 4, "kind": "paragraph", "text": "联系人：李工，电话：0792-6331234，邮箱：li@example.gov.cn"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.2.0")
    res = verify_model_extraction(doc, ctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "procurement_category": "works",
        "trading_system": "government_procurement",
        "method": "open_tender",
        "title_quote": "九江市湖口县安防监控及弱电智能化建设公开招标公告",
        "funding_source_quote": "财政资金",
        # Accidental label prefix "采购人：" must be cleanly stripped to pure org name!
        "buyer_quote": "采购人：湖口县城市建设投资有限公司",
        "budget_quote": "300万元",
        "location_quote": "湖口县",
        "contacts": [{"role": "buyer", "name_quote": "李工", "phone_quote": "0792-6331234", "email_quote": "li@example.gov.cn"}],
        "subject_categories": [{"code": "security_weak_current", "evidence_quote": "安防监控及弱电智能化"}],
        "lots": [{
            "lot_key": "1",
            "bid_bond_quote": "3万元",
            "evaluation_method": "comprehensive_scoring",
            "deadlines": [{"type": "bid_submission", "at_quote": "2026年12月20日09:30"}],
            "items": [{"name_quote": "高清红外监控摄像头", "quantity_quote": "50", "unit_quote": "台"}],
            "conditions": {"delivery_period_quote": "90日历天"},
            "bid_results": [],
        }],
    })
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert fact["buyer"]["name_raw"] == "湖口县城市建设投资有限公司"
    assert fact["method"] == "open_tender"
    assert fact["funding_source"]["value"] == "财政资金"
    assert fact["location"]["code"] == "360429"
    assert fact["contacts"][0]["name"] == "李工" and fact["contacts"][0]["phone"] == "0792-6331234"
    assert [c["category"]["code"] for c in fact["subject_categories"]] == ["security_weak_current"]
    lot0 = fact["lots"][0]
    assert lot0["bid_bond"]["value"] == "30000"
    assert lot0["deadlines"][0]["type"] == "bid_submission"
    assert lot0["items"][0]["name"]["value"] == "高清红外监控摄像头"
    assert lot0["conditions"]["delivery_period"]["value"] == "90日历天"
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    assert list(validator.iter_errors(_with_public_meta(fact, doc))) == []

    # Stage 0 intent buyer extraction (MOF 财库〔2020〕10号 standard template) + title region.
    intent_html = """<html><body>
      <h1>蚌埠市发展和改革委员会2026年12月政府采购意向</h1>
      <p>为便于供应商及时了解政府采购信息，现将蚌埠市发展和改革委员会2026年12月采购意向公开如下：</p>
      <table>
        <tr><th>序号</th><th>采购项目名称</th><th>预算金额（万元）</th></tr>
        <tr><td>1</td><td>运维平台开发项目</td><td>65</td></tr>
      </table>
      <p>本次公开的采购意向是本单位政府采购工作的初步安排。</p>
      <p>蚌埠市发展和改革委员会</p>
      <p>2026年11月24日</p>
    </body></html>"""
    intent_doc = Document(html_to_document(intent_html, "snp_" + "E" * 26))
    i_ex = IntentNoticeExtractor()
    i_ctx = ExtractionContext(intent_doc, f"{i_ex.id}@{i_ex.version}")
    i_res = i_ex.extract(intent_doc, i_ctx)
    assert len(i_res.facts) == 1
    assert i_res.facts[0]["buyer"]["name_raw"] == "蚌埠市发展和改革委员会"
    assert i_res.facts[0]["location"]["code"] == "340300"
    assert not validate_extraction(intent_doc, i_res.facts, i_ctx.evidence)


def test_non_decimal_quantity_rejected_and_intent_disclaimer_not_buyer(monkeypatch):
    from miaoqia.sdk.normalize import html_to_document
    from miaoqia_pack_procurement.extractors.intent_notice import IntentNoticeExtractor
    from miaoqia_pack_procurement.extractors.llm_verified import merge_verified_fact

    monkeypatch.chdir(ROOT)
    validator, _ = _validator("domains/procurement/notice.schema.json")

    # 1. Non-decimal quantities ("nan", "inf", "1e3", "+50", ".5", "50.", "-5") must be omitted, never breaking decimal schema.
    q_doc = Document({
        "snapshot_ref": "snp_" + "F" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某单位办公设备采购公开招标公告"},
            {"index": 1, "kind": "paragraph", "text": "清单：电脑 nan 台，打印机 inf 台，耗材 1e3 盒，投影仪 +50 台，扫描仪 .5 台，纸张 50. 箱，线缆 -5 根，显示器 12.5 台"},
        ],
    })
    ctx = ExtractionContext(q_doc, "proc.llm-cleaner@0.2.0")
    res = verify_model_extraction(q_doc, ctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某单位办公设备采购公开招标公告",
        "lots": [{
            "lot_key": "1",
            "items": [
                {"name_quote": "电脑", "quantity_quote": "nan"},
                {"name_quote": "打印机", "quantity_quote": "inf"},
                {"name_quote": "耗材", "quantity_quote": "1e3"},
                {"name_quote": "投影仪", "quantity_quote": "+50"},
                {"name_quote": "扫描仪", "quantity_quote": ".5"},
                {"name_quote": "纸张", "quantity_quote": "50."},
                {"name_quote": "线缆", "quantity_quote": "-5"},
                {"name_quote": "显示器", "quantity_quote": "12.5", "unit_quote": "台"},
            ],
            "bid_results": [],
        }],
    })
    assert len(res.facts) == 1
    items = {it["name"]["value"]: it for it in res.facts[0]["lots"][0]["items"]}
    for bad_name in ("电脑", "打印机", "耗材", "投影仪", "扫描仪", "纸张", "线缆"):
        assert "quantity" not in items[bad_name]
    assert items["显示器"]["quantity"]["value"] == "12.5"
    assert items["显示器"]["quantity"]["unit_raw"] == "台"
    assert not validate_extraction(q_doc, res.facts, ctx.evidence)
    assert list(validator.iter_errors(_with_public_meta(res.facts[0], q_doc))) == []

    # 2. IntentNoticeExtractor sign-off heuristic must NOT treat disclaimers above the date as buyer.
    disclaimer_html = """<html><body>
      <h1>2026年12月政府采购意向公开</h1>
      <table>
        <tr><th>序号</th><th>采购项目名称</th><th>预算金额（万元）</th></tr>
        <tr><td>1</td><td>办公家具采购</td><td>20</td></tr>
      </table>
      <p>具体以实际采购文件为准</p>
      <p>2026年11月24日</p>
    </body></html>"""
    d_doc = Document(html_to_document(disclaimer_html, "snp_" + "G" * 26))
    i_ex = IntentNoticeExtractor()
    i_ctx = ExtractionContext(d_doc, f"{i_ex.id}@{i_ex.version}")
    i_res = i_ex.extract(d_doc, i_ctx)
    assert len(i_res.facts) == 1
    assert "buyer" not in i_res.facts[0]

    # 3. merge_verified_fact enriches missing contract sub-fields without overwriting deterministic supplier/amount.
    ctr_doc = Document({
        "snapshot_ref": "snp_" + "H" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市智慧水务项目合同公告"},
            {"index": 1, "kind": "paragraph", "text": "合同编号：HT-2026-01；供应商：新兴铸管股份有限公司；合同金额：318万元"},
            {"index": 2, "kind": "paragraph", "text": "签订日期：2026-11-20；履约期限：2026-11-21至2027-11-20"},
        ],
    })
    r_ctx = ExtractionContext(ctr_doc, "proc.contract-notice@0.1.0")
    t_span = next(ctr_doc.units()).span(0, len("某市智慧水务项目合同公告"))
    u1 = [u for u in ctr_doc.units() if u.block == 1][0]
    s_pos = u1.text.index("新兴铸管股份有限公司")
    a_pos = u1.text.index("318万元")
    base_ctr = {
        "notice_type": "contract",
        "title": r_ctx.text(t_span, method="rule"),
        "lots": [{"lot_key": "1"}],
        "contract": {
            "id": r_ctx.new_id("ctr", "新兴铸管股份有限公司", "3180000"),
            "supplier": r_ctx.org(u1.span(s_pos, s_pos + len("新兴铸管股份有限公司")), method="rule"),
            "amount": r_ctx.money(u1.span(a_pos, a_pos + len("318万元")), method="rule"),
        },
    }
    l_ctx = ExtractionContext(ctr_doc, "proc.llm-cleaner@0.2.0")
    l_res = verify_model_extraction(
        ctr_doc,
        l_ctx,
        {
            "is_procurement_notice": True,
            "notice_type": "contract",
            "contract": {
                "code_quote": "HT-2026-01",
                "signed_at_quote": "2026-11-20",
                "term_start_quote": "2026-11-21",
                "term_end_quote": "2027-11-20",
            },
        },
        base_fact=base_ctr,
        base_evidence=r_ctx.evidence,
    )
    merged_ctr, merged_ev, added = merge_verified_fact(
        base_ctr, r_ctx.evidence, l_res.facts[0], l_ctx.evidence, doc=ctr_doc
    )
    assert set(added) >= {"contract.code", "contract.signed_at", "contract.term_start", "contract.term_end"}
    assert merged_ctr["contract"]["supplier"]["prov"]["method"] == "rule"
    assert merged_ctr["contract"]["code"]["value"] == "HT-2026-01"
    assert not validate_extraction(ctr_doc, [merged_ctr], merged_ev)
    assert list(validator.iter_errors(_with_public_meta(merged_ctr, ctr_doc))) == []


def test_verify_model_extraction_omits_oversized_org_names():
    from miaoqia.sdk.validation import evidence_links

    blob = "超长模型提取组织段落" * 120  # >3600 UTF-8 bytes
    assert len(blob.encode("utf-8")) > 3400
    doc = Document({
        "snapshot_ref": "snp_" + "0" * 26,
        "pipeline_version": "doc.html-dev@0.1.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "level": 1, "text": "某项目招标公告"},
            {"index": 1, "kind": "paragraph", "text": f"采购人：{blob}"},
            {"index": 2, "kind": "paragraph", "text": "代理机构：正常代理有限公司"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.2.0")
    res = verify_model_extraction(
        doc,
        ctx,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": "某项目招标公告",
            "buyer_quote": blob,
            "agency_quote": "正常代理有限公司",
        },
    )
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert "buyer" not in fact
    assert fact["agency"]["name_raw"] == "正常代理有限公司"
    assert any(w["code"] == "UNVERIFIED_MODEL_QUOTE" and "1024B" in w.get("message", "") for w in res.warnings)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}


def test_requirements_awarded_items_authorization_and_deep_lot_merge(monkeypatch):
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors.llm_verified import (
        is_complete_notice_fact,
        merge_verified_fact,
    )

    monkeypatch.chdir(ROOT)
    validator, _ = _validator("domains/procurement/notice.schema.json")

    doc = Document({
        "snapshot_ref": "snp_" + "R" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市三甲医院高端超声医疗设备采购中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市第一人民医院；预算金额：520万元；最高限价：500万元"},
            {"index": 2, "kind": "paragraph", "text": "获取招标文件截止时间：2026年12月05日17:00；投标截止时间：2026年12月15日09:30"},
            {"index": 3, "kind": "paragraph", "text": "采购范围：全院彩超主机及配套探头供货安装调试；交货期：30日历天；专门面向中小企业采购；允许进口产品；允许代理商参与投标，需提供原厂授权书"},
            {"index": 4, "kind": "paragraph", "text": "资格要求：具备医疗器械经营许可证（二级及以上）；近三年类似三甲医院业绩不少于3项"},
            {"index": 5, "kind": "paragraph", "text": "中标供应商：迈瑞医疗国际有限公司；中标标的：彩色多普勒超声诊断仪，品牌：迈瑞，型号：Resona R9，规格：全身应用型，数量：2台，单价：240万元/台；另含备用耗材报价10万元"},
        ],
    })

    # Base deterministic rule fact has title, buyer, bid_submission deadline, delivery_period condition, and winner bidder.
    r_ctx = ExtractionContext(doc, "proc.result-notice@0.3.0")
    u0 = [u for u in doc.units() if u.block == 0][0]
    u1 = [u for u in doc.units() if u.block == 1][0]
    u2 = [u for u in doc.units() if u.block == 2][0]
    u3 = [u for u in doc.units() if u.block == 3][0]
    u5 = [u for u in doc.units() if u.block == 5][0]
    bid_sub_pos = u2.text.index("2026年12月15日09:30")
    deliv_pos = u3.text.index("30日历天")
    buyer_pos = u1.text.index("某市第一人民医院")
    winner_pos = u5.text.index("迈瑞医疗国际有限公司")
    base_fact = {
        "notice_type": "award",
        "title": r_ctx.text(u0.span(0, len(u0.text)), method="rule"),
        "buyer": r_ctx.org(u1.span(buyer_pos, buyer_pos + len("某市第一人民医院")), method="rule"),
        "lots": [{
            "lot_key": "1",
            "deadlines": [{
                "id": r_ctx.new_id("ddl", "1", "bid_submission", "2026-12-15T01:30:00Z"),
                "type": "bid_submission",
                "at": r_ctx.instant(u2.span(bid_sub_pos, bid_sub_pos + len("2026年12月15日09:30")), method="rule"),
            }],
            "conditions": {
                "delivery_period": r_ctx.text(u3.span(deliv_pos, deliv_pos + len("30日历天")), method="rule"),
            },
            "bid_results": [{
                "id": r_ctx.new_id("bdr", "1", "0", "迈瑞医疗国际有限公司"),
                "stage": "award",
                "is_winner": True,
                "bidder": r_ctx.org(u5.span(winner_pos, winner_pos + len("迈瑞医疗国际有限公司")), method="rule"),
            }],
        }],
    }

    l_ctx = ExtractionContext(doc, "proc.llm-cleaner@0.3.0")
    l_res = verify_model_extraction(
        doc,
        l_ctx,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "procurement_category": "goods",
            "trading_system": "government_procurement",
            "title_quote": u0.text,
            "max_price_quote": "500万元",
            "subject_categories": [{"code": "medical_equipment", "evidence_quote": "医疗设备"}],
            "lots": [{
                "lot_key": "1",
                "procurement_category": "goods",
                "authorization_required": True,
                "consortium_allowed": False,
                "deadlines": [
                    {"type": "bid_submission", "at_quote": "2026年12月15日09:30"},  # must NOT overwrite rule deadline
                    {"type": "doc_obtain_end", "at_quote": "2026年12月05日17:00"},  # must be appended!
                ],
                "requirements": [
                    {"kind": "qualification", "text_quote": "具备医疗器械经营许可证（二级及以上）", "grade_required_quote": "二级及以上"},
                    {"kind": "performance", "text_quote": "近三年类似三甲医院业绩不少于3项"},
                    {"kind": "invalid_kind", "text_quote": "具备医疗器械经营许可证（二级及以上）"},
                    {"kind": "technical", "text_quote": "不存在的幻觉技术条款"},
                ],
                "conditions": {
                    "delivery_period_quote": "30日历天",  # must NOT overwrite rule delivery_period
                    "scope_quote": "全院彩超主机及配套探头供货安装调试",
                    "sme_policy_quote": "专门面向中小企业采购",
                    "imported_products_quote": "允许进口产品",
                    "agent_participation_quote": "允许代理商参与投标",
                },
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder_quote": "迈瑞医疗国际有限公司",
                    "awarded_items": [
                        {
                            "name_quote": "彩色多普勒超声诊断仪",
                            "brand_quote": "迈瑞",
                            "model_quote": "Resona R9",
                            "spec_quote": "全身应用型",
                            "quantity_quote": "2",
                            "unit_quote": "台",
                            "unit_price_quote": "240万元",
                            "unit_price_unit_quote": "台",
                        },
                        {
                            # unit_price without unit_price_unit must omit unit_price (schema dependentRequired)
                            "name_quote": "备用耗材",
                            "unit_price_quote": "10万元",
                            "unit_price_unit_quote": None,
                        },
                    ],
                }],
            }],
        },
        base_fact=base_fact,
        base_evidence=r_ctx.evidence,
    )
    assert len(l_res.facts) == 1
    merged, pruned_ev, added = merge_verified_fact(
        base_fact, r_ctx.evidence, l_res.facts[0], l_ctx.evidence, doc=doc
    )

    lot0 = merged["lots"][0]
    assert lot0["procurement_category"] == "goods"
    assert lot0["authorization_required"] is True
    assert lot0["consortium_allowed"] is False
    # Deadlines: rule bid_submission preserved, LLM doc_obtain_end appended!
    ddls = {d["type"]: d for d in lot0["deadlines"]}
    assert set(ddls) == {"bid_submission", "doc_obtain_end"}
    assert ddls["bid_submission"]["at"]["prov"]["method"] == "rule"
    assert ddls["doc_obtain_end"]["at"]["prov"]["method"] == "model"
    # Conditions: rule delivery_period preserved, LLM sub-fields merged in!
    assert lot0["conditions"]["delivery_period"]["prov"]["method"] == "rule"
    assert lot0["conditions"]["scope"]["value"] == "全院彩超主机及配套探头供货安装调试"
    assert lot0["conditions"]["sme_policy"]["value"] == "专门面向中小企业采购"
    assert lot0["conditions"]["imported_products"]["value"] == "允许进口产品"
    assert lot0["conditions"]["agent_participation"]["value"] == "允许代理商参与投标"
    # Requirements verified & hallucinated/invalid filtered out!
    assert [(r["kind"], r["text"]["value"]) for r in lot0["requirements"]] == [
        ("qualification", "具备医疗器械经营许可证（二级及以上）"),
        ("performance", "近三年类似三甲医院业绩不少于3项"),
    ]
    assert lot0["requirements"][0]["grade_required"]["value"] == "二级及以上"
    assert lot0["requirements"][0]["id"].startswith("req_")
    # Awarded items enriched onto existing rule winner without overwriting rule bidder!
    br0 = lot0["bid_results"][0]
    assert br0["bidder"]["prov"]["method"] == "rule"
    assert len(br0["awarded_items"]) == 2
    assert br0["awarded_items"][0]["brand"]["value"] == "迈瑞"
    assert br0["awarded_items"][0]["model"]["value"] == "Resona R9"
    assert br0["awarded_items"][0]["unit_price"]["value"] == "2400000"
    assert br0["awarded_items"][0]["unit_price_unit"]["value"] == "台"
    assert "unit_price" not in br0["awarded_items"][1]

    assert set(added) >= {
        "max_price", "procurement_category", "trading_system", "subject_categories",
        "lots.procurement_category", "lots.authorization_required", "lots.consortium_allowed",
        "lots.deadlines", "lots.conditions", "lots.requirements", "lots.bid_results.awarded_items",
    }
    assert is_complete_notice_fact(merged)
    assert set(pruned_ev) == {ref for _, ref in evidence_links([merged])}
    assert not validate_extraction(doc, [merged], pruned_ev)
    assert list(validator.iter_errors(_with_public_meta(merged, doc))) == []


def test_tiered_verification_lenient_grounding_and_rule_llm_diff():
    from miaoqia_pack_procurement.extractors.llm_verified import (
        compute_rule_llm_diff,
        summarize_verification_tiers,
    )

    doc = Document({
        "snapshot_ref": "snp_" + "K" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "安徽省某三甲医院（东区）超高端CT采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：安徽省立医院；预算金额：480万元"},
            {"index": 2, "kind": "paragraph", "text": "质保要求：原厂整机全保 3 年；不接受进口产品；合同签订后30日内交货。"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.4.0")
    res = verify_model_extraction(
        doc,
        ctx,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": "安徽省某三甲医院（东区）超高端CT采购招标公告",
            "buyer_quote": "安徽省立医院",
            "budget_quote": "480万元",
            "flexible_attributes": [
                # Uses half-width parens/stripped spaces vs doc -> passes Level 2 lenient grounding!
                {"key": "质保期", "value": "原厂整机全保3年", "evidence_quote": "原厂整机全保3年"},
                {"key": "是否允许进口", "value": "否", "evidence_quote": "不接受进口产品"},
                {"key": "交付周期", "value": "合同签订后30日内", "evidence_quote": "完全编造的原文依据"},  # rejected
            ],
            "semantic_tags": [
                {"tag": "三甲医院", "evidence_quote": "安徽省某三甲医院(东区)"},  # half-width -> lenient match!
                {"tag": "国产优先", "evidence_quote": "不接受进口产品"},
                {"tag": "虚假标签", "evidence_quote": "原文不存在的话"},  # rejected
            ],
            "decision_brief": {
                # Valid brief citing 480万元 matching doc & budget
                "summary": "安徽省立医院拟采购超高端CT，预算480万元，不接受进口且要求3年全保。",
                "evidence_quote": "质保要求：原厂整机全保3年",
            },
            "lots": [],
        },
    )
    assert len(res.facts) == 1
    f = res.facts[0]
    assert [(a["key"], a["value"]) for a in f["flexible_attributes"]] == [
        ("质保期", "原厂整机全保3年"),
        ("是否允许进口", "否"),
    ]
    assert [t["tag"] for t in f["semantic_tags"]] == ["三甲医院", "国产优先"]
    assert "480万元" in f["decision_brief"]["summary"]
    assert not validate_extraction(doc, [f], ctx.evidence)
    validator, _ = _validator("domains/procurement/notice.schema.json")
    assert list(validator.iter_errors(_with_public_meta(f, doc))) == []

    tiers = summarize_verification_tiers(f, res.warnings)
    assert tiers["l2"] == {"accepted": 2, "rejected": 1}
    assert tiers["l3"] == {"accepted": 3, "rejected": 1}

    # Hallucinated money figure (both "999万元" and shorthand "500万") must be blocked cleanly with zero orphan ev_!
    for bad_summary in (
        "安徽省立医院拟采购超高端CT，预算999万元，工期极短。",
        "安徽省立医院拟采购超高端CT，预算500万，质保3年。",
        "超出字节限制" * 90,
    ):
        bad_ctx = ExtractionContext(doc, "proc.llm-cleaner@0.4.0")
        bad_res = verify_model_extraction(
            doc,
            bad_ctx,
            {
                "is_procurement_notice": True,
                "notice_type": "tender",
                "title_quote": "安徽省某三甲医院（东区）超高端CT采购招标公告",
                "decision_brief": {
                    "summary": bad_summary,
                    "evidence_quote": "安徽省立医院",
                },
                "lots": [],
            },
        )
        assert "decision_brief" not in bad_res.facts[0]
        assert any(w["code"] == "UNVERIFIED_MODEL_DECISION_BRIEF" for w in bad_res.warnings)
        used = {ref for _, ref in evidence_links(bad_res.facts)}
        assert set(bad_ctx.evidence) == used

    # Base contract.amount & lot.bid_results[].price CNY values allow valid decision_brief summaries.
    b_doc = Document({
        "snapshot_ref": "snp_" + "L" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [{"index": 0, "kind": "heading", "text": "某医疗设备采购合同公告"}],
    })
    b_ctx = ExtractionContext(b_doc, "proc.contract-notice@0.1.0")
    bt = verify_quote_span(b_doc, "某医疗设备采购合同公告")
    base_contract_fact = {
        "notice_type": "contract",
        "title": b_ctx.text(bt, method="rule"),
        "lots": [{"lot_key": "1", "bid_results": [{"id": "br_1", "stage": "award", "price": {"value": "2150000", "currency": "CNY"}}]}],
        "contract": {"amount": {"value": "2150000", "currency": "CNY"}},
    }
    b_res = verify_model_extraction(
        b_doc,
        ExtractionContext(b_doc, "proc.llm-cleaner@0.4.0"),
        {
            "is_procurement_notice": True,
            "notice_type": "contract",
            "decision_brief": {"summary": "本项目签约合同金额215万元。", "evidence_quote": "某医疗设备采购合同公告"},
        },
        base_fact=base_contract_fact,
        base_evidence=b_ctx.evidence,
    )
    assert b_res.facts[0]["decision_brief"]["summary"] == "本项目签约合同金额215万元。"

    # Dual rule vs LLM audit diff captures agree, conflict, and llm_fill accurately.
    r_ctx = ExtractionContext(doc, "proc.tender-notice@0.1.0")
    t_span = verify_quote_span(doc, "安徽省某三甲医院（东区）超高端CT采购招标公告")
    wrong_buyer_span = verify_quote_span(doc, "3 年")
    base_fact = {
        "notice_type": "tender",
        "title": r_ctx.text(t_span, method="rule"),
        "buyer": r_ctx.org(wrong_buyer_span, method="rule"),
        "lots": [{"lot_key": "1"}],
    }
    diff = compute_rule_llm_diff(base_fact, f, raw_candidate={"notice_type": "tender"})
    assert diff["fields"]["notice_type"]["status"] == "agree"
    assert diff["fields"]["buyer"]["status"] == "conflict"
    assert diff["fields"]["budget"]["status"] == "llm_fill"
    assert diff["fields"]["location"]["status"] == "llm_fill"
    assert diff["summary"] == {"agree": 1, "conflict": 1, "llm_fill": 2, "rule_only": 0}


def test_slice2c_precision_guardrails_amendment_auth_medical_and_soe():
    def _doc(snp: str, title: str, body: list[str]) -> Document:
        blocks = [{"index": 0, "kind": "heading", "text": title}]
        for idx, line in enumerate(body, start=1):
            blocks.append({"index": idx, "kind": "paragraph", "text": line})
        return Document({
            "snapshot_ref": snp,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": blocks,
        })

    # 1. Amendment title coerced from tender -> amendment with valid amendment section;
    #    false authorization_required on commuter shuttle reset to False; SOE trading_system fixed.
    amend_doc = _doc(
        "snp_" + "B" * 26,
        "中国邮政丹东职工通勤服务采购更正公告3",
        [
            "采购人：中国邮政集团有限公司丹东市分公司",
            "更正内容：调整通勤班车线路并须提交法定代表人授权委托书及道路运输经营许可证。",
        ],
    )
    ctx1 = ExtractionContext(amend_doc, "proc.llm-verified@0.1.0")
    res1 = verify_model_extraction(
        amend_doc,
        ctx1,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "trading_system": "government_procurement",
            "title_quote": "中国邮政丹东职工通勤服务采购更正公告3",
            "amendment_summary_quote": "调整通勤班车线路并须提交法定代表人授权委托书及道路运输经营许可证。",
            "buyer_quote": "中国邮政集团有限公司丹东市分公司",
            "lots": [{"lot_key": "1", "authorization_required": True}],
        },
    )
    assert res1.facts
    f1 = res1.facts[0]
    assert f1["notice_type"] == "amendment"
    assert f1["trading_system"] == "soe_procurement"
    assert f1["amendment"]["summary"]["value"].startswith("调整通勤班车线路")
    assert f1["lots"][0]["authorization_required"] is False
    assert is_complete_notice_fact(f1)
    assert not validate_extraction(amend_doc, res1.facts, ctx1.evidence)

    # 2. Employee physical exam decouples medical_equipment; genuine manufacturer warranty keeps authorization_required=True.
    exam_doc = _doc(
        "snp_" + "C" * 26,
        "中国铁塔江西分公司2026年员工体检服务采购项目招标公告",
        [
            "采购人：中国铁塔股份有限公司江西省分公司",
            "投标人须提供法定代表人授权书。",
        ],
    )
    ctx2 = ExtractionContext(exam_doc, "proc.llm-verified@0.1.0")
    res2 = verify_model_extraction(
        exam_doc,
        ctx2,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "trading_system": "government_procurement",
            "title_quote": "中国铁塔江西分公司2026年员工体检服务采购项目招标公告",
            "buyer_quote": "中国铁塔股份有限公司江西省分公司",
            "subject_categories": [{"code": "medical_equipment", "evidence_quote": "员工体检"}],
            "lots": [{"lot_key": "1", "authorization_required": True}],
        },
    )
    assert res2.facts
    f2 = res2.facts[0]
    assert f2["trading_system"] == "soe_procurement"
    assert not f2.get("subject_categories")
    assert f2["lots"][0]["authorization_required"] is False

    mri_doc = _doc(
        "snp_" + "D" * 26,
        "阜阳市第二人民医院3.0T磁共振设备采购公告",
        ["须提供制造商5年质保承诺。"],
    )
    ctx3 = ExtractionContext(mri_doc, "proc.llm-verified@0.1.0")
    res3 = verify_model_extraction(
        mri_doc,
        ctx3,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": "阜阳市第二人民医院3.0T磁共振设备采购公告",
            "lots": [{"lot_key": "1", "authorization_required": True}],
        },
    )
    assert res3.facts[0]["lots"][0]["authorization_required"] is True


def test_slice2d_brand_tag_sme_and_buyer_location_fallback():
    doc = Document({
        "snapshot_ref": "snp_" + "E" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "医用超声设备采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：内江市第一人民医院"},
            {"index": 2, "kind": "paragraph", "text": "彩超设备清单品牌：详见清单、迈瑞、国产品牌"},
            {"index": 3, "kind": "paragraph", "text": "中小企业政策：￡ 专门面向中小企业采购；联合体要求：允许联合体；进口：禁止进口产品"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-verified@0.1.0")
    res = verify_model_extraction(
        doc,
        ctx,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": "医用超声设备采购招标公告",
            "buyer_quote": "内江市第一人民医院",
            "location_quote": None,
            "semantic_tags": [
                {"tag": "允许联合体", "evidence_quote": "允许联合体"},
                {"tag": "禁止进口产品", "evidence_quote": "禁止进口产品"},
            ],
            "lots": [
                {
                    "lot_key": "1",
                    "items": [
                        {"name_quote": "医用超声设备", "brand_required_quote": "详见清单"},
                        {"name_quote": "彩超设备", "brand_required_quote": "迈瑞"},
                    ],
                    "conditions": {"sme_policy_quote": "￡ 专门面向中小企业采购"},
                }
            ],
        },
    )
    assert res.facts
    fact = res.facts[0]
    assert fact["location"]["code"] == "511000"
    assert fact["location"]["name_raw"] == "内江市"
    assert [t["tag"] for t in fact["semantic_tags"]] == ["接受联合体", "不接受进口产品"]
    assert "brand_required" not in fact["lots"][0]["items"][0]
    assert fact["lots"][0]["items"][1]["brand_required"]["value"] == "迈瑞"
    assert fact["lots"][0]["conditions"]["sme_policy"]["value"] == "专门面向中小企业采购"
    assert not evidence_links(fact) or all(ref in ctx.evidence for _, ref in evidence_links(fact))

    # Explicit invalid location_quote (e.g., "火星" / "中山路") fails closed instead of falling back to buyer city;
    # awarded_items junk brand placeholder is rejected with zero orphan ev_ refs.
    doc_award = Document({
        "snapshot_ref": "snp_" + "F" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "内江市超声设备采购中标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：内江市第一人民医院"},
            {"index": 2, "kind": "paragraph", "text": "地点：火星路1号；中标人：某某医疗有限公司；品牌：国产品牌、迈瑞"},
        ],
    })
    ctx_award = ExtractionContext(doc_award, "proc.llm-verified@0.1.0")
    res_award = verify_model_extraction(
        doc_award,
        ctx_award,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "title_quote": "内江市超声设备采购中标公告",
            "buyer_quote": "内江市第一人民医院",
            "location_quote": "火星",
            "lots": [
                {
                    "lot_key": "1",
                    "bid_results": [
                        {
                            "stage": "award",
                            "bidder_quote": "某某医疗有限公司",
                            "awarded_items": [
                                {"name_quote": "内江市超声设备", "brand_quote": "国产品牌"},
                                {"name_quote": "超声设备", "brand_quote": "迈瑞"},
                            ],
                        }
                    ],
                }
            ],
        },
    )
    assert res_award.facts
    f_aw = res_award.facts[0]
    assert "location" not in f_aw
    aitems = f_aw["lots"][0]["bid_results"][0]["awarded_items"]
    assert "brand" not in aitems[0] and aitems[1]["brand"]["value"] == "迈瑞"
    assert set(ctx_award.evidence) == {ref for _, ref in evidence_links(f_aw)}

    # Slice 2E: unit-price max_price (trailing /台 or <5% of budget), instructional brand, and title-leak sme_policy rejected cleanly.
    doc_2e = Document({
        "snapshot_ref": "snp_" + "E" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某单位2026年度中小企业数字化转型项目询比公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：太仓市第一人民医院 预算金额：1119800元 最高限价：6193.8元/台"},
            {"index": 2, "kind": "paragraph", "text": "台式电脑 品牌要求：按附件要求，监护仪 推荐品牌：迈瑞；标段最高限价：5000元。"},
        ],
    })
    ctx_2e = ExtractionContext(doc_2e, "proc.llm-verified@0.1.0")
    res_2e = verify_model_extraction(
        doc_2e,
        ctx_2e,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": "某单位2026年度中小企业数字化转型项目询比公告",
            "buyer_quote": "太仓市第一人民医院",
            "budget_quote": "1119800元",
            "max_price_quote": "6193.8元",
            "lots": [
                {
                    "lot_key": "1",
                    "max_price_quote": "5000元",
                    "items": [
                        {"name_quote": "台式电脑", "brand_required_quote": "按附件要求"},
                        {"name_quote": "监护仪", "brand_required_quote": "迈瑞"},
                    ],
                    "conditions": {
                        "sme_policy_quote": "某单位2026年度中小企业数字化转型项目询比公告",
                    },
                }
            ],
        },
    )
    assert res_2e.facts
    f_2e = res_2e.facts[0]
    assert f_2e["location"]["code"] == "320585"
    assert "max_price" not in f_2e
    assert "max_price" not in f_2e["lots"][0]
    assert "brand_required" not in f_2e["lots"][0]["items"][0]
    assert f_2e["lots"][0]["items"][1]["brand_required"]["value"] == "迈瑞"
    assert "sme_policy" not in f_2e["lots"][0].get("conditions", {})
    assert set(ctx_2e.evidence) == {ref for _, ref in evidence_links(f_2e)}


def test_slice3b_table_money_junk_org_replace_body_category_deadline_and_search_keywords(monkeypatch):
    import copy
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors.llm_verified import (
        merge_verified_fact,
        summarize_verification_tiers,
    )

    monkeypatch.chdir(ROOT)
    validator, _ = _validator("domains/procurement/notice.schema.json")

    # 1. Table bare decimal money under header unit, body-grounded subject_categories, inverted deadline rejection,
    #    pure guard/escort anti-pollution, search_keywords stopword/dedup/grounding, expanded >512B decision_brief.
    doc = Document({
        "snapshot_ref": "snp_" + "3" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市2026年度重大专项医疗设备采购公开招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：郴州市第一人民医院；发布日期：2026年12月01日；投标截止时间：2026年1月4日09:00"},
            {
                "index": 2,
                "kind": "table",
                "rows": [
                    [{"text": "品目名称"}, {"text": "数量"}, {"text": "最高限价"}, {"text": "合计预算总价（元）"}, {"text": "单价估算（万元）"}],
                    [{"text": "医用磁共振设备"}, {"text": "3台"}, {"text": "35850000.0"}, {"text": "35850000.0"}, {"text": "3585"}],
                    [{"text": "未知数字"}, {"text": "1"}, {"text": "100"}, {"text": "12345"}, {"text": "99"}],
                ],
            },
            {"index": 3, "kind": "paragraph", "text": "采购内容：3.0T磁共振成像系统及彩超设备，推荐品牌联影、迈瑞；要求提供原厂授权书，不接受进口产品。"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.7.0")
    long_brief = "郴州市第一人民医院采购医用磁共振设备3台及彩超设备，预算与最高限价均为35850000元。" + "重点关注核心影像参数、原厂授权承诺、质保售后响应与不接受进口产品约束。" * 6
    assert 512 < len(long_brief.encode("utf-8")) <= 1536

    res = verify_model_extraction(
        doc,
        ctx,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": "某市2026年度重大专项医疗设备采购公开招标公告",
            "buyer_quote": "名称",  # junk header must be rejected!
            "published_at_quote": "2026年12月01日",
            "budget_quote": "35850000.0",  # under column 合计预算总价（元） -> 35850000 CNY
            "subject_categories": [{"code": "medical_equipment", "evidence_quote": "3.0T磁共振成像系统"}],  # body grounded!
            "search_keywords": [
                {"keyword": "ＭＲＩ", "evidence_quote": "3.0T磁共振成像系统"},
                {"keyword": "mri", "evidence_quote": "3.0T磁共振成像系统"},  # duplicate case-insensitively
                {"keyword": "核磁共振", "evidence_quote": "3.0T磁共振成像系统"},
                {"keyword": "招标公告", "evidence_quote": "某市2026年度重大专项医疗设备采购公开招标公告"},  # stopword dropped
                {"keyword": "联影", "evidence_quote": "推荐品牌联影、迈瑞"},
                {"keyword": "原厂授权", "evidence_quote": "要求提供原厂授权书"},
                {"keyword": "不存在幻觉词", "evidence_quote": "完全不存在的句子"},  # ungrounded dropped
            ],
            "decision_brief": {"summary": long_brief, "evidence_quote": "采购内容：3.0T磁共振成像系统"},
            "lots": [{
                "lot_key": "1",
                "budget_quote": "3585",  # under column 单价估算（万元） -> 35850000 CNY
                "deadlines": [{"type": "bid_submission", "at_quote": "2026年1月4日09:00"}],  # inverted >180d before pub -> rejected!
            }],
        },
    )
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert "buyer" not in fact  # junk "名称" rejected
    assert fact["budget"] == {"value": "35850000", "currency": "CNY", "raw": "35850000.0", "prov": fact["budget"]["prov"]}
    assert fact["lots"][0]["budget"]["value"] == "35850000"
    assert "deadlines" not in fact["lots"][0]
    assert fact["subject_categories"][0]["category"]["code"] == "medical_equipment"
    assert fact["subject_categories"][0]["source_field"] == "/body"
    assert [x["keyword"] for x in fact["search_keywords"]] == ["MRI", "核磁共振", "联影", "原厂授权"]
    assert fact["decision_brief"]["summary"] == long_brief
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}
    tiers = summarize_verification_tiers(fact, res.warnings)
    assert tiers["l3"]["accepted"] == 5 and tiers["l3"]["rejected"] == 1

    # Pure bare number with no currency header is still rejected.
    plain_doc = Document({
        "snapshot_ref": "snp_" + "4" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "测试招标公告"},
            {"index": 1, "kind": "table", "rows": [[{"text": "编号"}, {"text": "数值"}], [{"text": "A1"}, {"text": "12345"}]]},
        ],
    })
    p_ctx = ExtractionContext(plain_doc, "proc.llm-cleaner@0.7.0")
    p_res = verify_model_extraction(plain_doc, p_ctx, {
        "is_procurement_notice": True, "notice_type": "tender", "title_quote": "测试招标公告", "budget_quote": "12345",
    })
    assert "budget" not in p_res.facts[0]

    # Foreign currency headers (美元/USD), non-currency "元" substrings (电子元器件/单元),
    # and adjacent data-cell unit bleed (["服务器", "5000元", "10"]) must NEVER fabricate CNY money!
    neg_table_doc = Document({
        "snapshot_ref": "snp_" + "7" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "负例表格单位隔离测试公告"},
            {
                "index": 1,
                "kind": "table",
                "rows": [
                    [{"text": "品目名称"}, {"text": "数量"}, {"text": "第一单元"}, {"text": "预算（美元）"}],
                    [{"text": "电子元器件"}, {"text": "100"}, {"text": "200"}, {"text": "50000"}],
                    [{"text": "服务器"}, {"text": "5000元"}, {"text": "10"}, {"text": "80000"}],
                ],
            },
        ],
    })
    n_ctx = ExtractionContext(neg_table_doc, "proc.llm-cleaner@0.7.0")
    n_res = verify_model_extraction(neg_table_doc, n_ctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "负例表格单位隔离测试公告",
        "budget_quote": "50000",   # under 预算（美元） -> rejected
        "max_price_quote": "200",  # under 第一单元 -> rejected
        "lots": [
            {"lot_key": "1", "bid_bond_quote": "100", "document_fee_quote": "10"},  # under 数量 / 电子元器件 / 5000元 bleed -> rejected
        ],
    })
    nf = n_res.facts[0]
    assert "budget" not in nf and "max_price" not in nf
    assert "bid_bond" not in nf["lots"][0] and "document_fee" not in nf["lots"][0]

    # Pure security-guard / armed-escort title must NOT pollute security_weak_current or it_software.
    guard_doc = Document({
        "snapshot_ref": "snp_" + "5" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市人民医院保安服务及武装押运采购项目招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购保安驻点巡逻服务和现金武装押运服务，需具备保安服务许可证。"},
        ],
    })
    g_ctx = ExtractionContext(guard_doc, "proc.llm-cleaner@0.7.0")
    g_res = verify_model_extraction(guard_doc, g_ctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某市人民医院保安服务及武装押运采购项目招标公告",
        "subject_categories": [
            {"code": "security_weak_current", "evidence_quote": "保安服务及武装押运"},
            {"code": "property_service", "evidence_quote": "保安服务"},
        ],
    })
    assert [sc["category"]["code"] for sc in g_res.facts[0]["subject_categories"]] == ["property_service"]

    # 2. merge_verified_fact replaces junk rule header placeholders ("名称" / "投标人名称"), accepts /body categories,
    #    upgrades old 0.6.0 model decision_brief & search_keywords, and leaves ZERO orphan ev_ refs.
    aw_doc = Document({
        "snapshot_ref": "snp_" + "6" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "全椒县专项项目中标结果公示"},
            {"index": 1, "kind": "paragraph", "text": "采购人：全椒县住房和城乡建设局；中标人：名称"},
            {"index": 2, "kind": "paragraph", "text": "中标单位：中禹园林建设集团有限公司，中标金额10597866.91元。"},
        ],
    })
    b_ctx = ExtractionContext(aw_doc, "proc.result-notice@0.2.1")
    u0 = [u for u in aw_doc.units() if u.block == 0][0]
    u1 = [u for u in aw_doc.units() if u.block == 1][0]
    p_idx = u1.text.index("全椒县住房和城乡建设局")
    j_idx = u1.text.index("名称")
    base_aw = {
        "notice_type": "award",
        "title": b_ctx.text(u0.span(0, len(u0.text)), method="rule"),
        "buyer": b_ctx.org(u1.span(j_idx, j_idx + 2), method="rule"),  # junk rule buyer!
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": b_ctx.new_id("bdr", "1", "0", "名称"),
                "stage": "award",
                "is_winner": True,
                "bidder": b_ctx.org(u1.span(j_idx, j_idx + 2), method="rule"),  # junk rule winner!
            }],
        }],
        "decision_brief": {
            "summary": "旧版0.6.0摘要占位",
            "prov": b_ctx.prov(u0.span(0, 6), confidence=0.85, method="model"),
        },
    }
    l_ctx = ExtractionContext(aw_doc, "proc.llm-cleaner@0.7.0")
    l_res = verify_model_extraction(aw_doc, l_ctx, {
        "is_procurement_notice": True,
        "notice_type": "award",
        "title_quote": u0.text,
        "buyer_quote": "全椒县住房和城乡建设局",
        "subject_categories": [{"code": "municipal_infrastructure", "evidence_quote": "中禹园林建设集团有限公司"}],
        "search_keywords": [
            {"keyword": "排水管网", "evidence_quote": "中标单位：中禹园林建设集团有限公司"},
            {"keyword": "市政工程", "evidence_quote": "全椒县住房和城乡建设局"},
        ],
        "decision_brief": {
            "summary": "全椒县住房和城乡建设局专项项目中标单位为中禹园林建设集团有限公司，中标金额为10597866.91元。",
            "evidence_quote": "中标单位：中禹园林建设集团有限公司，中标金额10597866.91元。",
        },
        "lots": [{
            "lot_key": "1",
            "bid_results": [{"stage": "award", "is_winner": True, "bidder_quote": "中禹园林建设集团有限公司"}],
        }],
    })
    merged_aw, merged_ev, added = merge_verified_fact(
        base_aw, b_ctx.evidence, l_res.facts[0], l_ctx.evidence, doc=aw_doc
    )
    assert merged_aw["buyer"]["name_raw"] == "全椒县住房和城乡建设局"
    assert merged_aw["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "中禹园林建设集团有限公司"
    assert "search_keywords" in added and "decision_brief" in added and "lots.bid_results" in added
    assert "旧版0.6.0" not in merged_aw["decision_brief"]["summary"]
    assert set(merged_ev) == {ref for _, ref in evidence_links([merged_aw])}
    assert not validate_extraction(aw_doc, [merged_aw], merged_ev)
    # Schema validation also succeeds!
    _schema_ok = _with_public_meta(merged_aw, aw_doc)
    _schema_ok["schema_version"] = "1.3.0"
    assert list(validator.iter_errors(_schema_ok)) == []

    # Valid rule buyer must NEVER be overwritten!
    valid_base = copy.deepcopy(base_aw)
    valid_base["buyer"] = b_ctx.org(u1.span(p_idx, p_idx + len("全椒县住房和城乡建设局")), method="rule")
    merged_kept, _, kept_added = merge_verified_fact(valid_base, b_ctx.evidence, l_res.facts[0], l_ctx.evidence, doc=aw_doc)
    assert "buyer" not in kept_added and merged_kept["buyer"]["prov"]["method"] == "rule"


def test_slice4b_tighter_guards_bare_org_suffix_and_all_canonical_notice_types(monkeypatch):
    monkeypatch.chdir(ROOT)
    validator, _ = _validator("domains/procurement/notice.schema.json")

    # 1. Bare generic org suffixes ("人民医院", "中心医院", "人民政府") are rejected, while prefixed names pass.
    org_doc = Document({
        "snapshot_ref": "snp_" + "7" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "医疗设备采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：人民医院；实际采购单位：合肥市人民医院"},
        ],
    })
    ctx_bad = ExtractionContext(org_doc, "proc.llm-cleaner@0.7.0")
    res_bad = verify_model_extraction(org_doc, ctx_bad, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "医疗设备采购招标公告",
        "buyer_quote": "人民医院",
    })
    assert "buyer" not in res_bad.facts[0]
    assert any(w.get("code") == "UNVERIFIED_MODEL_ORG" for w in res_bad.warnings)

    ctx_good = ExtractionContext(org_doc, "proc.llm-cleaner@0.7.0")
    res_good = verify_model_extraction(org_doc, ctx_good, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "医疗设备采购招标公告",
        "buyer_quote": "合肥市人民医院",
    })
    assert res_good.facts[0]["buyer"]["name_raw"] == "合肥市人民医院"

    # 2. Tighter medical & security/IT negative guards.
    for blocked_title, blocked_quote in (
        ("某医院中成药及疫苗集中采购公告", "中成药及疫苗"),
        ("某县动物防疫疫苗采购项目招标公告", "动物防疫疫苗"),
        ("某市人民医院病房楼维修改造工程招标公告", "病房楼维修改造"),
    ):
        mdoc = Document({
            "snapshot_ref": "snp_" + "8" * 26,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [
                {"index": 0, "kind": "heading", "text": blocked_title},
                {"index": 1, "kind": "paragraph", "text": f"采购内容：{blocked_quote}"},
            ],
        })
        mres = verify_model_extraction(mdoc, ExtractionContext(mdoc, "proc.llm-cleaner@0.7.0"), {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": blocked_title,
            "subject_categories": [{"code": "medical_equipment", "evidence_quote": blocked_quote}],
        })
        assert not mres.facts[0].get("subject_categories"), f"expected medical_equipment rejection on {blocked_title}"

    for sec_title, sec_quote in (
        ("某大厦消防设施年度检测项目招标公告", "消防设施年度检测"),
        ("某银行武装押运寄库及保安看护服务采购公告", "押运寄库及保安看护"),
        ("某园区物业服务采购招标公告", "物业服务"),
    ):
        sdoc = Document({
            "snapshot_ref": "snp_" + "9" * 26,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [
                {"index": 0, "kind": "heading", "text": sec_title},
                {"index": 1, "kind": "paragraph", "text": f"服务范围：{sec_quote}"},
            ],
        })
        sres = verify_model_extraction(sdoc, ExtractionContext(sdoc, "proc.llm-cleaner@0.7.0"), {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": sec_title,
            "subject_categories": [
                {"code": "security_weak_current", "evidence_quote": sec_quote},
                {"code": "it_software", "evidence_quote": sec_quote},
            ],
        })
        assert not sres.facts[0].get("subject_categories"), f"expected security/it rejection on {sec_title}"

    # 3. Newly added canonical notice_types pass verify_model_extraction, validate_extraction, and notice.schema.json.
    for nt, title, summary_q in (
        ("plan", "某医院2027年招标计划公示", None),
        ("termination", "某工程项目终止公告", "因采购需求调整，终止本项目招标"),
        ("failure", "某工程废标流标公告", "有效投标人不足三家，本项目废标"),
        ("acceptance", "某信息系统项目履约验收公告", None),
        ("price_limit", "某工程最高投标限价公示", None),
        ("supplier_enrollment", "某集团框架入围供应商征集公告", None),
    ):
        ndoc = Document({
            "snapshot_ref": "snp_" + "A" * 26,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [
                {"index": 0, "kind": "heading", "text": title},
                {"index": 1, "kind": "paragraph", "text": summary_q or "公告正文内容"},
            ],
        })
        nctx = ExtractionContext(ndoc, "proc.llm-cleaner@0.7.0")
        nres = verify_model_extraction(ndoc, nctx, {
            "is_procurement_notice": True,
            "notice_type": nt,
            "title_quote": title,
            "amendment_summary_quote": summary_q,
        })
        assert len(nres.facts) == 1, f"missing fact for notice_type={nt}: {nres.warnings}"
        nf = nres.facts[0]
        assert nf["notice_type"] == nt
        assert not validate_extraction(ndoc, [nf], nctx.evidence)
        schema_doc = _with_public_meta(nf, ndoc)
        schema_doc["schema_version"] = "1.3.0"
        assert list(validator.iter_errors(schema_doc)) == [], f"schema errors for {nt}"


def test_slice_4c_union_merge_subject_categories():
    """Slice 4C: LLM /body subject_categories union-merge onto existing T+0 rule categories."""
    doc = Document({
        "snapshot_ref": "snp_" + "B" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某综合医院新建工程及配套采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "招标范围包括新建住院楼施工及彩色多普勒超声诊断仪采购安装。"},
        ],
    })
    base_ctx = ExtractionContext(doc, "proc.tender-notice@0.5.3")
    u0 = [u for u in doc.units() if u.block == 0][0]
    title_span = u0.span(0, len(u0.text))
    base_fact = {
        "notice_type": "tender",
        "title": base_ctx.text(title_span, method="rule"),
        "subject_categories": [{
            "category": {
                "scheme": "miaoqia:procurement-subject",
                "scheme_version": "1.0.0",
                "code": "construction_engineering",
                "confidence": 0.85,
            },
            "prov": base_ctx.prov(title_span, confidence=0.85, method="rule"),
            "scope": "notice_subject",
            "source_field": "/title/value",
        }],
    }
    llm_ctx = ExtractionContext(doc, "proc.llm-cleaner@0.7.0")
    llm_res = verify_model_extraction(doc, llm_ctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某综合医院新建工程及配套采购招标公告",
        "subject_categories": [
            {"code": "construction_engineering", "evidence_quote": "某综合医院新建工程及配套采购招标公告"},
            {"code": "medical_equipment", "evidence_quote": "彩色多普勒超声诊断仪"},
        ],
    })
    assert len(llm_res.facts) == 1
    merged, merged_ev, fields_added = merge_verified_fact(
        base_fact, base_ctx.evidence, llm_res.facts[0], llm_ctx.evidence, doc=doc,
    )
    codes = [item["category"]["code"] for item in merged.get("subject_categories") or []]
    assert codes == ["construction_engineering", "medical_equipment"]
    assert "subject_categories" in fields_added
    assert set(merged_ev) == {ref for _, ref in evidence_links([merged])}
    assert not validate_extraction(doc, [merged], merged_ev)


def test_wave4a_total_investment_guard_unit_rate_brand_and_termination_reclassify():
    """Wave 4A guards: reject 总投资 in budget, downgrade unit-rate price_kind, drop 山西黑 brand, and reclassify amendment->termination."""
    # 1. Total investment context & 监理 budget inflation guard + 山西黑 stone junk brand
    sup_doc = Document({
        "snapshot_ref": "snp_" + "C" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某高速公路工程施工监理招标公告"},
            {"index": 1, "kind": "paragraph", "text": "项目总投资：580000000元；本次招标最高限价：1800000元；石材要求：山西黑。"},
        ],
    })
    sctx = ExtractionContext(sup_doc, "proc.llm-cleaner@0.8.0")
    sres = verify_model_extraction(sup_doc, sctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某高速公路工程施工监理招标公告",
        "budget_quote": "580000000元",
        "max_price_quote": "1800000元",
        "lots": [{
            "lot_key": "1",
            "items": [{"name_quote": "施工监理", "brand_required_quote": "山西黑"}],
        }],
    })
    sf = sres.facts[0]
    assert "budget" not in sf
    assert sf["max_price"]["value"] == "1800000"
    assert "brand_required" not in sf["lots"][0]["items"][0]

    # 2. Enriching an amendment with strong body termination reclassifies notice_type + sets ending + removes amendment
    amd_doc = Document({
        "snapshot_ref": "snp_" + "D" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某医院设备采购变更公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：经批准已具备招标条件，现进行公开招标。"},
            {"index": 2, "kind": "paragraph", "text": "更正事项：因采购计划调整，本项目终止采购。"},
            {"index": 3, "kind": "paragraph", "text": "采购单位：合肥市第一人民医院"},
        ],
    })
    bctx = ExtractionContext(amd_doc, "proc.amendment-notice@0.1.0")
    u0 = [u for u in amd_doc.units() if u.block == 0][0]
    u1 = [u for u in amd_doc.units() if u.block == 1][0]
    u2 = [u for u in amd_doc.units() if u.block == 2][0]
    base_amd = {
        "notice_type": "amendment",
        "title": bctx.text(u0.span(0, len(u0.text)), method="rule"),
        "buyer": bctx.org(u1.span(4, len(u1.text)), method="rule"),  # glued sentence buyer!
        "amendment": {
            "amends_notice_ids": [],
            "original_reference": bctx.text(u0.span(0, len(u0.text)), method="rule"),
            "changes": [],
            "summary": bctx.text(u2.span(0, len(u2.text)), method="rule"),
        },
    }
    lctx = ExtractionContext(amd_doc, "proc.llm-cleaner@0.8.0")
    lres = verify_model_extraction(amd_doc, lctx, {
        "is_procurement_notice": True,
        "notice_type": "termination",
        "title_quote": u0.text,
        "buyer_quote": "合肥市第一人民医院",
        "amendment_summary_quote": "因采购计划调整，本项目终止采购。",
    }, base_fact=base_amd, base_evidence=bctx.evidence)
    merged_t, merged_ev_t, added_t = merge_verified_fact(
        base_amd, bctx.evidence, lres.facts[0], lctx.evidence, doc=amd_doc
    )
    assert merged_t["notice_type"] == "termination"
    assert "amendment" not in merged_t
    assert merged_t["ending"]["ending_type"] == "terminated"
    assert merged_t["buyer"]["name_raw"] == "合肥市第一人民医院"
    assert "notice_type" in added_t and "buyer" in added_t
    assert set(merged_ev_t) == {ref for _, ref in evidence_links([merged_t])}
    assert not validate_extraction(amd_doc, [merged_t], merged_ev_t)


def test_wave5b_doc_obtain_end_service_category_and_junk_brands():
    doc = Document({
        "snapshot_ref": "snp_" + "E" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某公路环境保护技术服务及工程监理招标公告"},
            {"index": 1, "kind": "paragraph", "text": "项目总投资11962000000元；最高限价：3600000元；文件获取时间：2026年12月4日至2026年12月11日 17:00。"},
            {"index": 2, "kind": "paragraph", "text": "采购货物清单：图书，宝萝1号，迈瑞。"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res = verify_model_extraction(doc, ctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "procurement_category": "works",
        "title_quote": "某公路环境保护技术服务及工程监理招标公告",
        "budget_quote": "11962000000元",
        "max_price_quote": "3600000元",
        "lots": [{
            "lot_key": "1",
            "deadlines": [{"type": "doc_obtain_end", "at_quote": "2026年12月4日至2026年12月11日 17:00"}],
            "items": [
                {"name_quote": "图书", "brand_required_quote": "图书"},
                {"name_quote": "宝萝1号", "brand_required_quote": "宝萝1号"},
                {"name_quote": "迈瑞", "brand_required_quote": "迈瑞"},
            ],
        }],
    })
    f = res.facts[0]
    assert f["procurement_category"] == "services"
    assert "budget" not in f
    assert f["max_price"]["value"] == "3600000"
    assert f["lots"][0]["deadlines"][0]["at"]["value"] == "2026-12-11T09:00:00Z"
    assert [it.get("brand_required", {}).get("value") for it in f["lots"][0]["items"]] == [None, None, "迈瑞"]


def test_wave6_overlay_extraction_brand_hygiene_and_bid_result_price_merge():
    from miaoqia.sdk.document import TextUnit
    from miaoqia_pack_procurement.extractors.llm_verified import (
        extract_model_only_overlay,
        merge_verified_fact,
        normalize_fact_procurement_category,
    )

    doc = Document({
        "snapshot_ref": "snp_" + "F" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某医院彩超及被服采购EPC监理中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市第一人民医院  项目编号：HF-2026-009"},
            {"index": 2, "kind": "paragraph", "text": "预算金额：3336331800元  最高限价：13250000元"},
            {"index": 3, "kind": "paragraph", "text": "中标人：成都华润公司（91510100MA61234567） 中标金额：1490640.00元"},
            {"index": 4, "kind": "paragraph", "text": "要求品牌：国产化，FibroScan，Center，XX制衣总厂，深圳开立，联想智慧科技"},
        ],
    })
    rctx = ExtractionContext(doc, "proc.result-notice@0.2.3")
    base_fact = {
        "notice_type": "award",
        "title": rctx.text(TextUnit(doc.blocks[0]["text"], 0).span(0, len(doc.blocks[0]["text"])), method="rule"),
        "project_code": rctx.text(TextUnit(doc.blocks[1]["text"], 1).span(19, 30), method="rule"),
        "procurement_category": "works",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": rctx.new_id("bdr", "1", "award", "0", "成都华润公司"),
                "stage": "award",
                "result_kind": "contract_award",
                "is_winner": True,
                "bidder": rctx.org(TextUnit(doc.blocks[3]["text"], 3).span(4, 10), method="rule"),
            }],
        }],
    }
    lctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    lres = verify_model_extraction(doc, lctx, {
        "is_procurement_notice": True,
        "notice_type": "award",
        "procurement_category": "works",
        "title_quote": doc.blocks[0]["text"],
        "buyer_quote": "某市第一人民医院",
        "budget_quote": "3336331800元",
        "max_price_quote": "13250000元",
        "lots": [{
            "lot_key": "1",
            "items": [
                {"name_quote": "国产化", "brand_required_quote": "国产化"},
                {"name_quote": "FibroScan", "brand_required_quote": "FibroScan"},
                {"name_quote": "XX制衣总厂", "brand_required_quote": "XX制衣总厂"},
                {"name_quote": "深圳开立", "brand_required_quote": "深圳开立"},
                {"name_quote": "联想智慧科技", "brand_required_quote": "联想智慧科技"},
            ],
            "bid_results": [{
                "bidder_quote": "成都华润公司",
                "bidder_uscc_quote": "91510100MA61234567",
                "price_quote": "1490640.00元",
                "price_kind": "total",
            }],
        }],
    })
    lf = lres.facts[0]
    # Narrow noise guard keeps valid 13250000 max_price even with 3.336B parent investment!
    assert lf["max_price"]["value"] == "13250000"
    # Junk & unmapped factory brands dropped, while 深圳开立 / 联想智慧科技 alias-kept!
    kept_brands = [it.get("brand_required", {}).get("value") for it in lf["lots"][0]["items"]]
    assert kept_brands == [None, None, None, "深圳开立", "联想智慧科技"]

    # Inject a poisoned @0.2.1 rule field ("名称：...") alongside model fields, ensure extract_model_only_overlay strips it!
    legacy_poisoned = copy.deepcopy(lf)
    bad_ev = rctx.evidence
    legacy_poisoned["agency"] = {
        "name_raw": "名称：毒化代理",
        "prov": {"evidence_ref": base_fact["title"]["prov"]["evidence_ref"], "method": "rule", "confidence": 0.9, "extractor": "proc.result-notice@0.2.1"},
    }
    overlay = extract_model_only_overlay(legacy_poisoned, base_fact, doc=doc)
    assert "agency" not in overlay
    assert overlay["procurement_category"] == "services"
    merged, pruned_ev, added = merge_verified_fact(base_fact, bad_ev, overlay, {**lctx.evidence, **bad_ev}, doc=doc)
    normalize_fact_procurement_category(merged)
    assert merged["buyer"]["name_raw"] == "某市第一人民医院"
    assert merged["procurement_category"] == "services"
    assert merged["lots"][0]["bid_results"][0]["price"]["value"] == "1490640"
    assert merged["lots"][0]["bid_results"][0]["bidder"]["uscc"] == "91510100MA61234567"
    assert "lots.bid_results.price" in added and "lots.bid_results.bidder.uscc" in added
    assert set(pruned_ev) == {ref for _, ref in evidence_links([merged])}


def test_wave7b_agency_fee_award_rejection_and_guard_overlay_pruning():
    """Wave 7B: reject proxy agency service fees on award_amount and prune pure-guard security_weak_current overlays."""
    from miaoqia.sdk.document import TextUnit
    from miaoqia_pack_procurement.extractors.llm_verified import extract_model_only_overlay

    doc = Document({
        "document_version": "1.0",
        "snapshot_ref": "snp_01JXYZ000000000000000000W7",
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某机关物业保安服务采购中标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市机关事务管理局  项目编号：HN-2026-W7B"},
            {"index": 2, "kind": "paragraph", "text": "中标人：某安保有限公司"},
            {"index": 3, "kind": "paragraph", "text": "六、代理服务收费标准及金额：收费金额：51,800.00元"},
        ],
    })
    lctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    lres = verify_model_extraction(doc, lctx, {
        "is_procurement_notice": True,
        "notice_type": "award",
        "procurement_category": "services",
        "title_quote": doc.blocks[0]["text"],
        "buyer_quote": "某市机关事务管理局",
        "award_amount_quote": "51,800.00元",
        "lots": [{"lot_key": "1", "bid_results": [{"bidder_quote": "某安保有限公司"}]}],
        "subject_categories": ["security_weak_current", "property_service"],
    })
    assert "award_amount" not in lres.facts[0]

    rctx = ExtractionContext(doc, "proc.result-notice@0.2.5")
    base_fact = {
        "notice_type": "award",
        "title": rctx.text(TextUnit(doc.blocks[0]["text"], 0).span(0, len(doc.blocks[0]["text"])), method="rule"),
    }
    hist_llm = {
        "award_amount": {"value": "51800", "currency": "CNY", "raw": "51,800.00元", "prov": lctx.prov(doc.block_span(3), 0.9, method="model")},
        "subject_categories": [
            {"category": {"scheme": "miaoqia:procurement-subject", "scheme_version": "1.0.0", "code": "security_weak_current"},
             "prov": lctx.prov(doc.block_span(0), 0.9, method="model")},
            {"category": {"scheme": "miaoqia:procurement-subject", "scheme_version": "1.0.0", "code": "property_service"},
             "prov": lctx.prov(doc.block_span(0), 0.9, method="model")},
        ],
    }
    overlay = extract_model_only_overlay(hist_llm, base_fact, doc=doc, llm_evidence=lctx.evidence)
    assert "award_amount" not in overlay
    assert [sc["category"]["code"] for sc in overlay["subject_categories"]] == ["property_service"]


def test_wave8a_guard_and_non_medical_category_suppression():
    """Wave 8A: suppress industrial CT/X-ray/laser/vet medical_equipment and guard/logistics it_software/security_weak_current."""
    from miaoqia_pack_procurement.extractors._common import (
        classify_title_subject_categories,
        is_blocked_medical_title,
        is_blocked_security_or_it_title,
    )

    for non_med in (
        "某高校高能工业CT无损检测系统采购公告",
        "某研究所超导X射线衍射光学激光平台采购招标公告",
        "某县动物防疫冷链及消杀物资采购公告",
    ):
        assert is_blocked_medical_title(non_med) is True
        assert "medical_equipment" not in classify_title_subject_categories(non_med)

    # Real clinical device keeps medical_equipment
    assert is_blocked_medical_title("某医院256排医疗CT及X射线机采购公告") is False
    assert "medical_equipment" in classify_title_subject_categories("某医院256排医疗CT及X射线机采购公告")

    # Guard / logistics / order maintenance suppresses both security_weak_current and it_software
    guard_title = "某高校校园秩序维护及后勤保障服务外包招标公告"
    assert is_blocked_security_or_it_title(guard_title) is True
    cats = classify_title_subject_categories(guard_title)
    assert "security_weak_current" not in cats and "it_software" not in cats
    assert "property_service" in cats

    gdoc = Document({
        "document_version": "1.0",
        "snapshot_ref": "snp_01JXYZ000000000000000000W8",
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{"index": 0, "kind": "heading", "text": guard_title}],
    })
    gctx = ExtractionContext(gdoc, "proc.llm-cleaner@0.8.0")
    gres = verify_model_extraction(gdoc, gctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "procurement_category": "services",
        "title_quote": guard_title,
        "lots": [{"lot_key": "1"}],
        "subject_categories": [
            {"code": "security_weak_current", "evidence_quote": guard_title},
            {"code": "it_software", "evidence_quote": guard_title},
            {"code": "property_service", "evidence_quote": guard_title},
        ],
    })
    assert [sc["category"]["code"] for sc in gres.facts[0]["subject_categories"]] == ["property_service"]

    # Decoupled cybersecurity & fire protection: cybersecurity keeps it_software and blocks security_weak_current;
    # fire gas-extinguishing / police weapon cabinet blocks security_weak_current.
    cyber_title = "2026年某基地系统软件等保测试及渗透测试和漏洞扫描服务采购"
    cdoc = Document({
        "document_version": "1.0",
        "snapshot_ref": "snp_01JXYZ000000000000000000W9",
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{"index": 0, "kind": "heading", "text": cyber_title}],
    })
    cctx = ExtractionContext(cdoc, "proc.llm-cleaner@0.8.0")
    cres = verify_model_extraction(cdoc, cctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "procurement_category": "services",
        "title_quote": cyber_title,
        "lots": [{"lot_key": "1"}],
        "subject_categories": [
            {"code": "security_weak_current", "evidence_quote": cyber_title},
            {"code": "it_software", "evidence_quote": cyber_title},
        ],
    })
    assert [sc["category"]["code"] for sc in cres.facts[0]["subject_categories"]] == ["it_software"]


def test_multi_lot_tender_expansion_and_anti_grafting():
    """Wave 9A: expand unconfirmed single placeholder lot into verified LLM lots, but block money grafting onto confirmed single lot."""
    doc = Document({
        "document_version": "1.0",
        "snapshot_ref": "snp_01JXYZ000000000000000000ML",
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某医院医疗设备及家具双包采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "投标截止时间：2026年12月20日09时30分"},
            {"index": 2, "kind": "paragraph", "text": "包1：医疗设备采购，预算金额：120万元"},
            {"index": 3, "kind": "paragraph", "text": "包2：办公家具采购，预算金额：80万元"},
        ],
    })
    bctx = ExtractionContext(doc, "proc.tender@0.5.5")
    base_fact = {
        "notice_id": "ntc_01JXYZ000000000000000000ML",
        "notice_type": "tender",
        "title": bctx.text(doc.block_span(0)),
        "lots": [
            {
                "lot_key": "1",
                "consortium_allowed": False,
                "deadlines": [
                    {"id": "ddl_1", "type": "bid_deadline", "at": bctx.text(doc.block_span(1))}
                ],
            }
        ],
    }
    lctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    lres = verify_model_extraction(doc, lctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某医院医疗设备及家具双包采购招标公告",
        "lots": [
            {
                "lot_key": "包1",
                "name_quote": "包1：医疗设备采购",
                "budget_quote": "120万元",
            },
            {
                "lot_key": "包2",
                "name_quote": "包2：办公家具采购",
                "budget_quote": "80万元",
            },
        ],
    })
    merged, pruned_ev, fields_added = merge_verified_fact(
        base_fact, bctx.evidence, lres.facts[0], lctx.evidence, doc=doc
    )
    assert "lots" in fields_added
    assert [l["lot_key"] for l in merged["lots"]] == ["包1", "包2"]
    assert merged["lots"][0]["budget"]["value"] == "1200000"
    assert merged["lots"][1]["budget"]["value"] == "800000"
    # Placeholder-level deterministic defaults are preserved on both expanded lots
    assert merged["lots"][0]["consortium_allowed"] is False
    assert merged["lots"][1]["consortium_allowed"] is False
    assert merged["lots"][0]["deadlines"][0]["type"] == "bid_deadline"
    assert merged["lots"][1]["deadlines"][0]["type"] == "bid_deadline"
    used_refs = {ref for _, ref in evidence_links([merged])}
    assert used_refs == set(pruned_ev.keys())

    # Anti-grafting: if deterministic base already confirmed lot "1" (e.g. from item table),
    # block LLM budget/max_price from multi-lot LLM lots grafting onto that unexpanded single lot.
    confirmed_base = copy.deepcopy(base_fact)
    confirmed_base["lots"] = [{
        "lot_key": "1",
        "name": bctx.text(doc.block_span(0)),
        "items": [{"id": "itm_1", "name": bctx.text(doc.block_span(0))}],
    }]
    lctx_num = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    lres_num = verify_model_extraction(doc, lctx_num, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某医院医疗设备及家具双包采购招标公告",
        "lots": [
            {"lot_key": "1", "budget_quote": "120万元", "max_price_quote": "120万元"},
            {"lot_key": "2", "budget_quote": "80万元", "max_price_quote": "80万元"},
        ],
    })
    graft_blocked, _, _ = merge_verified_fact(
        confirmed_base, bctx.evidence, lres_num.facts[0], lctx_num.evidence, doc=doc
    )
    assert len(graft_blocked["lots"]) == 1
    assert "budget" not in graft_blocked["lots"][0]
    assert "max_price" not in graft_blocked["lots"][0]


def test_wave15c_expand_collapsed_award_to_multilot_and_reject_empty_second_lot():
    from miaoqia.sdk import Document, ExtractionContext, verify_quote_span
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors.llm_verified import (
        merge_verified_fact,
        verify_model_extraction,
    )

    html = (
        "<h1>某单位双包设备采购中标结果公告</h1>"
        "<p>采购人：合肥市第一人民医院</p>"
        "<p>包1中标供应商：安徽甲医疗科技有限公司，中标金额：120万元</p>"
        "<p>包2中标供应商：安徽乙医疗科技有限公司，中标金额：80万元</p>"
    )
    doc = Document(prod_html(html, "snp_" + "m" * 26))
    bctx = ExtractionContext(doc, "proc.result-notice@0.2.15")
    sp_title = verify_quote_span(doc, "某单位双包设备采购中标结果公告")
    sp_b1 = verify_quote_span(doc, "安徽甲医疗科技有限公司")
    sp_b2 = verify_quote_span(doc, "安徽乙医疗科技有限公司")
    assert sp_title is not None and sp_b1 is not None and sp_b2 is not None
    base_fact = {
        "id": "ntc_" + "M" * 26,
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "classification": "public",
        "rights_tags": ["public:anhui-ggzy"],
        "notice_type": "award",
        "title": bctx.text(sp_title),
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "result_kind": "contract_award",
                        "bidder": bctx.org(sp_b1),
                    },
                    {
                        "stage": "award",
                        "is_winner": True,
                        "result_kind": "contract_award",
                        "bidder": bctx.org(sp_b2),
                    },
                ],
            }
        ],
    }

    # 1. Valid multi-lot LLM expansion preserving deterministic bidders across >=2 lots with bid_results succeeds
    lctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    lres = verify_model_extraction(doc, lctx, {
        "is_procurement_notice": True,
        "notice_type": "award",
        "title_quote": "某单位双包设备采购中标结果公告",
        "lots": [
            {
                "lot_key": "包1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "result_kind": "contract_award",
                    "rank": 1,
                    "bidder_quote": "安徽甲医疗科技有限公司",
                    "price_quote": "120万元",
                }],
            },
            {
                "lot_key": "包2",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "result_kind": "contract_award",
                    "rank": 1,
                    "bidder_quote": "安徽乙医疗科技有限公司",
                    "price_quote": "80万元",
                }],
            },
        ],
    })
    expanded, pruned_ev, fields_added = merge_verified_fact(
        base_fact, bctx.evidence, lres.facts[0], lctx.evidence, doc=doc
    )
    assert "lots.bid_results" in fields_added
    assert [l["lot_key"] for l in expanded["lots"]] == ["包1", "包2"]
    assert expanded["lots"][0]["bid_results"][0]["price"]["value"] == "1200000"
    assert expanded["lots"][1]["bid_results"][0]["price"]["value"] == "800000"
    assert {ref for _, ref in evidence_links([expanded])} == set(pruned_ev.keys())

    # 2. Dummy empty second lot must NOT trigger multi-lot replacement of valid base_fact
    dummy_lres = copy.deepcopy(lres.facts[0])
    dummy_lres["lots"] = [
        copy.deepcopy(lres.facts[0]["lots"][0]),
        {"lot_key": "包2"},
    ]
    blocked, _, added_dummy = merge_verified_fact(
        base_fact, bctx.evidence, dummy_lres, lctx.evidence, doc=doc
    )
    assert "lots.bid_results" not in added_dummy
    assert len(blocked["lots"]) == 1 and blocked["lots"][0]["lot_key"] == "1"


def test_wave16b_quantity_slice_consortium_guard_and_rate_check():
    """Wave 16B: split combined '1套' quantities verbatim, guard award consortium_terms & body IT bleed, reject ％/折."""
    doc = Document({
        "snapshot_ref": "snp_" + "Q" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某小学教学楼施工工程中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "招标范围含门禁监控及信息系统。数量：1套，折扣率：95％，优惠报价：9.2折"},
            {"index": 2, "kind": "paragraph", "text": "中标单位：甲建筑有限公司 牵头人：甲建筑有限公司 联合体成员：乙设计院"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res = verify_model_extraction(doc, ctx, {
        "is_procurement_notice": True,
        "notice_type": "award",
        "title_quote": "某小学教学楼施工工程中标结果公告",
        "award_amount_quote": "9.2折",
        "subject_categories": [
            {"code": "construction_engineering", "evidence_quote": "某小学教学楼施工工程中标结果公告"},
            {"code": "it_software", "evidence_quote": "信息系统"},
        ],
        "lots": [{
            "lot_key": "1",
            "conditions": {"consortium_terms_quote": "牵头人：甲建筑有限公司 联合体成员：乙设计院"},
            "items": [{"name_quote": "门禁监控", "quantity_quote": "1套"}],
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "result_kind": "contract_award",
                "bidder_quote": "甲建筑有限公司",
                "price_quote": "95％",
            }],
        }],
    })
    assert len(res.facts) == 1
    f = res.facts[0]
    assert not validate_extraction(doc, [f], ctx.evidence)
    assert set(ctx.evidence) == {ref for _, ref in evidence_links([f])}
    assert "award_amount" not in f
    assert [c["category"]["code"] for c in f.get("subject_categories") or []] == ["construction_engineering"]
    lot0 = f["lots"][0]
    assert "conditions" not in lot0
    assert lot0["items"][0]["quantity"]["value"] == "1"
    assert lot0["items"][0]["quantity"]["unit_raw"] == "套"
    assert "price" not in lot0["bid_results"][0]


def test_wave17b1_reject_empty_req_stub_and_amendment_changes():
    """Wave 17B-1: reject bare/placeholder eligibility heading stubs and populate/merge grounded amendment changes."""
    from miaoqia.sdk.testing import html_to_document as prod_html

    doc = Document(prod_html(
        "<h1>某信息平台更正公告</h1>"
        "<p>采购人：某市大数据局</p>"
        "<p>更正内容：投标截止时间顺延至2026年12月28日09:30</p>"
        "<p>（2）人员资格要求：</p>"
        "<p>（3）业绩要求：/</p>"
        "<p>（4）资质要求：具备CMMI三级以上资质</p>",
        "snp_" + "w" * 26,
    ))
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.7.0")
    res = verify_model_extraction(doc, ctx, {
        "is_procurement_notice": True,
        "notice_type": "amendment",
        "title_quote": "某信息平台更正公告",
        "buyer_quote": "某市大数据局",
        "amendment_summary_quote": "投标截止时间顺延至2026年12月28日09:30",
        "lots": [{
            "lot_key": "1",
            "deadlines": [{"type": "bid_submission", "at_quote": "2026年12月28日09:30"}],
            "requirements": [
                {"kind": "personnel", "text_quote": "（2）人员资格要求："},
                {"kind": "performance", "text_quote": "（3）业绩要求：/"},
                {"kind": "qualification", "text_quote": "（4）资质要求：具备CMMI三级以上资质"},
            ],
        }],
    })
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert set(ctx.evidence) == {ref for _, ref in evidence_links([fact])}
    reqs = fact["lots"][0]["requirements"]
    assert [r["text"]["value"] for r in reqs] == ["（4）资质要求：具备CMMI三级以上资质"]
    assert any(c["field_path"] == "/lots/0/deadlines/0/at" for c in fact["amendment"]["changes"])

    # Merging LLM amendment onto base amendment preserves summary and union-merges changes cleanly.
    base_doc = doc
    base_ctx = ExtractionContext(base_doc, "proc.amendment-notice@0.1.8")
    t_span = base_doc.block_span(0)
    base_fact = {
        "notice_type": "amendment",
        "title": base_ctx.text(t_span, method="rule"),
        "amendment": {"amends_notice_ids": [], "original_reference": base_ctx.text(t_span, method="rule"), "changes": []},
    }
    merged, merged_ev, added = merge_verified_fact(base_fact, base_ctx.evidence, fact, ctx.evidence, doc=doc)
    assert "amendment.changes" in added
    assert set(merged_ev) >= {ref for _, ref in evidence_links([merged])}
    assert len(merged["amendment"]["changes"]) >= 1

    # Overlay extraction must strip rule-sourced amendment.changes while keeping model-sourced entries.
    from miaoqia_pack_procurement.extractors.llm_verified import extract_model_only_overlay
    mixed_rev = {
        "notice_type": "amendment",
        "amendment": {
            "amends_notice_ids": [],
            "changes": [
                {"id": "amd_" + "1" * 26, "field_path": "/amendment/summary", "after": {"value": "rule"}, "prov": {"evidence_ref": "ev_" + "1" * 26, "confidence": 0.9, "method": "rule"}},
                copy.deepcopy(fact["amendment"]["changes"][0]),
            ],
        },
    }
    overlay = extract_model_only_overlay(mixed_rev, base_fact=base_fact, doc=doc, llm_evidence=ctx.evidence)
    assert len(overlay["amendment"]["changes"]) == 1
    assert overlay["amendment"]["changes"][0]["prov"]["method"] == "model"


def test_wave18b_disqualification_guard_and_llm_lot_key_canonicalization():
    """Wave 18B: block candidate requirements and disqualification text, and merge canonical LLM lot_key into base lot."""
    from miaoqia.sdk.testing import html_to_document as prod_html

    cand_doc = Document(prod_html(
        "<h1>某设备采购中标候选人公示</h1>"
        "<p>采购人：某市医院</p>"
        "<p>标段：第1标段</p>"
        "<p>第一候选人：甲医疗科技有限公司</p>"
        "<p>资格要求：具备医疗器械经营许可证</p>",
        "snp_" + "c" * 26,
    ))
    cand_ctx = ExtractionContext(cand_doc, "proc.llm-cleaner@0.7.0")
    cand_res = verify_model_extraction(cand_doc, cand_ctx, {
        "is_procurement_notice": True,
        "notice_type": "candidate",
        "title_quote": "某设备采购中标候选人公示",
        "buyer_quote": "某市医院",
        "lots": [{
            "lot_key": "第1标段",
            "bid_results": [{"stage": "candidate", "rank": 1, "is_winner": False, "bidder_quote": "甲医疗科技有限公司"}],
            "requirements": [
                {"kind": "qualification", "text_quote": "具备医疗器械经营许可证"},
            ],
        }],
    })
    assert len(cand_res.facts) == 1
    assert "requirements" not in cand_res.facts[0]["lots"][0]
    assert set(cand_ctx.evidence) == {ref for _, ref in evidence_links(list(cand_res.facts))}

    aw_doc = Document(prod_html(
        "<h1>某设备采购中标结果公告</h1>"
        "<p>采购人：某市医院</p>"
        "<p>标段：第1标段</p>"
        "<p>中标人：甲医疗科技有限公司</p>"
        "<p>废标原因：乙公司不满足招标文件要求，资格审查不通过。</p>",
        "snp_" + "q" * 26,
    ))
    aw_ctx = ExtractionContext(aw_doc, "proc.llm-cleaner@0.7.0")
    aw_res = verify_model_extraction(aw_doc, aw_ctx, {
        "is_procurement_notice": True,
        "notice_type": "award",
        "title_quote": "某设备采购中标结果公告",
        "buyer_quote": "某市医院",
        "lots": [{
            "lot_key": "第1标段",
            "bid_results": [{"stage": "award", "is_winner": True, "bidder_quote": "甲医疗科技有限公司"}],
            "requirements": [
                {"kind": "qualification", "text_quote": "乙公司不满足招标文件要求，资格审查不通过。"},
            ],
        }],
    })
    assert len(aw_res.facts) == 1
    assert "requirements" not in aw_res.facts[0]["lots"][0]
    assert set(aw_ctx.evidence) == {ref for _, ref in evidence_links(list(aw_res.facts))}

    td_doc = Document(prod_html(
        "<h1>某设备采购招标公告</h1>"
        "<p>采购人：某市医院</p>"
        "<p>标段：第1标段</p>"
        "<p>资格要求：具备医疗器械经营许可证</p>"
        "<p>说明：投标人不满足招标文件要求将被否决</p>",
        "snp_" + "r" * 26,
    ))
    td_ctx = ExtractionContext(td_doc, "proc.llm-cleaner@0.7.0")
    td_res = verify_model_extraction(td_doc, td_ctx, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某设备采购招标公告",
        "buyer_quote": "某市医院",
        "lots": [{
            "lot_key": "第1标段",
            "requirements": [
                {"kind": "qualification", "text_quote": "具备医疗器械经营许可证"},
                {"kind": "qualification", "text_quote": "投标人不满足招标文件要求将被否决"},
            ],
        }],
    })
    assert len(td_res.facts) == 1
    assert [r["text"]["value"] for r in td_res.facts[0]["lots"][0]["requirements"]] == ["具备医疗器械经营许可证"]
    assert set(td_ctx.evidence) == {ref for _, ref in evidence_links(list(td_res.facts))}

    # Base lot_key="1" receives requirements from LLM lot_key="第1标段" via canonical fallback lookup
    base_ctx = ExtractionContext(td_doc, "proc.tender-notice@0.5.10")
    base_fact = {
        "notice_type": "tender",
        "title": base_ctx.text(td_doc.block_span(0), method="rule"),
        "buyer": base_ctx.org(td_doc.block_span(1), method="rule"),
        "lots": [{"lot_key": "1"}],
    }
    merged_td, _, td_added = merge_verified_fact(base_fact, base_ctx.evidence, td_res.facts[0], td_ctx.evidence, doc=td_doc)
    assert "lots.requirements" in td_added
    assert len(merged_td["lots"]) == 1
    assert merged_td["lots"][0]["lot_key"] == "1"
    assert [r["text"]["value"] for r in merged_td["lots"][0]["requirements"]] == ["具备医疗器械经营许可证"]


def test_e2_2_disqualification_precision_and_art22_preservation():
    """E2.2: preserve Article 22 credit & scoring proof requirements while blocking real disqualification rationales."""
    from miaoqia_pack_procurement.extractors.llm_verified import _is_disqualification_reason

    assert _is_disqualification_reason(
        "在“信用中国”网站查询，无被列入失信被执行人、重大税收违法案件当事人名单、政府采购严重失信行为记录名单及其他不符合《中华人民共和国政府采购法》第二十二条规定条件的信用记录。"
    ) is False
    assert _is_disqualification_reason(
        "提供加盖业主单位公章的工作经验证明材料，证明材料缺项或未提供的不得分。"
    ) is False
    assert _is_disqualification_reason("乙公司未填报任何业绩，资格文件不合格") is True
    assert _is_disqualification_reason("未提供不分包声明") is True  # ntc_01M99TNVH7YCGCMTNPYTKA2YC1
    assert _is_disqualification_reason("中标候选人不符合资格要求，资格审查不通过") is True


def test_wave20_junk_project_code_merge_footnote_lot_and_distinct_price_guard():
    from miaoqia_pack_procurement.extractors.llm_verified import (
        _fold_same_rank_candidate_consortiums_facts,
        _is_junk_project_code_merge,
        _merge_expanded_tender_lots,
    )

    for junk in ("项目名称", "标段名称", "资质能力条件", "中标单位", "单位名称", "无"):
        assert _is_junk_project_code_merge({"value": junk}) is True
    assert _is_junk_project_code_merge({"value": "E11010520260001"}) is False

    # Footnote lot_key must be rejected cleanly before merging expanded tender lots
    placeholder = [{"lot_key": "1"}]
    merged = _merge_expanded_tender_lots(
        placeholder,
        [
            {"lot_key": "1", "name": {"value": "包1：设备"}},
            {"lot_key": "注：上述数量为预估量，仅供参考", "name": {"value": "说明"}},
        ],
        "tender",
        "tender",
    )
    assert merged is None

    # Distinct non-null prices never fold
    kept = _fold_same_rank_candidate_consortiums_facts([
        {
            "stage": "candidate",
            "rank": 1,
            "bidder": {"name_raw": "甲公司"},
            "consortium_members": [{"name_raw": "乙公司"}],
            "price": {"value": "1000", "currency": "CNY"},
        },
        {
            "stage": "candidate",
            "rank": 1,
            "bidder": {"name_raw": "丙公司"},
            "price": {"value": "1100", "currency": "CNY"},
        },
    ])
    assert len(kept) == 2


def test_llm_merge_and_overlay_drop_implausible_cny_money():
    """Implausible > 50B CNY amounts must be stripped across merge/overlay/sanitize while valid CNY and non-CNY stay."""
    from miaoqia_pack_procurement.extractors.llm_merge_policy import (
        extract_model_only_overlay,
        merge_verified_fact,
        sanitize_llm_only_fact,
    )

    def _m(val: str, currency: str = "CNY", method: str = "model") -> dict:
        return {
            "value": val,
            "currency": currency,
            "raw": val,
            "prov": {"method": method, "extractor": "proc.llm-cleaner@0.8.0", "confidence": 0.9, "evidence_ref": "ev_" + "a" * 26},
        }

    bad_award = _m("169892841500")
    bad_lot_budget = _m("1906915037400")
    bad_lot_max = _m("152445376900")
    bad_price = _m("822500000000")
    good_budget = _m("50000000000")  # exact 50B CNY boundary stays
    good_usd = _m("90000000000", currency="USD")  # non-CNY stays

    llm_fact = {
        "notice_type": "award",
        "title": {"value": "测试项目", "prov": {"method": "rule", "extractor": "proc.result-notice@0.2.32", "confidence": 0.95, "evidence_ref": "ev_" + "b" * 26}},
        "award_amount": bad_award,
        "budget": good_budget,
        "max_price": good_usd,
        "lots": [{
            "lot_key": "1",
            "budget": bad_lot_budget,
            "max_price": bad_lot_max,
            "bid_results": [{
                "stage": "award",
                "rank": 1,
                "is_winner": True,
                "bidder": {"name_raw": "测试供应商有限公司", "prov": {"method": "model", "extractor": "proc.llm-cleaner@0.8.0", "confidence": 0.9, "evidence_ref": "ev_" + "c" * 26}},
                "price": bad_price,
                "price_kind": "award",
                "price_kind_prov": {"method": "model", "extractor": "proc.llm-cleaner@0.8.0", "confidence": 0.9, "evidence_ref": "ev_" + "c" * 26},
            }],
        }],
    }

    overlay = extract_model_only_overlay(llm_fact)
    assert "award_amount" not in overlay
    assert overlay["budget"]["value"] == "50000000000"
    assert overlay["max_price"]["currency"] == "USD"
    assert "budget" not in overlay["lots"][0]
    assert "max_price" not in overlay["lots"][0]
    assert "price" not in overlay["lots"][0]["bid_results"][0]
    assert "price_kind" not in overlay["lots"][0]["bid_results"][0]

    sanitized, _, changed = sanitize_llm_only_fact(llm_fact)
    assert "award_amount" not in sanitized
    assert "award_amount" in changed
    assert sanitized["budget"]["value"] == "50000000000"
    assert sanitized["max_price"]["currency"] == "USD"
    assert "budget" not in sanitized["lots"][0]
    assert "max_price" not in sanitized["lots"][0]
    assert "price" not in sanitized["lots"][0]["bid_results"][0]
    assert "lots" in changed

    ev_map = {
        "ev_" + "a" * 26: {"id": "ev_" + "a" * 26, "locator": {"block": 0, "start": 0, "end": 2}},
        "ev_" + "b" * 26: {"id": "ev_" + "b" * 26, "locator": {"block": 0, "start": 0, "end": 2}},
        "ev_" + "c" * 26: {"id": "ev_" + "c" * 26, "locator": {"block": 0, "start": 0, "end": 2}},
    }
    base_fact = {
        "notice_type": "award",
        "title": {"value": "测试项目", "prov": {"method": "rule", "extractor": "proc.result-notice@0.2.32", "confidence": 0.95, "evidence_ref": "ev_" + "b" * 26}},
        "lots": [{"lot_key": "1"}],
    }
    merged, _, _ = merge_verified_fact(base_fact, {"ev_" + "b" * 26: ev_map["ev_" + "b" * 26]}, llm_fact, ev_map)
    assert "award_amount" not in merged
    assert merged["budget"]["value"] == "50000000000"
    assert merged["max_price"]["currency"] == "USD"
    assert "budget" not in merged["lots"][0]
    assert "max_price" not in merged["lots"][0]
    assert "price" not in merged["lots"][0]["bid_results"][0]


def test_pre_r33_llm_verified_guards_perf_buyer_trading_center_and_publicity_range():
    """LLM-verified buyer rejects prior-perf blocks, routes non-self-proc trading centers to agency, and rejects 公示时间 ranges."""
    doc = Document({
        "snapshot_ref": "snp_" + "z" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某省公共资源交易中心关于2026年大型医疗设备集中采购中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "公示时间：自2026年12月22日至2026年12月24日"},
            {"index": 2, "kind": "paragraph", "text": "类似业绩：项目业主：旧业绩业主有限公司"},
            {"index": 3, "kind": "paragraph", "text": "集中采购机构：某省公共资源交易中心"},
            {"index": 4, "kind": "paragraph", "text": "中标供应商：甲医疗有限公司，中标金额：100万元"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res = verify_model_extraction(doc, ctx, {
        "notice_type": "award",
        "title_quote": "某省公共资源交易中心关于2026年大型医疗设备集中采购中标结果公告",
        "buyer_quote": "旧业绩业主有限公司",
        "buyer_block_index": 2,
        "published_at_quote": "2026年12月22日",
        "published_at_block_index": 1,
        "lots": [{"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder_quote": "甲医疗有限公司", "price_quote": "100万元"}]}],
    }, default_confidence=0.85)
    assert res.facts
    assert "buyer" not in res.facts[0]
    assert "published_at" not in res.facts[0]

    # Non-self-procurement trading center proposed as buyer routes to agency.
    ctx2 = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res2 = verify_model_extraction(doc, ctx2, {
        "notice_type": "award",
        "title_quote": "某省公共资源交易中心关于2026年大型医疗设备集中采购中标结果公告",
        "buyer_quote": "某省公共资源交易中心",
        "buyer_block_index": 3,
        "lots": [{"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder_quote": "甲医疗有限公司", "price_quote": "100万元"}]}],
    }, default_confidence=0.85)
    assert res2.facts
    assert "buyer" not in res2.facts[0]
    assert res2.facts[0]["agency"]["name_raw"] == "某省公共资源交易中心"


def test_implausible_unit_max_price_without_budget_no_keyerror():
    """Implausible unit max_price (<1000 CNY) without budget warns cleanly without KeyError: 'budget'."""
    doc = Document({
        "snapshot_ref": "snp_" + "u" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某单位办公耗材单价框架采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "最高限价：120元"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res = verify_model_extraction(doc, ctx, {
        "notice_type": "tender",
        "title_quote": "某单位办公耗材单价框架采购招标公告",
        "max_price_quote": "120元",
        "max_price_block_index": 1,
    }, default_confidence=0.85)
    assert res.facts
    assert "budget" not in res.facts[0]
    assert "max_price" not in res.facts[0]
    assert any(w.get("code") == "UNVERIFIED_MODEL_UNIT_PRICE" for w in res.warnings)


def test_phase1_tolerant_money_quote_org_verification():
    """Phase 1: bare money with left-prefix unit, bracketed money, label prefix, zero-fee, newline wrap, and 本级 org suffix."""
    doc = Document({
        "snapshot_ref": "snp_" + "p" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "湖南省体育彩票管理中心服务器采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：湖南省体育彩票管理中心"},
            {"index": 2, "kind": "paragraph", "text": "预算金额（元）：1437500"},
            {"index": 3, "kind": "paragraph", "text": "最高限价（元）：1000000.00"},
            {"index": 4, "kind": "paragraph", "text": "招标文件售价（元）：0，本项目不需要投标保证金。"},
            {"index": 5, "kind": "paragraph", "text": "获取招标文件时间：2026年12月18日至\n2026年12月24日"},
            {"index": 6, "kind": "paragraph", "text": "参考控制价：【2.65】万元（不含税）"},
        ],
    })
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res = verify_model_extraction(doc, ctx, {
        "notice_type": "tender",
        "title_quote": "湖南省体育彩票管理中心服务器采购招标公告",
        "buyer_quote": "湖南省体育彩票管理中心本级",
        "buyer_block_index": 1,
        "budget_quote": "1437500",
        "budget_block_index": 2,
        "max_price_quote": "1000000.00",
        "max_price_block_index": 3,
        "lots": [{
            "lot_key": "1",
            "budget_quote": "【2.65】万元（不含税）",
            "budget_block_index": 6,
            "document_fee_quote": "售价（元）：0",
            "document_fee_block_index": 4,
            "bid_bond_quote": "本项目不需要投标保证金。",
            "bid_bond_block_index": 4,
            "deadlines": [{
                "type": "doc_obtain_end",
                "at_quote": "2026年12月18日至 2026年12月24日",
                "at_block_index": 5,
            }],
        }],
    }, default_confidence=0.9)
    assert res.facts
    fact = res.facts[0]
    assert fact["buyer"]["name_raw"] == "湖南省体育彩票管理中心"
    assert fact["budget"]["value"] == "1437500"
    assert fact["budget"]["currency"] == "CNY"
    assert fact["max_price"]["value"] == "1000000"
    lot = fact["lots"][0]
    assert lot["budget"]["value"] == "26500"
    assert lot["document_fee"]["value"] == "0"
    assert lot["bid_bond"]["value"] == "0"
    assert lot["deadlines"][0]["at"]["value"].startswith("2026-12-24")
    # Label-prefixed money quote directly
    ctx2 = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res2 = verify_model_extraction(doc, ctx2, {
        "notice_type": "tender",
        "title_quote": "湖南省体育彩票管理中心服务器采购招标公告",
        "budget_quote": "预算金额（元）：1437500",
        "budget_block_index": 2,
    }, default_confidence=0.9)
    assert res2.facts[0]["budget"]["value"] == "1437500"


def test_phase1_decision_brief_table_pipe_ellipsis_partial_salvage_and_doc_grounding():
    """Phase 1: table | and ellipsis citations, multi-citation partial salvage, doc-wide grounding, fee amounts, strict negatives."""
    doc = Document({
        "snapshot_ref": "snp_" + "q" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市政道路提升工程招标公告"},
            {"index": 1, "kind": "paragraph", "text": "资质要求：投标人须具备市政公用工程注册建造师执业资格，本项目专门面向中小企业采购。"},
            {"index": 2, "kind": "paragraph", "text": "售价（元）：1000，投标保证金（万元）：2"},
            {
                "index": 3,
                "kind": "table",
                "rows": [
                    [{"text": "标段"}, {"text": "预算金额（元）"}, {"text": "备注"}],
                    [{"text": "第一标段市政改造"}, {"text": "4500000"}, {"text": "工期120天"}],
                    [{"text": "第二标段绿化亮化"}, {"text": "1200000"}, {"text": "工期60天"}],
                ],
            },
        ],
    })
    # 1. Table-row pipe + ellipsis citation + partial salvage of 1 bad citation + doc-wide grounding + fee amounts
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res = verify_model_extraction(doc, ctx, {
        "notice_type": "tender",
        "title_quote": "某市政道路提升工程招标公告",
        "lots": [{
            "lot_key": "1",
            "requirements": [{
                "kind": "qualification",
                "text_quote": "投标人须具备市政公用工程注册建造师执业资格",
                "text_block_index": 1,
            }],
            "conditions": {
                "sme_policy_quote": "本项目专门面向中小企业采购",
                "sme_policy_block_index": 1,
            },
        }],
        "decision_brief": {
            "summary": "市政道路工程招标，要求注册建造师并专门面向中小企业，文件售价1000元，保证金2万元。",
            "citations": [
                {"claim": "第一标段改造", "block_index": 3, "row_index": 1, "evidence_quote": "第一标段市政改造 | 4500000 | 工期120天"},
                {"claim": "第二标段", "block_index": 3, "row_index": 2, "evidence_quote": "第二标段……工期60天"},
                {"claim": "坏引用", "block_index": 3, "row_index": 1, "evidence_quote": "不存在的文本"},
            ],
        },
    }, default_confidence=0.9)
    assert res.facts
    assert "decision_brief" in res.facts[0]
    assert "注册建造师" in res.facts[0]["decision_brief"]["summary"]

    # 2. Fabricated qualification STILL REJECTED!
    ctx_bad = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res_bad = verify_model_extraction(doc, ctx_bad, {
        "notice_type": "tender",
        "title_quote": "某市政道路提升工程招标公告",
        "decision_brief": {
            "summary": "市政道路工程招标，须具备医疗器械经营许可证。",
            "citations": [
                {"claim": "第一标段改造", "block_index": 3, "row_index": 1, "evidence_quote": "第一标段市政改造 | 4500000"},
            ],
        },
    }, default_confidence=0.9)
    assert "decision_brief" not in res_bad.facts[0]

    # 3. Single wrong-row_index citation STILL REJECTED (no cross-row fallback)!
    ctx_row = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    res_row = verify_model_extraction(doc, ctx_row, {
        "notice_type": "tender",
        "title_quote": "某市政道路提升工程招标公告",
        "decision_brief": {
            "summary": "某市政道路提升工程招标第一标段改造。",
            "citations": [
                {"claim": "第一标段改造", "block_index": 3, "row_index": 2, "evidence_quote": "第一标段市政改造 | 4500000"},
            ],
        },
    }, default_confidence=0.9)
    assert "decision_brief" not in res_row.facts[0]

    # 4. P1-2a negative: hallucinated prefix/suffix paired with real segment via …… or | MUST be rejected!
    for bad_q in ("编造100万元……工期60天", "编造文本 | 备注", "某市政……备注"):
        ctx_mix = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
        res_mix = verify_model_extraction(doc, ctx_mix, {
            "notice_type": "tender",
            "title_quote": "某市政道路提升工程招标公告",
            "decision_brief": {
                "summary": "某市政道路提升工程招标第二标段。",
                "citations": [
                    {"claim": "第二标段", "block_index": 3, "row_index": 2, "evidence_quote": bad_q},
                ],
            },
        }, default_confidence=0.9)
        assert "decision_brief" not in res_mix.facts[0], f"Expected reject for {bad_q!r}"

    # 5. P1-2b negative: colon-stripped bare money MUST NOT cross-anchor to another block when hint_block is missing or mismatched!
    doc_cross = Document({
        "snapshot_ref": "snp_" + "x" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某设备采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "项目分包参考金额：500000元"},
            {"index": 2, "kind": "paragraph", "text": "投标须知详见附件"},
        ],
    })
    for bad_hb in (None, 2):
        ctx_cb = ExtractionContext(doc_cross, "proc.llm-cleaner@0.8.0")
        res_cb = verify_model_extraction(doc_cross, ctx_cb, {
            "notice_type": "tender",
            "title_quote": "某设备采购招标公告",
            "budget_quote": "预算金额：500000",
            "budget_block_index": bad_hb,
        }, default_confidence=0.9)
        assert "budget" not in res_cb.facts[0], f"Expected no cross-block anchor for hb={bad_hb!r}"


def test_smoke5_long_table_header_unit_and_bidirectional_notice_type_and_award_items_recovery():
    # 1. Long table (>= 12 rows) with 单价(元) at row[0] resolves bare numeric unit prices at row[10] and row[11]
    rows = [
        [{"text": "序号"}, {"text": "标的名称"}, {"text": "数量"}, {"text": "单价(元)"}],
    ]
    for i in range(1, 13):
        rows.append([{"text": str(i)}, {"text": f"耗材{i}"}, {"text": "1"}, {"text": f"{30 + i}.5"}])
    long_doc = Document({
        "snapshot_ref": "snp_" + "a" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某医院维修配件采购项目中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "中标供应商：新疆星科盈风科技有限公司"},
            {"index": 2, "kind": "table", "rows": rows},
        ],
    })
    ctx_long = ExtractionContext(long_doc, "proc.llm-cleaner@0.8.0")
    res_long = verify_model_extraction(long_doc, ctx_long, {
        "is_procurement_notice": True,
        "notice_type": "award",
        "title_quote": "某医院维修配件采购项目中标结果公告",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder_quote": "新疆星科盈风科技有限公司",
                "awarded_items": [
                    {"name_quote": "耗材10", "quantity_quote": "1", "unit_price_quote": "40.5", "unit_price_unit_quote": "元"},
                    {"name_quote": "耗材11", "quantity_quote": "1", "unit_price_quote": "41.5", "unit_price_unit_quote": "元"},
                ],
            }],
        }],
        # Continuation overflow items stranded in contract.items on an award notice (no supplier/amount)
        "contract": {
            "supplier_quote": None,
            "amount_quote": None,
            "items": [
                {"name_quote": "耗材12", "quantity_quote": "1", "unit_price_quote": "42.5", "unit_price_unit_quote": "元"},
                {"name_quote": "耗材10", "quantity_quote": "1", "unit_price_quote": "40.5", "unit_price_unit_quote": "元"},
            ],
        },
    }, default_confidence=0.9)
    ai = res_long.facts[0]["lots"][0]["bid_results"][0]["awarded_items"]
    by_name = {it["name"]["value"]: it for it in ai}
    assert set(by_name) == {"耗材10", "耗材11", "耗材12"}
    assert by_name["耗材10"]["unit_price"]["currency"] == "CNY"
    assert by_name["耗材10"]["unit_price"]["value"] == "40.5"
    assert by_name["耗材11"]["unit_price"]["value"] == "41.5"
    assert by_name["耗材12"]["unit_price"]["value"] == "42.5"
    assert "contract" not in res_long.facts[0]

    # 2. Key-value 10-row table must NOT inherit 万元 header into a 数量 row
    kv_rows = [
        [{"text": "项目预算"}, {"text": "500（万元）"}],
        [{"text": "字段2"}, {"text": "值2"}],
        [{"text": "字段3"}, {"text": "值3"}],
        [{"text": "字段4"}, {"text": "值4"}],
        [{"text": "字段5"}, {"text": "值5"}],
        [{"text": "字段6"}, {"text": "值6"}],
        [{"text": "字段7"}, {"text": "值7"}],
        [{"text": "字段8"}, {"text": "值8"}],
        [{"text": "字段9"}, {"text": "值9"}],
        [{"text": "数量"}, {"text": "10"}],
    ]
    kv_doc = Document({
        "snapshot_ref": "snp_" + "b" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "键值表隔离测试公告"},
            {"index": 1, "kind": "table", "rows": kv_rows},
        ],
    })
    ctx_kv = ExtractionContext(kv_doc, "proc.llm-cleaner@0.8.0")
    res_kv = verify_model_extraction(kv_doc, ctx_kv, {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "键值表隔离测试公告",
        "budget_quote": "10",
    }, default_confidence=0.9)
    assert "budget" not in res_kv.facts[0]

    # 3. 10-row table with 下浮率 header at row[0] rejects bare number at row[9]
    rate_rows = [[{"text": "投标人"}, {"text": "下浮率"}]]
    for i in range(1, 10):
        rate_rows.append([{"text": f"单位{i}"}, {"text": f"{i + 1}.5"}])
    rate_doc = Document({
        "snapshot_ref": "snp_" + "c" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "费率表头回溯测试公告"},
            {"index": 1, "kind": "paragraph", "text": "中标单位：甲建筑工程有限公司"},
            {"index": 2, "kind": "table", "rows": rate_rows},
        ],
    })
    ctx_rate = ExtractionContext(rate_doc, "proc.llm-cleaner@0.8.0")
    res_rate = verify_model_extraction(rate_doc, ctx_rate, {
        "is_procurement_notice": True,
        "notice_type": "award",
        "title_quote": "费率表头回溯测试公告",
        "award_amount_quote": "10.5",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{"stage": "award", "is_winner": True, "bidder_quote": "甲建筑工程有限公司"}],
        }],
    }, default_confidence=0.9)
    assert "award_amount" not in res_rate.facts[0]
    assert any("百分比或费率" in (w.get("message") or "") for w in res_rate.warnings)

    # 4. enrichment_mode bidirectional notice_type: award(empty) -> candidate(3 ranked)
    cand_doc = Document({
        "snapshot_ref": "snp_" + "d" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某工程1标段评标结果公示"},
            {"index": 1, "kind": "paragraph", "text": "第一名：甲勘测设计院有限公司，报价1147000元"},
            {"index": 2, "kind": "paragraph", "text": "第二名：乙工程设计研究总院有限公司，报价1200000元"},
            {"index": 3, "kind": "paragraph", "text": "第三名：丙规划设计有限公司，报价1220000元"},
        ],
    })
    ctx_cand = ExtractionContext(cand_doc, "proc.llm-cleaner@0.8.0")
    res_cand = verify_model_extraction(cand_doc, ctx_cand, {
        "is_procurement_notice": True,
        "notice_type": "candidate",
        "title_quote": "某工程1标段评标结果公示",
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"rank": 1, "stage": "candidate", "is_winner": False, "bidder_quote": "甲勘测设计院有限公司", "price_quote": "1147000元"},
                {"rank": 2, "stage": "candidate", "is_winner": False, "bidder_quote": "乙工程设计研究总院有限公司", "price_quote": "1200000元"},
                {"rank": 3, "stage": "candidate", "is_winner": False, "bidder_quote": "丙规划设计有限公司", "price_quote": "1220000元"},
            ],
        }],
    }, base_fact={"notice_type": "award", "title": {"value": "某工程1标段评标结果公示"}, "lots": [{"lot_key": "1"}]})
    f_cand = res_cand.facts[0]
    assert f_cand["notice_type"] == "candidate"
    assert len(f_cand["lots"][0]["bid_results"]) == 3
    assert all(br["stage"] == "candidate" and "is_winner" not in br for br in f_cand["lots"][0]["bid_results"])

    # 5. enrichment_mode: tender(empty) -> contract(supplier + amount)
    ctr_doc = Document({
        "snapshot_ref": "snp_" + "e" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某空调采购合同公告"},
            {"index": 1, "kind": "paragraph", "text": "供应商：浙江某科技有限公司，合同金额：88000元"},
        ],
    })
    ctx_ctr = ExtractionContext(ctr_doc, "proc.llm-cleaner@0.8.0")
    res_ctr = verify_model_extraction(ctr_doc, ctx_ctr, {
        "is_procurement_notice": True,
        "notice_type": "contract",
        "title_quote": "某空调采购合同公告",
        "contract": {"supplier_quote": "浙江某科技有限公司", "amount_quote": "88000元"},
        "lots": [],
    }, base_fact={"notice_type": "tender", "title": {"value": "某空调采购合同公告"}, "lots": [{"lot_key": "1"}]})
    f_ctr = res_ctr.facts[0]
    assert f_ctr["notice_type"] == "contract"
    assert f_ctr["contract"]["supplier"]["name_raw"] == "浙江某科技有限公司"
    assert f_ctr["contract"]["amount"]["value"] == "88000"

    # 6. Post-verification guard reverts promoted_nt back to base_nt when candidate bidders are hallucinated
    ctx_hal = ExtractionContext(cand_doc, "proc.llm-cleaner@0.8.0")
    res_hal = verify_model_extraction(cand_doc, ctx_hal, {
        "is_procurement_notice": True,
        "notice_type": "candidate",
        "title_quote": "某工程1标段评标结果公示",
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"rank": 1, "stage": "candidate", "is_winner": False, "bidder_quote": "不存在的幻觉公司"},
            ],
        }],
    }, base_fact={"notice_type": "award", "title": {"value": "某工程1标段评标结果公示"}, "lots": [{"lot_key": "1"}]})
    assert res_hal.facts[0]["notice_type"] == "award"


def test_phase3_gate2_money_zerofee_and_decision_brief_fixes():
    # 1. Stray semicolon before currency parens: '238380.0000;（元）'
    doc_semi = Document({
        "snapshot_ref": "snp_" + "f" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某NAS服务器采购成交结果公告"},
            {"index": 1, "kind": "paragraph", "text": "供应商名称：深圳市恒曦伟业信息技术有限公司"},
            {"index": 2, "kind": "paragraph", "text": "中标（成交）金额：238380.0000;（元）"},
        ],
    })
    res_semi = verify_model_extraction(doc_semi, ExtractionContext(doc_semi, "proc.llm-cleaner@0.8.0"), {
        "is_procurement_notice": True,
        "notice_type": "award",
        "title_quote": "某NAS服务器采购成交结果公告",
        "award_amount_quote": "238380.0000;（元）",
        "lots": [{"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder_quote": "深圳市恒曦伟业信息技术有限公司", "price_quote": "238380.0000;（元）"}]}],
    }, default_confidence=0.9)
    assert res_semi.facts[0]["award_amount"]["value"] == "238380"
    assert res_semi.facts[0]["award_amount"]["currency"] == "CNY"

    # 2. Split-block bare-number contract amount: ['2.合同金额（元）：', '15198.00']
    doc_split = Document({
        "snapshot_ref": "snp_" + "g" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某软件采购合同公告"},
            {"index": 1, "kind": "paragraph", "text": "供应商：北京金山办公软件股份有限公司"},
            {"index": 2, "kind": "paragraph", "text": "2.合同金额（元）："},
            {"index": 3, "kind": "paragraph", "text": "15198.00"},
        ],
    })
    res_split = verify_model_extraction(doc_split, ExtractionContext(doc_split, "proc.llm-cleaner@0.8.0"), {
        "is_procurement_notice": True,
        "notice_type": "contract",
        "title_quote": "某软件采购合同公告",
        "contract": {"supplier_quote": "北京金山办公软件股份有限公司", "amount_quote": "15198.00"},
    }, default_confidence=0.9)
    assert res_split.facts[0]["contract"]["amount"]["value"] == "15198"

    # 3. Zero-fee variants: '磋商保证金：无', '本项目不要求缴纳。', and table bare '0' under 售价 header
    doc_fee = Document({
        "snapshot_ref": "snp_" + "h" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某服务磋商公告"},
            {"index": 1, "kind": "paragraph", "text": "磋商保证金：无"},
            {"index": 2, "kind": "paragraph", "text": "本项目不要求缴纳。"},
            {"index": 3, "kind": "table", "rows": [[{"text": "标段"}, {"text": "售价"}], [{"text": "1"}, {"text": "0"}]]},
        ],
    })
    res_fee = verify_model_extraction(doc_fee, ExtractionContext(doc_fee, "proc.llm-cleaner@0.8.0"), {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某服务磋商公告",
        "lots": [
            {"lot_key": "1", "bid_bond_quote": "磋商保证金：无", "document_fee_quote": "0"},
            {"lot_key": "2", "bid_bond_quote": "本项目不要求缴纳。"},
        ],
    }, default_confidence=0.9)
    assert res_fee.facts[0]["lots"][0]["bid_bond"]["value"] == "0"
    assert res_fee.facts[0]["lots"][0]["document_fee"]["value"] == "0"
    assert res_fee.facts[0]["lots"][1]["bid_bond"]["value"] == "0"

    # 4. decision_brief: table bare-number amounts (incl. mixed parens), negated OEM disclaimer, 二级及以上资质 word order
    doc_br = Document({
        "snapshot_ref": "snp_" + "i" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某公路排水改造招标公告"},
            {"index": 1, "kind": "paragraph", "text": "须具备公路机电工程专业承包二级资质及以上。"},
            {"index": 2, "kind": "table", "rows": [
                [{"text": "项目名称"}, {"text": "预算金额(元）"}, {"text": "投标最高限价（元）"}],
                [{"text": "排水改造"}, {"text": "102400"}, {"text": "40028560.92"}],
            ]},
        ],
    })
    res_br_ok = verify_model_extraction(doc_br, ExtractionContext(doc_br, "proc.llm-cleaner@0.8.0"), {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某公路排水改造招标公告",
        "decision_brief": {
            "summary": "某公路排水改造预算102400元，最高限价40028560.92元，投标人须具备二级及以上资质；公告未列明原厂授权要求。",
            "citations": [
                {"claim": "资质", "block_index": 1, "row_index": None, "evidence_quote": "须具备公路机电工程专业承包二级资质及以上。"},
            ],
        },
    }, default_confidence=0.9)
    assert "decision_brief" in res_br_ok.facts[0]

    # Negative: non-negated fabricated 原厂授权 and fabricated amount MUST still be rejected!
    res_br_bad_auth = verify_model_extraction(doc_br, ExtractionContext(doc_br, "proc.llm-cleaner@0.8.0"), {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某公路排水改造招标公告",
        "decision_brief": {
            "summary": "某公路排水改造招标，投标人须提供原厂授权。",
            "citations": [{"claim": "资质", "block_index": 1, "row_index": None, "evidence_quote": "须具备公路机电工程专业承包二级资质及以上。"}],
        },
    }, default_confidence=0.9)
    assert "decision_brief" not in res_br_bad_auth.facts[0]

    res_br_bad_amt = verify_model_extraction(doc_br, ExtractionContext(doc_br, "proc.llm-cleaner@0.8.0"), {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某公路排水改造招标公告",
        "decision_brief": {
            "summary": "某公路排水改造预算999999元，公告未列明原厂授权要求。",
            "citations": [{"claim": "资质", "block_index": 1, "row_index": None, "evidence_quote": "须具备公路机电工程专业承包二级资质及以上。"}],
        },
    }, default_confidence=0.9)
    assert "decision_brief" not in res_br_bad_amt.facts[0]



