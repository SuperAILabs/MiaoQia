"""合同公告解析器。

只依赖规范化文档，不依赖具体站点结构；输出 contracts/schemas/domains/procurement/notice.schema.json 中的领域字段。
合同公告契约强制要求 contract.id、contract.supplier 与 contract.amount；任一必需字段缺失或金额不可解析时，
绝不伪造字段，也不登记孤立证据，直接返回空事实与 MISSING_KEY_FIELD 警告。
"""
from __future__ import annotations

import re
from datetime import datetime

from miaoqia.sdk import Document, ExtractionContext, ExtractionResult
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.zh import parse_datetime, parse_money

from ._common import (
    PLACEHOLDER_TEXT,
    attach_common_metadata,
    clean_org_span,
    extract_lot_key_from_title,
    extract_title_span,
    valid_code,
)

SUPPLIER_LABELS = [
    "供应商（乙方）",
    "供应商(乙方)",
    "乙方名称",
    "乙方",
    "中标供应商名称",
    "中标供应商",
    "成交供应商名称",
    "成交供应商",
    "中标人名称",
    "中标人",
    "中标单位名称",
    "中标单位",
    "承包人",
    "承包方",
    "卖方",
    "供应方",
    "供应商名称",
    "供应商",
]
AMOUNT_LABELS = [
    "最高合同金额",
    "合同金额",
    "签约合同价",
    "合同总价",
    "合同价格",
    "合同价款",
    "合同价",
    "中标（成交）金额",
    "中标(成交)金额",
    "中标金额",
    "成交金额",
]
AMOUNT_KV_LABEL = re.compile(
    r"^(?:最高合同金额|合同金额|签约合同价|合同总价|合同价格|合同价款|合同价|中标[（(]成交[)）]金额|中标金额|成交金额)"
    r"(?:[（(](?:最高限额|暂估价|人民币)?(亿元|万元|元)?[)）])?$"
)
SIGNED_AT_LABELS = [
    "合同签订日期",
    "签订日期",
    "签约日期",
    "签署日期",
    "合同签署日期",
]
TERM_START_LABELS = ["履约开始日期", "合同开始日期", "履行开始日期"]
TERM_END_LABELS = ["履约结束日期", "合同结束日期", "履行结束日期"]
CEILING_RE = re.compile(r"最高合同金额|最高金额|最高限额|合同上限|金额上限")
ESTIMATED_RE = re.compile(r"暂估价|暂估金额|预估金额|估算金额|暂定金额")


