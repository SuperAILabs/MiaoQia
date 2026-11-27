"""采购各阶段公告解析器的公共辅助函数（纯规范化文档只读，不依赖站点与基础设施）。"""
from __future__ import annotations

import re

from miaoqia.sdk import Document, ExtractionContext, find_region_span, find_title_region_span
from miaoqia.sdk.document import Span, TextUnit

from .notice_title import FULL_TENDER_TITLE, NOT_TENDER, TENDER_MARK, TitleKind, classify_title_text, primary_title

INVALID_ORG = re.compile(r"详见(?:PDF|pdf)?附件|见(?:PDF|pdf)?附件|^[-—/\\无暂无空]+$")
JUNK_ORG_HEADERS = frozenset({
    "名称", "单位名称", "机构名称", "企业名称", "公司名称",
    "采购人", "采购人名称", "采购单位", "采购单位名称",
    "招标人", "招标人名称", "招标单位", "招标单位名称",
    "发包人", "发包人名称", "建设单位", "建设单位名称", "甲方", "甲方名称",
    "代理机构", "代理机构名称", "采购代理机构", "采购代理机构名称", "招标代理机构",
    "供应商", "供应商名称", "中标人", "中标人名称", "中标单位", "中标单位名称",
    "中标供应商", "中标供应商名称", "成交供应商", "成交供应商名称", "成交人",
    "投标人", "投标人名称", "报价人", "报价人名称", "候选人", "候选人名称",
    "包号", "包件号", "标段", "标段号", "标段名称", "分包号",
    "项目名称", "物资名称", "货物名称", "设备名称", "产品名称", "标的名称", "服务名称",
    "联系地址", "联系方式", "联系人", "地址", "电话", "邮编", "备注", "序号", "合计", "小计",
})
JUNK_ORG_CLAUSE_RE = re.compile(
    r"^\s*(?:[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）)"
    r"|^(?:名\s*称|单\s*位|地\s*址|联\s*系|法定代表|项目编号|中标金额|成交金额)\s*[：:]"
)
MAX_ORG_NAME_BYTES = 1024
PLACEHOLDER_TEXT = re.compile(r"^[-—/\\无暂无空]+$")
DATE_ONLY = re.compile(r"^(?:\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}-\d{1,2}-\d{1,2})$")
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
TITLE_LOT_RE = re.compile(r"第\s*([一二三四五六七八九十\d]+)\s*(?:标段|包件|分包|包)")

PROJECT_CODE_LABELS = [
    "原公告的采购项目编号",
    "原采购项目编号",
    "原项目编号",
    "采购项目编号",
    "项目编号",
    "招标编号",
    "采购编号",
]
BRACKETED_CODE = re.compile(
    r"[（(]\s*(?:采购项目编号|项目编号|招标编号|采购编号)\s*[：:]\s*([A-Za-z0-9][A-Za-z0-9_./-]*)\s*[）)]"
)
PUBLISHED_LABELS = [
    "公告时间",
    "发布时间",
    "发布日期",
    "公示时间",
    "公告日期",
    "公告发布时间",
    "信息时间",
]
BUYER_LABELS = [
    "采购人（甲方）",
    "采购人(甲方)",
    "采购人名称",
    "采购人",
    "采购单位",
    "招标人名称",
    "招标人",
    "招标单位",
    "发包人名称",
    "发包人",
    "甲方名称",
    "甲方",
    "预算单位",
    "公示单位",
]
AGENCY_LABELS = [
    "采购代理机构名称",
    "采购代理机构",
    "招标代理机构名称",
    "招标代理机构",
    "招标组织单位",
    "代理机构名称",
    "代理机构",
]


def valid_code(span: Span | None) -> bool:
    if span is None:
        return False
    cleaned = span.text.strip()
    if not cleaned or PLACEHOLDER_TEXT.fullmatch(cleaned):
        return False
    if "\n" in cleaned or "\r" in cleaned:
        return False
    return len(cleaned) <= 128 and len(cleaned.encode("utf-8")) <= 512


def is_junk_org_name(name: str) -> bool:
    """Return True if an extracted organization string is a placeholder, header label, or glued notice clause."""
    cleaned = name.strip()
    if not cleaned or INVALID_ORG.search(cleaned):
        return True
    if len(cleaned.encode("utf-8")) > MAX_ORG_NAME_BYTES:
        return True
    compact = re.sub(r"[\s：:]+", "", cleaned)
    if compact in JUNK_ORG_HEADERS:
        return True
    if JUNK_ORG_CLAUSE_RE.search(cleaned):
        return True
    if "\n" in cleaned or "\r" in cleaned:
        return True
    if len(cleaned) > 120 and any(p in cleaned for p in ("。", "；", "：")):
        return True
    return False


def clean_org_span(span: Span | None) -> Span | None:
    if span is None:
        return None
    if is_junk_org_name(span.text):
        return None
    return span


def first_non_table_line(doc: Document) -> Span | None:
    """首个非空非表格块的首行 Span（用于无 H1-H3 标题的段落型公告）。"""
    for b in doc.blocks[:3]:
        if b["kind"] == "table":
            continue
        text = b.get("text", "")
        if not text.strip():
            continue
        line = text.split("\n", 1)[0]
        start = len(line) - len(line.lstrip())
        end = len(line.rstrip())
        if end > start:
            return TextUnit(text, b["index"]).span(start, end)
    return None


