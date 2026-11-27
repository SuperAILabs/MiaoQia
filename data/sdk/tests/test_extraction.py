import pytest

from miaoqia.sdk import verify_quote_span, verify_quote_span_lenient
from miaoqia.sdk.document import Document, Span
from miaoqia.sdk.extraction import ExtractionContext

DOC = Document({"snapshot_ref": "snp_" + "1" * 26, "pipeline_version": "doc.html-dev@0.1.0", "media_type": "text_html",
                "blocks": [{"index": 0, "kind": "paragraph", "text": "预算金额：320 万元"}]})


def test_field_carries_provenance_and_registers_evidence():
    ctx = ExtractionContext(DOC, "proc.demo@0.0.1")
    span = DOC.find_labeled(["预算金额"])
    m = ctx.money(span, confidence=0.9)
    assert m["value"] == "3200000" and m["raw"] == "320 万元"
    ev = m["prov"]["evidence_ref"]
    assert m["prov"] == {"evidence_ref": ev, "method": "rule", "confidence": 0.9, "extractor": "proc.demo@0.0.1"}
    ref = ctx.evidence[ev]
    assert ref["locator"] == {"block": 0, "char_start": 5, "char_end": 11}
    assert ref["quote_hash"].startswith("sha256:")


def test_evidence_ids_are_deterministic_and_well_formed():
    a = ExtractionContext(DOC, "x@0.0.1").evidence_ref(DOC.find_labeled(["预算金额"]))
    b = ExtractionContext(DOC, "x@0.0.1").evidence_ref(DOC.find_labeled(["预算金额"]))
    assert a == b and len(a) == 29 and a.startswith("ev_")


def test_span_must_match_source_text():
    ctx = ExtractionContext(DOC, "x@0.0.1")
    with pytest.raises(ValueError):
        ctx.text(Span("400 万元", 0, 5, 11))


def test_unparseable_money_returns_none():
    ctx = ExtractionContext(DOC, "x@0.0.1")
    assert ctx.money(Span("预算", 0, 0, 2)) is None


MULTI_DOC = Document({
    "snapshot_ref": "snp_" + "2" * 26,
    "pipeline_version": "doc.html-dev@0.1.0",
    "media_type": "text_html",
    "blocks": [
        {"index": 0, "kind": "paragraph", "text": "采购人：华东水务（集团）有限公司"},
        {"index": 1, "kind": "paragraph", "text": "开标时间：2026年11月20日 09:30，预算：120 万元，数量：15 台，地区：杭州市"},
        {
            "index": 2,
            "kind": "table",
            "rows": [
                [{"text": "中标单位"}, {"text": "中标金额"}],
                [{"text": "华东水务（集团）有限公司"}, {"text": "118.5 万元"}],
            ],
        },
    ],
})


def test_verify_quote_span_exact_table_and_hint_block():
    # Paragraph match
    p_span = verify_quote_span(MULTI_DOC, "华东水务（集团）有限公司")
    assert p_span is not None
    assert p_span.locator() == {"block": 0, "char_start": 4, "char_end": 16}
    assert MULTI_DOC.quote(p_span.locator()) == "华东水务（集团）有限公司"

    # Disambiguate repeated text using hint_block pointing to table block 2
    t_span = verify_quote_span(MULTI_DOC, "华东水务（集团）有限公司", hint_block=2)
    assert t_span is not None
    assert t_span.locator() == {"block": 2, "row": 1, "col": 0, "char_start": 0, "char_end": 12}
    assert MULTI_DOC.quote(t_span.locator()) == "华东水务（集团）有限公司"

    # Table cell unique match without hint_block
    amt_span = verify_quote_span(MULTI_DOC, "118.5 万元")
    assert amt_span is not None
    assert amt_span.locator() == {"block": 2, "row": 1, "col": 1, "char_start": 0, "char_end": 8}
    assert MULTI_DOC.quote(amt_span.locator()) == "118.5 万元"

    # Wrong hint_block falls back to full scan
    fb_span = verify_quote_span(MULTI_DOC, "118.5 万元", hint_block=0)
    assert fb_span == amt_span


