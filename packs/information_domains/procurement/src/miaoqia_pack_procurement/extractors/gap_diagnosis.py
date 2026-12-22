"""Notice gap diagnosis and completion strategy selection for selective LLM cleaning (M1.5)."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Sequence

from miaoqia.sdk import Document

_BUYER_CUES = ("采购人", "招标人", "发包方", "发包人", "业主单位", "建设单位", "采购单位")
_BUYER_SEP_CHARS = frozenset("：: \t\n\r\u3000")
_BUDGET_CUES = ("预算金额", "采购预算", "项目预算", "预算总金额", "最高限价", "最高投标限价", "招标控制价", "控制价", "合同估算价", "工程概算", "概算")
_DEADLINE_CUES = ("投标截止", "响应文件提交截止", "提交投标文件截止", "递交投标文件截止", "开标时间", "获取招标文件", "获取采购文件")
_AWARD_PRICE_CUES = ("中标金额", "成交金额", "中标价", "成交价", "中标（成交）金额", "中标(成交)金额", "中标（成交金额）", "中标(成交金额)", "签约合同价", "中标总价")
_ELIGIBILITY_CUES = ("投标人资格要求", "申请人的资格要求", "申请人资格要求", "特定资格要求", "设计资质", "施工资质", "资质要求", "营业执照")
_CONTRACT_CUES = ("供应商", "成交人", "合同金额", "合同总价")
_CATEGORY_CUES = ("货物", "设备", "仪器", "材料", "工程", "施工", "设计", "监理", "服务", "运维", "物业", "咨询", "软件", "系统集成")
_PENDING_ATT_CUES = (
    "详见附件", "详见PDF附件", "详见pdf附件", "详见等附件", "详见PDF等附件", "详见pdf等附件",
    "具体详见附件", "详见招标文件", "名单详见附件",
)


def _has_buyer_cue(text: str) -> bool:
    for cue in _BUYER_CUES:
        start = 0
        while (idx := text.find(cue, start)) >= 0:
            end = idx + len(cue)
            if end < len(text) and text[end] in _BUYER_SEP_CHARS:
                return True
            start = end
    return False


def _has_any_cue(text: str, cues: tuple[str, ...]) -> bool:
    return any(cue in text for cue in cues)


def _has_pending_attachment_cue(text: str) -> bool:
    if _has_any_cue(text, _PENDING_ATT_CUES):
        return True
    if "详见" in text and "附件" in text:
        pos = 0
        while (i := text.find("详见", pos)) >= 0:
            tail = text[i + 2 : i + 8].lower()
            if tail.startswith(("附件", "等附件", "pdf附件", "pdf等附件")):
                return True
            pos = i + 2
    return False
_CONFLICT_WARNING_CODES = frozenset({"TABLE_ROW_LOCALITY_CONFLICT", "QUANTITY_TOTAL_MISMATCH"})


class GapDiagnosis:
    COMPLETE = "complete"
    SCANNED_NO_TEXT = "scanned_no_text"
    ATTACHMENT_PENDING = "attachment_pending"
    CANDIDATE_CONFLICT = "candidate_conflict"
    RULE_INVARIANT_FAILED = "rule_invariant_failed"
    FIELD_UNDISCLOSED = "field_undisclosed"


@dataclass(frozen=True)
class GapReport:
    diagnosis: str
    missing_fields: tuple[str, ...]
    disclosed_cues: tuple[str, ...]
    conflict_codes: tuple[str, ...]
    attachment_pending_count: int
    total_text_chars: int
    cjk_chars: int


@dataclass(frozen=True)
class CompletionStrategy:
    diagnosis: str
    action: str
    should_invoke_llm: bool
    reason: str
    focus_keywords: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _doc_text_stats(doc: Document) -> tuple[str, int, int]:
    parts: list[str] = []
    for blk in doc.blocks:
        if blk.get("kind") == "table":
            for row in blk.get("rows") or ():
                cells = [str(c.get("text") or "").strip() for c in row if isinstance(c, dict) and str(c.get("text") or "").strip()]
                if cells:
                    parts.append(" ".join(cells))
        else:
            txt = str(blk.get("text") or "").strip()
            if txt:
                parts.append(txt)
    joined = "\n".join(parts)
    compact_len = sum(1 for ch in joined if not ch.isspace())
    cjk_len = sum(1 for ch in joined if "\u4e00" <= ch <= "\u9fff")
    return joined, compact_len, cjk_len


def _has_money(fact: dict) -> bool:
    if isinstance(fact.get("budget"), dict) or isinstance(fact.get("max_price"), dict):
        return True
    for lot in fact.get("lots") or ():
        if isinstance(lot, dict) and (isinstance(lot.get("budget"), dict) or isinstance(lot.get("max_price"), dict)):
            return True
    return False


class GapDiagnosisClassifier:
    """Classify why a notice revision is incomplete before invoking any LLM completion."""

    @staticmethod
    def classify(
        doc: Document,
        base_fact: dict | None = None,
        *,
        base_warnings: Sequence[dict] = (),
        attachments: Sequence[Any] = (),
    ) -> GapReport:
        full_text, total_chars, cjk_chars = _doc_text_stats(doc)
        doc_data = doc.data if isinstance(getattr(doc, "data", None), dict) else {}
        raw_meta = doc_data.get("raw") if isinstance(doc_data.get("raw"), dict) else {}
        media_type = str(raw_meta.get("media_type") or doc_data.get("media_type") or "").lower()
        pending_atts = sum(
            1
            for att in attachments
            if (att.get("status") if isinstance(att, dict) else getattr(att, "status", None)) == "pending"
            and bool(att.get("required") if isinstance(att, dict) else getattr(att, "required", False))
        )

        # Collect conflict warnings from both revision warnings and embedded fact quality warnings.
        raw_warnings: list[dict] = [w for w in base_warnings if isinstance(w, dict)]
        if isinstance(base_fact, dict):
            fq = base_fact.get("quality")
            if isinstance(fq, dict):
                raw_warnings.extend(w for w in (fq.get("warnings") or ()) if isinstance(w, dict))
        conflict_codes = tuple(
            sorted(
                {
                    str(w.get("code"))
                    for w in raw_warnings
                    if isinstance(w.get("code"), str)
                    and (
                        w.get("code") in _CONFLICT_WARNING_CODES
                        or str(w.get("code")).startswith("UNVERIFIED_MODEL_")
                    )
                }
            )
        )

        # 1. Scanned / image-only PDFs or genuinely empty payloads -> never waste tokens on text LLM.
        if (
            total_chars == 0
            or (media_type == "application/pdf" and total_chars < 40)
            or (total_chars < 20 and cjk_chars == 0)
        ):
            return GapReport(
                diagnosis=GapDiagnosis.SCANNED_NO_TEXT,
                missing_fields=("document_text",),
                disclosed_cues=(),
                conflict_codes=conflict_codes,
                attachment_pending_count=pending_atts,
                total_text_chars=total_chars,
                cjk_chars=cjk_chars,
            )

        if conflict_codes:
            return GapReport(
                diagnosis=GapDiagnosis.CANDIDATE_CONFLICT,
                missing_fields=(),
                disclosed_cues=(),
                conflict_codes=conflict_codes,
                attachment_pending_count=pending_atts,
                total_text_chars=total_chars,
                cjk_chars=cjk_chars,
            )

        if base_fact is None:
            cues: list[str] = []
            if _has_buyer_cue(full_text):
                cues.append("buyer")
            for label, cue_tuple in (
                ("budget_or_max_price", _BUDGET_CUES),
                ("lots.bid_results", _AWARD_PRICE_CUES),
                ("deadlines", _DEADLINE_CUES),
                ("lots.requirements", _ELIGIBILITY_CUES),
            ):
                if _has_any_cue(full_text, cue_tuple):
                    cues.append(label)
            return GapReport(
                diagnosis=GapDiagnosis.RULE_INVARIANT_FAILED,
                missing_fields=("base_fact",),
                disclosed_cues=tuple(cues),
                conflict_codes=(),
                attachment_pending_count=pending_atts,
                total_text_chars=total_chars,
                cjk_chars=cjk_chars,
            )

        nt = str(base_fact.get("notice_type") or "")
        lots = [l for l in (base_fact.get("lots") or ()) if isinstance(l, dict)]
        missing: list[str] = []
        disclosed: list[str] = []

        if not (isinstance(base_fact.get("buyer"), dict) and base_fact["buyer"].get("name_raw")):
            missing.append("buyer")
            if _has_buyer_cue(full_text):
                disclosed.append("buyer")

        if nt in ("tender", "intent", "plan", "inquiry", "consultation", "negotiation") and not _has_money(base_fact):
            missing.append("budget_or_max_price")
            if _has_any_cue(full_text, _BUDGET_CUES):
                disclosed.append("budget_or_max_price")

        if nt in ("tender", "amendment", "clarification"):
            has_ddl = any(isinstance(l.get("deadlines"), list) and len(l["deadlines"]) > 0 for l in lots)
            if not has_ddl:
                missing.append("deadlines")
                if _has_any_cue(full_text, _DEADLINE_CUES):
                    disclosed.append("deadlines")

        if nt == "tender":
            has_reqs = any(isinstance(l.get("requirements"), list) and len(l["requirements"]) > 0 for l in lots)
            if not has_reqs:
                missing.append("lots.requirements")
                if _has_any_cue(full_text, _ELIGIBILITY_CUES):
                    disclosed.append("lots.requirements")

        has_br = any(isinstance(l.get("bid_results"), list) and len(l["bid_results"]) > 0 for l in lots)
        if nt in ("award", "candidate"):
            if not has_br:
                missing.append("lots.bid_results")
                if not (_has_pending_attachment_cue(full_text) or base_fact.get("result_details_pending") is True):
                    disclosed.append("lots.bid_results")
            elif nt == "award":
                winners = [
                    br
                    for l in lots
                    for br in (l.get("bid_results") or ())
                    if isinstance(br, dict) and br.get("is_winner") is not False
                ]
                if winners and not any(isinstance(w.get("price"), dict) for w in winners) and not isinstance(base_fact.get("award_amount"), dict):
                    missing.append("bid_results.price")
                    if _has_any_cue(full_text, _AWARD_PRICE_CUES):
                        disclosed.append("bid_results.price")

        if nt == "contract":
            ctr = base_fact.get("contract") if isinstance(base_fact.get("contract"), dict) else {}
            if not (isinstance(ctr.get("supplier"), dict) and isinstance(ctr.get("amount"), dict)):
                missing.append("contract")
                if _has_any_cue(full_text, _CONTRACT_CUES):
                    disclosed.append("contract")

        if not base_fact.get("procurement_category"):
            missing.append("procurement_category")
            if _has_any_cue(full_text, _CATEGORY_CUES):
                disclosed.append("procurement_category")

        is_pending = (
            base_fact.get("result_details_pending") is True
            or pending_atts > 0
            or (nt in ("award", "candidate") and not has_br and _has_pending_attachment_cue(full_text))
        )
        non_att_disclosed = [f for f in disclosed if f not in ("lots.bid_results", "procurement_category")]
        if is_pending and not non_att_disclosed:
            return GapReport(
                diagnosis=GapDiagnosis.ATTACHMENT_PENDING,
                missing_fields=tuple(missing),
                disclosed_cues=tuple(disclosed),
                conflict_codes=(),
                attachment_pending_count=pending_atts,
                total_text_chars=total_chars,
                cjk_chars=cjk_chars,
            )

        if disclosed:
            return GapReport(
                diagnosis=GapDiagnosis.RULE_INVARIANT_FAILED,
                missing_fields=tuple(missing),
                disclosed_cues=tuple(disclosed),
                conflict_codes=(),
                attachment_pending_count=pending_atts,
                total_text_chars=total_chars,
                cjk_chars=cjk_chars,
            )

        if missing:
            return GapReport(
                diagnosis=GapDiagnosis.FIELD_UNDISCLOSED,
                missing_fields=tuple(missing),
                disclosed_cues=(),
                conflict_codes=(),
                attachment_pending_count=pending_atts,
                total_text_chars=total_chars,
                cjk_chars=cjk_chars,
            )

        return GapReport(
            diagnosis=GapDiagnosis.COMPLETE,
            missing_fields=(),
            disclosed_cues=(),
            conflict_codes=(),
            attachment_pending_count=pending_atts,
            total_text_chars=total_chars,
            cjk_chars=cjk_chars,
        )


_FOCUS_KEYWORDS_BY_CUE: dict[str, tuple[str, ...]] = {
    "buyer": ("采购人", "招标人", "发包方", "联系方式"),
    "budget_or_max_price": ("预算", "最高限价", "控制价", "概算"),
    "deadlines": ("截止", "开标", "获取招标文件"),
    "lots.requirements": ("资格", "资质", "项目负责人", "信用"),
    "lots.bid_results": ("中标", "成交", "候选人", "供应商"),
    "bid_results.price": ("中标金额", "成交金额", "中标价", "报价"),
    "contract": ("合同金额", "供应商", "签订日期"),
    "procurement_category": ("采购", "工程", "服务", "货物"),
}


class CompletionStrategyFactory:
    """Map GapReport to a deterministic completion action & prompt-block focus keywords."""

    @staticmethod
    def for_report(report: GapReport) -> CompletionStrategy:
        focus: list[str] = []
        seen_kw: set[str] = set()
        for cue in report.disclosed_cues or report.missing_fields:
            for kw in _FOCUS_KEYWORDS_BY_CUE.get(cue, ()):
                if kw not in seen_kw:
                    seen_kw.add(kw)
                    focus.append(kw)

        if report.diagnosis == GapDiagnosis.SCANNED_NO_TEXT:
            return CompletionStrategy(
                diagnosis=report.diagnosis,
                action="skip_ocr_required",
                should_invoke_llm=False,
                reason="scanned_or_empty_text_no_llm",
            )
        if report.diagnosis == GapDiagnosis.COMPLETE:
            return CompletionStrategy(
                diagnosis=report.diagnosis,
                action="skip_complete",
                should_invoke_llm=False,
                reason="core_fields_complete",
            )
        if report.diagnosis == GapDiagnosis.FIELD_UNDISCLOSED:
            return CompletionStrategy(
                diagnosis=report.diagnosis,
                action="skip_undisclosed",
                should_invoke_llm=False,
                reason="missing_fields_not_disclosed_in_source",
            )
        if report.diagnosis == GapDiagnosis.ATTACHMENT_PENDING:
            return CompletionStrategy(
                diagnosis=report.diagnosis,
                action="enqueue_attachment_fetch",
                should_invoke_llm=False,
                reason="result_details_in_pending_attachment",
            )
        if report.diagnosis == GapDiagnosis.CANDIDATE_CONFLICT:
            return CompletionStrategy(
                diagnosis=report.diagnosis,
                action="llm_resolve_conflict",
                should_invoke_llm=True,
                reason="rule_or_locality_conflict_requires_review",
                focus_keywords=tuple(focus or ("中标", "成交", "金额", "包号", "资质")),
            )
        return CompletionStrategy(
            diagnosis=report.diagnosis,
            action="llm_complete_disclosed",
            should_invoke_llm=True,
            reason="disclosed_fields_missed_by_rule_extractor",
            focus_keywords=tuple(focus),
        )


def diagnose_notice_gap(
    doc: Document,
    base_fact: dict | None = None,
    *,
    base_warnings: Sequence[dict] = (),
    attachments: Sequence[Any] = (),
) -> dict[str, Any]:
    """Classify notice completion gaps and select the optimal completion strategy."""
    report = GapDiagnosisClassifier.classify(
        doc, base_fact, base_warnings=base_warnings, attachments=attachments,
    )
    strategy = CompletionStrategyFactory.for_report(report)
    return {
        "diagnosis": report.diagnosis,
        "action": strategy.action,
        "should_invoke_llm": strategy.should_invoke_llm,
        "reason": strategy.reason,
        "missing_fields": list(report.missing_fields),
        "disclosed_cues": list(report.disclosed_cues),
        "conflict_codes": list(report.conflict_codes),
        "focus_keywords": list(strategy.focus_keywords),
        "attachment_pending_count": report.attachment_pending_count,
        "total_text_chars": report.total_text_chars,
        "cjk_chars": report.cjk_chars,
    }