def extract_title_span(doc: Document, expected_kind: TitleKind) -> Span | None:
    """提取匹配指定阶段的主标题 Span，保证与招标/结果等所有解析器严格互斥。"""
    primary = primary_title(doc)
    if primary is not None:
        return primary.span if primary.kind == expected_kind else None
    # 非标题块文档：若前 5 块存在招标/采购公告标记，或首个块为招标标题，则让位给招标解析器
    if any(TENDER_MARK.match(b.get("text", "")) for b in doc.blocks[:5]):
        return None
    if any(
        FULL_TENDER_TITLE.match(b.get("text", "")) and not NOT_TENDER.search(b.get("text", ""))
        for b in doc.blocks[:5]
    ):
        return None
    head_span = first_non_table_line(doc)
    if head_span is None:
        return None
    if classify_title_text(head_span.text) == expected_kind:
        return head_span
    return None


def extract_lot_key_from_title(title_text: str) -> str | None:
    m = TITLE_LOT_RE.search(title_text)
    if not m:
        return None
    raw = m.group(1)
    if raw in CN_NUM:
        return str(CN_NUM[raw])
    if raw.isdigit():
        return str(int(raw))
    return raw


def extract_project_code(doc: Document) -> Span | None:
    code = doc.find_labeled(PROJECT_CODE_LABELS)
    if valid_code(code):
        return code
    for unit in doc.units():
        if match := BRACKETED_CODE.search(unit.text):
            span = unit.span(*match.span(1))
            if valid_code(span):
                return span
    return None


def section_org(doc: Document, start_pat: str, stop_pat: str) -> Span | None:
    """CCGP “采购人信息 / 代理机构信息” 小节中的 “名 称：X”。"""
    start_re = re.compile(start_pat)
    stop_re = re.compile(stop_pat)
    name_re = re.compile(r"^\s*(?:单位)?名\s*称[：:]\s*(\S.{1,80}?)\s*$")
    in_section = False
    for b in doc.blocks:
        if b["kind"] == "table":
            continue
        text = b.get("text", "")
        if start_re.search(text):
            in_section = True
            continue
        if in_section:
            if m := name_re.match(text):
                cand = clean_org_span(TextUnit(text, b["index"]).span(m.start(1), m.end(1)))
                if cand is not None:
                    return cand
            if stop_re.search(text):
                break
    cell_re = re.compile(rf"(?:{start_pat})\s+(?:单位)?名\s*称[：:]\s*([^\n]+)")
    for u in doc.units():
        if m := cell_re.search(u.text):
            cand = clean_org_span(u.span(m.start(1), m.end(1)))
            if cand is not None:
                return cand
    return None


def extract_buyer(doc: Document) -> Span | None:
    found = clean_org_span(doc.find_labeled(BUYER_LABELS))
    if found is not None:
        return found
    return section_org(doc, r"采购人信息|招标人信息", r"代理机构信息|项目联系方式|联系方法")


def extract_agency(doc: Document) -> Span | None:
    found = clean_org_span(doc.find_labeled(AGENCY_LABELS))
    if found is not None:
        return found
    return section_org(doc, r"(?:采购|招标)?代理机构信息", r"项目联系方式|联系方法|采购人信息|招标人信息")


def signature_date(doc: Document) -> Span | None:
    """落款日期：附件之前最后一个只有日期的段落。"""
    last = None
    for b in doc.blocks:
        text = b.get("text", "")
        if text.startswith("附件"):
            break
        if b["kind"] == "paragraph" and DATE_ONLY.match(text.strip()):
            last = doc.block_span(b["index"])
    return last


def extract_published_at(
    doc: Document,
    ctx: ExtractionContext,
    *,
    extra_labels: list[str] | None = None,
) -> dict | None:
    labels = list(extra_labels or []) + PUBLISHED_LABELS
    publication = doc.find_labeled(labels)
    published = ctx.instant(publication) if publication is not None else None
    if published is None and (sig := signature_date(doc)) is not None:
        published = ctx.instant(sig)
    return published


def attach_common_metadata(
    doc: Document,
    ctx: ExtractionContext,
    fact: dict,
    *,
    extra_published_labels: list[str] | None = None,
    title_span: Span | None = None,
) -> None:
    if (code := extract_project_code(doc)) is not None:
        fact["project_code"] = ctx.text(code)
    buyer_span = extract_buyer(doc)
    if buyer_span is not None:
        fact["buyer"] = ctx.org(buyer_span)
    if (agency_span := extract_agency(doc)) is not None:
        fact["agency"] = ctx.org(agency_span)
    loc_span = find_region_span(doc, buyer_span=buyer_span)
    if loc_span is None and title_span is not None:
        loc_span = find_title_region_span(doc, title_span)
    if loc_span is not None:
        if (loc := ctx.region(loc_span)) is not None:
            fact["location"] = loc
    if (published := extract_published_at(doc, ctx, extra_labels=extra_published_labels)) is not None:
        fact["published_at"] = published