def test_verify_quote_span_rejects_empty_and_paraphrased_quotes():
    assert verify_quote_span(MULTI_DOC, "") is None
    assert verify_quote_span(MULTI_DOC, "   \t\n ") is None
    # Half-width parentheses differ from full-width in document -> must NOT match
    assert verify_quote_span(MULTI_DOC, "华东水务(集团)有限公司") is None
    # Altered digits or removed space -> must NOT match
    assert verify_quote_span(MULTI_DOC, "118.5万元") is None
    assert verify_quote_span(MULTI_DOC, "119.5 万元") is None
    assert verify_quote_span(MULTI_DOC, "完全不存在的文本") is None


def test_extraction_context_model_and_manual_methods():
    ctx = ExtractionContext(
        MULTI_DOC,
        "proc.llm-verified@0.1.0",
        region_resolver=lambda s: "330100" if s == "杭州市" else None,
    )
    t_obj = ctx.text(verify_quote_span(MULTI_DOC, "华东水务（集团）有限公司"), confidence=0.85, method="model")
    m_obj = ctx.money(verify_quote_span(MULTI_DOC, "120 万元"), confidence=0.82, method="model")
    i_obj = ctx.instant(verify_quote_span(MULTI_DOC, "2026年11月20日 09:30"), confidence=0.88, method="model")
    q_obj = ctx.quantity(
        verify_quote_span(MULTI_DOC, "15"),
        verify_quote_span(MULTI_DOC, "台"),
        confidence=0.8,
        method="model",
    )
    o_obj = ctx.org(verify_quote_span(MULTI_DOC, "华东水务（集团）有限公司", hint_block=2), confidence=0.9, method="model")
    r_obj = ctx.region(verify_quote_span(MULTI_DOC, "杭州市"), confidence=0.91, method="manual")

    assert t_obj["prov"]["method"] == "model"
    assert m_obj is not None and m_obj["prov"]["method"] == "model"
    assert i_obj is not None and i_obj["prov"]["method"] == "model"
    assert q_obj is not None and q_obj["prov"]["method"] == "model"
    assert o_obj["prov"]["method"] == "model"
    assert r_obj is not None and r_obj["prov"]["method"] == "manual"

    span = verify_quote_span(MULTI_DOC, "120 万元")
    with pytest.raises(ValueError):
        ctx.text(span, method="llm")
    with pytest.raises(ValueError):
        ctx.money(span, method="llm")
    with pytest.raises(ValueError):
        ctx.instant(span, method="llm")
    with pytest.raises(ValueError):
        ctx.quantity(span, method="llm")
    with pytest.raises(ValueError):
        ctx.org(span, method="llm")
    with pytest.raises(ValueError):
        ctx.region(span, method="llm")
    with pytest.raises(ValueError):
        ctx.prov(span, 0.9, method="llm")


def test_verify_quote_span_lenient_width_case_whitespace():
    # Strictly different width/whitespace/case fails strict verify_quote_span,
    # succeeds via verify_quote_span_lenient, and STILL returns exact verbatim doc text!
    s1 = verify_quote_span_lenient(MULTI_DOC, "华东水务(集团)有限公司", hint_block=0)
    assert s1 is not None and s1.text == "华东水务（集团）有限公司"
    assert MULTI_DOC.quote(s1.locator()) == s1.text

    s2 = verify_quote_span_lenient(MULTI_DOC, "118.5万元", hint_block=2)
    assert s2 is not None and s2.text == "118.5 万元"
    assert MULTI_DOC.quote(s2.locator()) == s2.text

    assert verify_quote_span_lenient(MULTI_DOC, "完全不存在的文本") is None
    assert verify_quote_span_lenient(MULTI_DOC, "   ") is None

    # Multi-codepoint .lower() characters ("\u0130" -> "i\u0307") must keep idx_map aligned cleanly.
    dotted_doc = Document({
        "snapshot_ref": "snp_" + "3" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [{"index": 0, "kind": "paragraph", "text": "型号：A\u0130B-9000（旗舰）"}],
    })
    s3 = verify_quote_span_lenient(dotted_doc, "a\u0130b-9000(旗舰)")
    assert s3 is not None and s3.text == "A\u0130B-9000（旗舰）"
    assert dotted_doc.quote(s3.locator()) == s3.text