class ContractNoticeExtractor:
    id = "proc.contract-notice"
    version = "0.1.0"
    fact_types = ("tendering.notice",)

    def applies(self, doc: Document, source: dict) -> bool:
        return extract_title_span(doc, "contract") is not None

    def extract(self, doc: Document, ctx: ExtractionContext) -> ExtractionResult:
        res = ExtractionResult()
        # 必须先校验全部必填项（标题、供应商、可解析合同金额），再向 ctx 登记任何证据，避免留下孤立 ev_ 引用。
        title_span = extract_title_span(doc, "contract")
        if title_span is None:
            res.warnings.append({"code": "MISSING_KEY_FIELD", "message": "未识别合同公告标题"})
            return res

        supplier_span = clean_org_span(doc.find_labeled(SUPPLIER_LABELS))
        if supplier_span is None:
            res.warnings.append({"code": "MISSING_KEY_FIELD", "message": "合同公告缺少供应商，不伪造合同记录"})
            return res

        amount_span, amount_unit = self._find_amount(doc)
        if amount_span is None or parse_money(amount_span.text, default_unit=amount_unit) is None:
            res.warnings.append({"code": "MISSING_KEY_FIELD", "message": "合同公告缺少可解析合同金额，不伪造金额"})
            return res

        money = ctx.money(amount_span, default_unit=amount_unit)
        assert money is not None  # 已前置通过 parse_money 校验

        contract: dict = {
            "id": ctx.new_id("ctr", supplier_span.text, amount_span.text),
            "supplier": ctx.org(supplier_span),
            "amount": money,
        }

        if (code := doc.find_labeled(["合同编号", "合同号"])) is not None and valid_code(code):
            contract["code"] = ctx.text(code)
        if (name := doc.find_labeled(["合同名称"])) is not None and not PLACEHOLDER_TEXT.fullmatch(name.text.strip()):
            contract["name"] = ctx.text(name)

        if (signed_span := doc.find_labeled(SIGNED_AT_LABELS)) is not None:
            if (signed_at := ctx.instant(signed_span)) is not None:
                contract["signed_at"] = signed_at

        self._attach_term_bounds(doc, ctx, contract)

        kind_hit = self._detect_amount_kind(doc, amount_span)
        if kind_hit is not None:
            amount_kind, kind_span = kind_hit
            contract["amount_kind"] = amount_kind
            contract["amount_kind_prov"] = ctx.prov(kind_span, 0.9)

        lot_key = extract_lot_key_from_title(title_span.text) or "1"
        fact: dict = {
            "notice_type": "contract",
            "title": ctx.text(title_span),
            "lots": [{"lot_key": lot_key}],
            "contract": contract,
        }
        attach_common_metadata(
            doc,
            ctx,
            fact,
            extra_published_labels=["合同公告日期", "合同公示日期"],
            title_span=title_span,
        )
        res.facts.append(fact)
        return res

    @staticmethod
    def _find_amount(doc: Document) -> tuple[Span | None, str | None]:
        span = doc.find_labeled(AMOUNT_LABELS)
        if span is not None and parse_money(span.text) is not None:
            return span, None
        for b in doc.blocks:
            if b["kind"] != "table":
                continue
            grid = doc.table_grid(b["index"])
            for r, row in enumerate(grid):
                for c, cell in enumerate(row):
                    if cell is None or cell.row != r or cell.col != c:
                        continue
                    label = re.sub(r"\s+", "", cell.text).rstrip("：:")
                    m = AMOUNT_KV_LABEL.fullmatch(label)
                    if not m:
                        continue
                    c2 = c + 1
                    while c2 < len(row) and row[c2] is not None and (row[c2].row, row[c2].col) == (cell.row, cell.col):
                        c2 += 1
                    if c2 < len(row) and row[c2] is not None:
                        val = row[c2]
                        unit = m.group(1) or (
                            "亿元" if "亿元" in label else ("万元" if "万元" in label else ("元" if "元" in label else None))
                        )
                        if parse_money(val.text, default_unit=unit) is not None:
                            return val, unit
        return span, None

    @staticmethod
    def _attach_term_bounds(doc: Document, ctx: ExtractionContext, contract: dict) -> None:
        start_span = doc.find_labeled(TERM_START_LABELS)
        end_span = doc.find_labeled(TERM_END_LABELS)
        start_parsed = parse_datetime(start_span.text) if start_span is not None else None
        end_parsed = parse_datetime(end_span.text) if end_span is not None else None
        if start_parsed is not None and end_parsed is not None:
            s_dt = datetime.fromisoformat(start_parsed[0].replace("Z", "+00:00"))
            e_dt = datetime.fromisoformat(end_parsed[0].replace("Z", "+00:00"))
            if s_dt > e_dt:
                return
        if start_span is not None and start_parsed is not None:
            if (inst := ctx.instant(start_span)) is not None:
                contract["term_start"] = inst
        if end_span is not None and end_parsed is not None:
            if (inst := ctx.instant(end_span)) is not None:
                contract["term_end"] = inst

    @staticmethod
    def _detect_amount_kind(doc: Document, amount_span: Span) -> tuple[str, Span] | None:
        b = doc.blocks[amount_span.block]
        candidates: list[tuple[str, TextUnit]] = []
        if amount_span.row is not None and amount_span.col is not None:
            val_text = b["rows"][amount_span.row][amount_span.col]["text"]
            candidates.append((val_text, TextUnit(val_text, amount_span.block, amount_span.row, amount_span.col)))
            if amount_span.col > 0:
                grid = doc.table_grid(amount_span.block)
                left = grid[amount_span.row][amount_span.col - 1]
                if left is not None:
                    left_text = b["rows"][left.row][left.col]["text"]
                    candidates.append((left_text, TextUnit(left_text, amount_span.block, left.row, left.col)))
        else:
            text = b.get("text", "")
            candidates.append((text, TextUnit(text, amount_span.block)))
        for text, unit in candidates:
            if m := CEILING_RE.search(text):
                return "ceiling", unit.span(m.start(), m.end())
            if m := ESTIMATED_RE.search(text):
                return "estimated", unit.span(m.start(), m.end())
        return None
