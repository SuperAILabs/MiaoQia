"""采购公告 Extract-then-Verify（llm_verified）测试。"""
from functools import partial
from pathlib import Path

import pytest

from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.corpus import _validator
from miaoqia.sdk.validation import validate_extraction as validate_integrity, validate_field_quotes
from miaoqia_pack_procurement.extractors.llm_verified import (
    ModelVerifiedNoticeExtractor,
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
            {"code": "office_supplies", "evidence_quote": "某市人民医院"},  # not in title -> rejected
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
