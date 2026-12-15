"""Milestone C2 regression suite (M1.5): GapDiagnosisClassifier and CompletionStrategyFactory."""
from __future__ import annotations

from dataclasses import dataclass

from miaoqia.sdk import Document
from miaoqia.sdk.testing import html_to_document
from miaoqia_pack_procurement.extractors.llm_verified import (
    CompletionStrategyFactory,
    GapDiagnosis,
    GapDiagnosisClassifier,
    diagnose_notice_gap,
)


@dataclass(frozen=True)
class _Att:
    required: bool
    status: str


def _tender_base_fact(*, with_reqs: bool = True, with_cat: bool = True) -> dict:
    fact = {
        "notice_type": "tender",
        "title": {"value": "某医院设备采购招标公告", "evidence": []},
        "buyer": {"name_raw": "某市人民医院", "evidence": []},
        "budget": {"amount": "1000000", "currency": "CNY", "evidence": []},
        "lots": [
            {
                "lot_key": "1",
                "deadlines": [{"type": "bid_submission", "at": "2026-12-20T09:30:00+08:00"}],
                "requirements": [{"kind": "general", "text_raw": "具有独立法人资格"}] if with_reqs else [],
            }
        ],
    }
    if with_cat:
        fact["procurement_category"] = "goods"
    return fact


def test_gap_diagnosis_all_six_classes_and_strategies():
    # 1. SCANNED_NO_TEXT (PDF with almost no extracted text)
    pdf_doc = Document(
        {
            "doc_id": "doc_pdf",
            "snapshot_ref": "snp_" + "a" * 26,
            "raw": {"media_type": "application/pdf"},
            "blocks": [{"index": 0, "kind": "paragraph", "text": "扫描件"}],
        }
    )
    rep_scan = GapDiagnosisClassifier.classify(pdf_doc, None)
    assert rep_scan.diagnosis == GapDiagnosis.SCANNED_NO_TEXT
    st_scan = CompletionStrategyFactory.for_report(rep_scan)
    assert st_scan.should_invoke_llm is False
    assert st_scan.action == "skip_ocr_required"

    # 2. ATTACHMENT_PENDING (award with pending attachment & no inline result; missing procurement_category stays ATTACHMENT_PENDING)
    att_html = """
    <h1>某大学实验仪器采购中标结果公告</h1>
    <p>采购人：某大学</p>
    <p>中标单位及中标金额详见PDF附件，请自行下载查看。</p>
    """
    att_doc = Document(html_to_document(att_html, "snp_" + "b" * 26))
    att_fact = {
        "notice_type": "award",
        "buyer": {"name_raw": "某大学"},
        "result_details_pending": True,
        "lots": [{"lot_key": "1", "bid_results": []}],
    }
    diag_att = diagnose_notice_gap(att_doc, att_fact, attachments=[_Att(required=True, status="pending")])
    assert diag_att["diagnosis"] == GapDiagnosis.ATTACHMENT_PENDING
    assert diag_att["should_invoke_llm"] is False
    assert diag_att["action"] == "enqueue_attachment_fetch"
    assert diag_att["attachment_pending_count"] == 1

    # 3. CANDIDATE_CONFLICT
    conf_doc = Document(html_to_document("<h1>某医院多包中标公告</h1><p>第一包 中标人甲</p>", "snp_" + "c" * 26))
    diag_conf = diagnose_notice_gap(
        conf_doc,
        _tender_base_fact(),
        base_warnings=[{"code": "TABLE_ROW_LOCALITY_CONFLICT", "message": "row mismatch"}],
    )
    assert diag_conf["diagnosis"] == GapDiagnosis.CANDIDATE_CONFLICT
    assert diag_conf["should_invoke_llm"] is True
    assert diag_conf["action"] == "llm_resolve_conflict"
    assert "TABLE_ROW_LOCALITY_CONFLICT" in diag_conf["conflict_codes"]
    assert len(diag_conf["focus_keywords"]) >= 1

    # 4. RULE_INVARIANT_FAILED (EPC tender has explicit eligibility section missed in base_fact)
    epc_html = """
    <h1>某园区基础设施EPC总承包招标公告</h1>
    <p>招标人：某城市建设集团 预算金额：5000万元 投标截止时间：2026年12月28日</p>
    <p>3. 投标人资格要求：具有市政公用工程施工总承包一级资质和工程设计甲级资质。</p>
    """
    epc_doc = Document(html_to_document(epc_html, "snp_" + "d" * 26))
    diag_rule = diagnose_notice_gap(epc_doc, _tender_base_fact(with_reqs=False))
    assert diag_rule["diagnosis"] == GapDiagnosis.RULE_INVARIANT_FAILED
    assert "lots.requirements" in diag_rule["missing_fields"]
    assert "lots.requirements" in diag_rule["disclosed_cues"]
    assert diag_rule["should_invoke_llm"] is True
    assert diag_rule["action"] == "llm_complete_disclosed"
    assert "资质" in diag_rule["focus_keywords"]

    # 5. FIELD_UNDISCLOSED (missing budget/deadline/requirements, but NO cues in source text -> skip LLM)
    sparse_html = "<h1>某单位年度框架入围结果补充说明</h1><p>现对本项目基本情况进行说明。</p>"
    sparse_doc = Document(html_to_document(sparse_html, "snp_" + "e" * 26))
    sparse_fact = {
        "notice_type": "tender",
        "buyer": {"name_raw": "某单位"},
        "lots": [{"lot_key": "1", "deadlines": [], "requirements": []}],
    }
    diag_undisc = diagnose_notice_gap(sparse_doc, sparse_fact)
    assert diag_undisc["diagnosis"] == GapDiagnosis.FIELD_UNDISCLOSED
    assert diag_undisc["should_invoke_llm"] is False
    assert diag_undisc["action"] == "skip_undisclosed"

    # 6. COMPLETE
    comp_doc = Document(html_to_document("<h1>某医院设备招标公告</h1><p>采购人：某市人民医院</p>", "snp_" + "f" * 26))
    diag_comp = diagnose_notice_gap(comp_doc, _tender_base_fact(with_reqs=True, with_cat=True))
    assert diag_comp["diagnosis"] == GapDiagnosis.COMPLETE
    assert diag_comp["should_invoke_llm"] is False
    assert diag_comp["action"] == "skip_complete"
