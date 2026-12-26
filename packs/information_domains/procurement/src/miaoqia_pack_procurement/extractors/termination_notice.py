"""终止 / 废标 / 流标 / 失败公告解析器。

只依赖规范化文档，不依赖具体站点结构；输出 contracts/schemas/domains/procurement/notice.schema.json 中的领域字段。
按原文标题与终止原因区分 terminated / voided / failed_bid；不将单包终止扩散为未知标包。
"""
from __future__ import annotations

import re

from miaoqia.sdk import Document, ExtractionContext, ExtractionResult
from miaoqia.sdk.document import Span

from ._common import (
    PLACEHOLDER_TEXT,
    attach_common_metadata,
    extract_lot_key_from_title,
    extract_title_span,
    has_strong_body_termination,
)

VOIDED_TITLE = re.compile(r"废标")
FAILED_TITLE = re.compile(r"流标|失败")
FAILED_REASON = re.compile(
    r"不足(?:三|3|法定)|无有效投标|无供应商|投标人不足|响应.{0,12}不足|流标|有效投标.{0,8}不足"
)
VOIDED_REASON = re.compile(r"废标")

REASON_LABELS = [
    "项目终止的原因",
    "项目终止原因",
    "项目终止理由",
    "终止原因",
    "终止理由",
    "项目废标的原因",
    "废标原因",
    "项目废标理由",
    "废标理由",
    "项目流标的原因",
    "流标原因",
    "项目流标理由",
    "流标理由",
    "失败原因",
    "取消原因",
]
REASON_SECTION_HEAD = re.compile(
    r"(?:项目)?(?:终止|废标|流标|废标/流标|失败|取消)(?:的)?(?:原因|理由)"
)
STOP_SECTION = re.compile(
    r"^(?:[二三四五六七八九十]+[、.．]\s*)?(?:其他补充事宜|凡对本次公告|联系|采购人信息|招标人信息|附件)"
)


class TerminationNoticeExtractor:
    id = "proc.termination-notice"
    version = "0.1.4"
    fact_types = ("tendering.notice",)

    def applies(self, doc: Document, source: dict) -> bool:
        if extract_title_span(doc, "termination") is not None:
            return True
        return extract_title_span(doc, "amendment") is not None and has_strong_body_termination(doc) is not None

    def extract(self, doc: Document, ctx: ExtractionContext) -> ExtractionResult:
        res = ExtractionResult()
        title_span = extract_title_span(doc, "termination")
        body_term: tuple[str, Span] | None = None
        if title_span is None and (amd_title := extract_title_span(doc, "amendment")) is not None:
            body_term = has_strong_body_termination(doc)
            if body_term is not None:
                title_span = amd_title
        if title_span is None:
            res.warnings.append({"code": "MISSING_KEY_FIELD", "message": "未识别终止公告标题"})
            return res

        reason_span = self._reason(doc) or (body_term[1] if body_term is not None else None)
        notice_type, ending_type = self._classify_ending(title_span.text, reason_span.text if reason_span else "")
        if body_term is not None and ending_type == "terminated" and body_term[0] in ("failed_bid", "voided"):
            notice_type, ending_type = "failure", body_term[0]
        explicit_lot = extract_lot_key_from_title(title_span.text)
        if explicit_lot is None and reason_span is not None:
            explicit_lot = extract_lot_key_from_title(reason_span.text)
        if explicit_lot is None:
            for b in doc.blocks:
                if b.get("kind") == "table":
                    continue
                b_txt = (b.get("text") or "").strip()
                if b_txt and (found_lot := extract_lot_key_from_title(b_txt)) is not None:
                    # Only promote body lot hints if the body mentions a single unambiguous lot for this termination.
                    if not re.search(r"[、,，和及与]\s*(?:第?\s*[一二三四五六七八九十\d]+\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包)|(?:采购包|合同包|品目包|子包|标段|标包|分包|包)\s*[一二三四五六七八九十\d]+)", b_txt):
                        explicit_lot = found_lot
                        break
        lot_key = explicit_lot or "1"

        ending: dict = {"ending_type": ending_type}
        if explicit_lot is not None:
            ending["lot_keys"] = [explicit_lot]
        if reason_span is not None:
            ending["reason"] = ctx.text(reason_span, confidence=0.9)

        fact: dict = {
            "notice_type": notice_type,
            "title": ctx.text(title_span),
            "lots": [{"lot_key": lot_key}],
            "ending": ending,
        }
        attach_common_metadata(doc, ctx, fact, title_span=title_span)
        res.facts.append(fact)
        return res

    @staticmethod
    def _classify_ending(title_text: str, reason_text: str) -> tuple[str, str]:
        if VOIDED_TITLE.search(title_text):
            return "failure", "voided"
        if FAILED_TITLE.search(title_text):
            return "failure", "failed_bid"
        if reason_text:
            if FAILED_REASON.search(reason_text):
                return "failure", "failed_bid"
            if VOIDED_REASON.search(reason_text):
                return "failure", "voided"
        return "termination", "terminated"

    @staticmethod
    def _reason(doc: Document) -> Span | None:
        labeled = doc.find_labeled(REASON_LABELS)
        if labeled is not None and not PLACEHOLDER_TEXT.fullmatch(labeled.text.strip()):
            return labeled
        in_section = False
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "").strip()
            if not text:
                continue
            if not in_section:
                if REASON_SECTION_HEAD.search(text):
                    in_section = True
                continue
            if STOP_SECTION.match(text):
                break
            if PLACEHOLDER_TEXT.fullmatch(text):
                continue
            span = doc.block_span(b["index"])
            if not span.text:
                continue
            return span
        return None
