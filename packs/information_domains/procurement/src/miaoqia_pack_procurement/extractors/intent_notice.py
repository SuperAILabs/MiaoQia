"""采购意向公开 / 招标计划公告解析器。

只依赖规范化文档，不依赖具体站点结构；输出 contracts/schemas/domains/procurement/notice.schema.json 中的领域字段。
多条采购意向表格保留各条目名称，不对多行预算自行累加为公告级总预算。
"""
from __future__ import annotations

import re

from miaoqia.sdk import Document, ExtractionContext, ExtractionResult
from miaoqia.sdk.document import Span

from ._common import (
    PLACEHOLDER_TEXT,
    attach_common_metadata,
    extract_title_span,
)

BUDGET_LABELS = ["预算金额", "采购预算", "项目预算", "预计采购金额", "估算价", "项目估算价"]


class IntentNoticeExtractor:
    id = "proc.intent-notice"
    version = "0.1.0"
    fact_types = ("tendering.notice",)

    def applies(self, doc: Document, source: dict) -> bool:
        return extract_title_span(doc, "intent") is not None

    def extract(self, doc: Document, ctx: ExtractionContext) -> ExtractionResult:
        res = ExtractionResult()
        title_span = extract_title_span(doc, "intent")
        if title_span is None:
            res.warnings.append({"code": "MISSING_KEY_FIELD", "message": "未识别采购意向标题"})
            return res

        fact: dict = {
            "notice_type": "intent",
            "title": ctx.text(title_span),
        }
        attach_common_metadata(doc, ctx, fact)

        if (b_span := doc.find_labeled(BUDGET_LABELS)) is not None:
            if (money := ctx.money(b_span)) is not None:
                fact["budget"] = money

        items, single_row_budget = self._intent_table(doc, ctx)
        if "budget" not in fact and single_row_budget is not None:
            span, unit = single_row_budget
            if (money := ctx.money(span, default_unit=unit)) is not None:
                fact["budget"] = money

        lot: dict = {"lot_key": "1"}
        if items:
            lot["items"] = items
        fact["lots"] = [lot]
        res.facts.append(fact)
        return res

    @staticmethod
    def _intent_table(
        doc: Document,
        ctx: ExtractionContext,
    ) -> tuple[list[dict], tuple[Span, str | None] | None]:
        for b in doc.blocks:
            if b["kind"] != "table":
                continue
            grid = doc.table_grid(b["index"])
            if len(grid) < 2:
                continue
            header = [re.sub(r"\s+", "", s.text) if s else "" for s in grid[0]]
            name_col = next(
                (i for i, h in enumerate(header) if h in ("采购项目名称", "项目名称", "采购标的", "标的名称")),
                None,
            )
            if name_col is None:
                continue
            budget_col = next((i for i, h in enumerate(header) if "预算金额" in h or "估算" in h), None)
            budget_unit = None
            if budget_col is not None:
                bh = header[budget_col]
                budget_unit = "亿元" if "亿元" in bh else ("万元" if "万元" in bh else ("元" if "元" in bh else None))

            items: list[dict] = []
            row_budgets: list[Span] = []
            for r, row in enumerate(grid[1:], start=1):
                name = row[name_col]
                if name is None or name.row != r or name.col != name_col:
                    continue
                if PLACEHOLDER_TEXT.fullmatch(name.text.strip()) or name.text.strip().startswith("合计"):
                    continue
                items.append({
                    "id": ctx.new_id("itm", "1", str(len(items))),
                    "name": ctx.text(name),
                })
                if budget_col is not None and (bcell := row[budget_col]) is not None:
                    row_budgets.append(bcell)
            if items:
                single_budget = (row_budgets[0], budget_unit) if len(items) == 1 and len(row_budgets) == 1 else None
                return items, single_budget
        return [], None
