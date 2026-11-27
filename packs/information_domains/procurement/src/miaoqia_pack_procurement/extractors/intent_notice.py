"""采购意向公开 / 招标计划公告解析器。

只依赖规范化文档，不依赖具体站点结构；输出 contracts/schemas/domains/procurement/notice.schema.json 中的领域字段。
多条采购意向表格保留各条目名称，不对多行预算自行累加为公告级总预算。
"""
from __future__ import annotations

from decimal import Decimal
import re

from miaoqia.sdk import Document, ExtractionContext, ExtractionResult
from miaoqia.sdk.document import Span
from miaoqia.sdk.zh import parse_money

from ._common import (
    PLACEHOLDER_TEXT,
    attach_common_metadata,
    clean_org_span,
    extract_title_span,
    signature_date,
)

BUDGET_LABELS = ["预算金额", "采购预算", "项目预算", "预计采购金额", "估算价", "项目估算价"]
_INTENT_INTRO_BUYER = re.compile(
    r"现将\s*([^\s，,。；;：:]{3,60}?)\s*(?:20\d{2}\s*年|本年度)[^，,。；;]{0,24}?(?:政府)?采购意向"
)
_SIGN_OFF_EXCLUDE = re.compile(r"[：:。！？!?]|本次公开|采购意向|仅供参考|具体采购|具体以|为准|如下")
_ORG_SUFFIX_RE = re.compile(
    r"(?:公司|集团|局|委员会|管委会|厅|部|院|医院|卫生院|研究院|设计院|所|事务所|学校|中学|小学|大学|学院|幼儿园|"
    r"中心|办公室|办事处|管理处|管理局|政府|法院|检察院|银行|信用社|联社|联合社|合作社|社|协会|学会|基金会|工会|会|"
    r"支队|大队|队|站|馆|厂|矿|场|镇|乡|街道|指挥部|电视台|报社|出版社)"
    r"(?:[（(][^）)]{1,30}[）)])?$"
)


_EXPLICIT_MONEY_UNIT_RE = re.compile(r"亿元?|万元?|元")
_SUSPECT_UNIT_THRESHOLD_CNY = Decimal("500000000")


class IntentNoticeExtractor:
    id = "proc.intent-notice"
    version = "0.3.0"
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
        attach_common_metadata(doc, ctx, fact, title_span=title_span)
        if "buyer" not in fact:
            if (intent_buyer := self._intent_buyer(doc)) is not None:
                fact["buyer"] = ctx.org(intent_buyer, confidence=0.9)

        if (b_span := doc.find_labeled(BUDGET_LABELS)) is not None:
            if (money := ctx.money(b_span)) is not None:
                fact["budget"] = money

        items, single_row_budget = self._intent_table(doc, ctx)
        if "budget" not in fact and single_row_budget is not None:
            span, unit = single_row_budget
            if (parsed := parse_money(span.text, default_unit=unit)) is not None:
                amount_str, _ = parsed
                # Circuit-break probable 万元/元 header-cell unit confusion (>= 5亿元 without explicit cell unit)
                # BEFORE calling ctx.money(...) so no orphan ev_ entry enters ctx.evidence.
                if (
                    unit in ("万元", "亿元")
                    and not _EXPLICIT_MONEY_UNIT_RE.search(span.text)
                    and Decimal(amount_str) >= _SUSPECT_UNIT_THRESHOLD_CNY
                ):
                    warn = {
                        "code": "SUSPECT_MONEY_UNIT",
                        "field_path": "/budget",
                        "message": (
                            f"表格单元格 {span.text!r} 无显式单位，按表头单位 {unit!r} "
                            f"解析达 {amount_str} 元，疑似万元/元混淆，已跳过写入"
                        ),
                    }
                    fact["quality"] = {"status": "warning", "warnings": [warn]}
                    res.warnings.append(warn)
                elif (money := ctx.money(span, default_unit=unit)) is not None:
                    fact["budget"] = money

        lot: dict = {"lot_key": "1"}
        if items:
            lot["items"] = items
        fact["lots"] = [lot]
        res.facts.append(fact)
        return res

    @staticmethod
    def _intent_buyer(doc: Document) -> Span | None:
        """从财政部财库〔2020〕10号标准导语或落款行提取采购人名称（零 Token 确定性兜底）。"""
        for unit in doc.units():
            if m := _INTENT_INTRO_BUYER.search(unit.text):
                cand = clean_org_span(unit.span(m.start(1), m.end(1)))
                if cand is not None:
                    return cand
        sig = signature_date(doc)
        if sig is not None and sig.block > 0:
            prev = doc.blocks[sig.block - 1]
            if prev["kind"] == "paragraph":
                raw = prev.get("text", "").strip()
                if (
                    3 <= len(raw) <= 64
                    and "\n" not in raw
                    and not _SIGN_OFF_EXCLUDE.search(raw)
                    and _ORG_SUFFIX_RE.search(raw)
                ):
                    cand = clean_org_span(doc.block_span(prev["index"]))
                    if cand is not None:
                        return cand
        return None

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
