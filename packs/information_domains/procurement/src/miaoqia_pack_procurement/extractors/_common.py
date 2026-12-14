"""采购各阶段公告解析器的公共辅助函数（纯规范化文档只读，不依赖站点与基础设施）。"""
from __future__ import annotations

import re

from miaoqia.sdk import (
    Document,
    ExtractionContext,
    find_buyer_region_span,
    find_region_span,
    find_source_area_region_span,
    find_title_region_span,
)
from miaoqia.sdk.canon import (
    MAX_ORG_NAME_BYTES,
    classify_title_subject_categories,
    clean_org_name,
    clean_org_surface,
    has_real_org_suffix,
    is_bare_generic_org_suffix,
    is_blocked_medical_title,
    is_junk_org,
    is_plausible_uscc,
    is_pure_ancillary_title,
    is_pure_guard_notice as is_blocked_security_or_it_title,
    load_bundle,
    normalize_procurement_category,
    normalize_region_code6,
    resolve_region_from_project_code,
    strip_glued_meta_tail,
)
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE
from miaoqia.sdk.zh import UNITS as ZH_UNITS, parse_money, parse_multi_lot_money

from .notice_title import FULL_TENDER_TITLE, NOT_TENDER, TENDER_MARK, TitleKind, classify_title_text, primary_title

SUBJECT_CATEGORY_SCHEME = "miaoqia:procurement-subject"
SUBJECT_CATEGORY_SCHEME_VERSION = "1.0.0"

_ORG_PATTERNS = load_bundle()["orgs"]["patterns"]
_ESEAL_PLACEHOLDER_RE = re.compile(_ORG_PATTERNS["eseal_placeholder_pattern"])
_GLUED_ORG_CLAUSE_RE = re.compile(_ORG_PATTERNS["glued_clause_pattern"])
_GLUED_PHONE_RE = re.compile(_ORG_PATTERNS["glued_phone_pattern"])
_ORG_ENTITY_ANCHOR_RE = re.compile(_ORG_PATTERNS["entity_anchor_pattern"])
UNIT_RATE_SUFFIX_RE = re.compile(
    r"^\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?![A-Za-z0-9\u4e00-\u9fff])",
    re.IGNORECASE,
)
UNIT_RATE_INLINE_RE = re.compile(
    r"(?:亿元|万元|元|[0-9])\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?![A-Za-z0-9\u4e00-\u9fff])",
    re.IGNORECASE,
)
BODY_TERMINATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("terminated", re.compile(r"(?:更正|变更)事项\s*[：:]\s*[^\n]{0,40}?(?:终止|废标|流标|作废)|(?:^|\n)\s*[一二三四五六七八九十\d]+[、.．]\s*项目(?:终止|废标|流标)的原因")),
    ("failed_bid", re.compile(r"(?<!如)(?<!若)有效投标人不足\s*(?:三|3|法定)[^。\n]{0,20}(?:流标|废标|终止)")),
    ("voided", re.compile(r"(?:做|作)废标处理")),
    ("terminated", re.compile(r"(?<![如若将拟可能])本项目(?:现|已)?(?:研究)?(?:决定)?(?:终止|流标|作废|做?废标处理)")),
)
PLACEHOLDER_TEXT = re.compile(r"^[-—/\\无暂无空]+$")
DATE_ONLY = re.compile(r"^(?:\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}-\d{1,2}-\d{1,2})$")
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
TITLE_LOT_RE = re.compile(
    r"(?:第\s*([一二三四五六七八九十\d]+)\s*(?:标段|标包|包件|分包|标项|包)"
    r"|(?<![一二三四五六七八九十0-9A-Za-z总承打_-])([一二三四五六七八九十0-9]+)\s*(?:标段|标包|包(?![装括含退换修服务期]))"
    r"|[（(]\s*([一二三四五六七八九十0-9]+)\s*(?:标段?|包)\s*[）)])"
)

PROJECT_CODE_LABELS = [
    "原公告的采购项目编号",
    "原采购项目编号",
    "原项目编号",
    "采购项目编号",
    "项目编号",
    "招标编号",
    "采购编号",
    "交易编号",
    "工程编号",
    "标段编号",
]
BRACKETED_CODE = re.compile(
    r"[（(]\s*(?:采购项目编号|项目编号|招标编号|采购编号|工程编号|交易编号)\s*[：:]\s*([A-Za-z0-9][A-Za-z0-9_./-]*)\s*[）)]"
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
    "建设单位名称",
    "建设单位",
    "甲方名称",
    "甲方",
    "预算单位",
    "公示单位",
    "项目业主",
    "业主单位",
    "招标人（项目业主）",
    "招标人(项目业主)",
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


_HEADER_CODE_NOISE_RE = re.compile(
    r"^(?:项目名称|采购项目名称|招标项目名称|采购名称|标段名称|包件名称|项目编号|采购编号|招标编号|招标人|采购人|采购单位|招标单位|代理机构|序号|预算金额|最高限价|中标价|成交价|报价|金额|规格|数量|单位|备注)$"
)


def valid_code(span: Span | None) -> bool:
    if span is None:
        return False
    cleaned = span.text.strip()
    if not cleaned or PLACEHOLDER_TEXT.fullmatch(cleaned) or _HEADER_CODE_NOISE_RE.fullmatch(re.sub(r"\s+", "", cleaned)):
        return False
    if "\n" in cleaned or "\r" in cleaned:
        return False
    if not re.search(r"[A-Za-z0-9]", cleaned):
        return False
    return len(cleaned) <= 128 and len(cleaned.encode("utf-8")) <= 512


_JUNK_LOT_NAME_PREFIX_RE = re.compile(r"^[□■☑✓√¨£￡]")
_JUNK_LOT_NAME_CLAUSE_RE = re.compile(
    r"^(?:允许进口|不允许进口|不接受进口|接受进口|是否允许进口|专门面向|非专门面向|是否专门面向|中标(?:人|供应商)|成交供应商|投标人)"
    r"|(?:严格按合同约定|按招标文件要求|响应招标文件|详见(?:招标|采购|磋商|谈判)?文件|详见附件|未提供不分包声明)"
)


def sanitize_lot_name(raw: str | None) -> str | None:
    """Filter out checkbox policy lines and contract-fulfillment clauses leaked as lot names."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or PLACEHOLDER_TEXT.fullmatch(s):
        return None
    if _JUNK_LOT_NAME_PREFIX_RE.match(s) or _JUNK_LOT_NAME_CLAUSE_RE.search(s):
        return None
    return s


def is_junk_org_name(name: str) -> bool:
    """Return True if an extracted organization string is a placeholder, header label, bare suffix, or glued clause."""
    if not isinstance(name, str) or not name.strip():
        return True
    return is_junk_org(name) or is_bare_generic_org_suffix(name)


BUYER_HEADER_NOISE = frozenset({
    "合同签订时间", "合同签署时间", "签订时间", "签约时间",
    "合同金额", "履约期限", "合同名称", "项目名称", "业绩名称",
    "人员类别", "主要人员", "招标人名称", "采购人名称",
})
_HORIZONTAL_TABLE_HEADER_RE = re.compile(
    r"^(?:序号|项目名称|招标人|采购人|合同签订时间|合同签署时间|签订时间|签约时间|合同金额|履约期限|合同名称|业绩名称|人员类别|开工日期|竣工日期|中标价|投标报价|报价|名称)$"
)
_CELL_META_LINE_RE = re.compile(
    r"^\s*(?:(?:统一社会)?信用代码|法定代表人|项目负责人|项目经理|联系人|联系?电话|手机|地址|邮编|邮箱|账号|开户行|投标报价|中标价|报价|金额|工期|质量)\s*[：:]"
)
_CONSORTIUM_LINE_PREFIX_RE = re.compile(
    r"^\s*(?:\d+[、.．]\s*|[（(【\[]\s*(?:主|成|牵|主办|牵头|成员)\s*[）)】\]]\s*[：:]?\s*|[（(]?\s*(?:联合体\s*(?:牵头人|牵头单位|牵头供应商|牵头投标人|主办方|主标人|成员(?:单位|方)?[一二三四五六七八九十\d]*)|牵头人|牵头单位|牵头供应商|牵头投标人|主办方|主标人|中标供应商|成交供应商|成员(?:单位|方)?[一二三四五六七八九十\d]*)\s*(?:（[^）]{1,12}）|\([^)]{1,12}\))?\s*(?:名称)?\s*[：:]\s*)"
)
_CONSORTIUM_LINE_SUFFIX_RE = re.compile(
    r"\s*(?:[（(]\s*(?:联合体)?(?:牵头人|牵头单位|主办方|成员(?:单位|方)?[一二三四五六七八九十\d]*)\s*[）)]|[（(【\[]\s*(?:主|成|牵|主办|牵头|成员)\s*[）)】\]]|组成的(?:联合体)?)\s*$"
)
_INLINE_CONSORTIUM_ROLE_SPLIT_RE = re.compile(
    r"(?:[、，,\s]+)(?=(?:(?:联合体\s*)?(?:牵头人|牵头单位|牵头供应商|牵头投标人|主办方|主标人|成员(?:单位|方)?[一二三四五六七八九十\d]*)\s*(?:[（(][^）)]{1,12}[）)])?\s*(?:名称)?\s*[：:]|[（(【\[]\s*(?:主|成|牵|主办|牵头|成员)\s*[）)】\]]))"
)


def is_buyer_header_noise(name: str) -> bool:
    return re.sub(r"\s+", "", name).rstrip("：:") in BUYER_HEADER_NOISE or is_junk_org_name(name)


def iter_labeled(
    doc: Document,
    labels: list[str],
    *,
    skip_horizontal_table_headers: bool = False,
    unwrap_org: bool = False,
):
    """Yield candidate labeled Span objects in document order (inline -> KV tables -> block pairs)."""
    alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
    sep = r"\s*[：:]\s*"
    inline = re.compile(rf"(?:^|[\s　，,；;。）)】\].、0-9\u2460-\u2473])(?:{alt}){sep}")
    for u in doc.units():
        for m in inline.finditer(u.text):
            start = m.end()
            end = len(u.text)
            nxt = re.search(r"[\s　，,；;。]\s*[一-龥（）()A-Za-z]{2,12}" + sep, u.text[start:])
            if nxt:
                end = start + nxt.start()
            nl = u.text.find("\n", start)
            if 0 <= nl < end:
                extend_nl = False
                if unwrap_org:
                    nl2 = u.text.find("\n", nl + 1)
                    line2_end = min(end, nl2) if nl2 >= 0 else end
                    l1 = u.text[start:nl].strip()
                    l2 = u.text[nl + 1 : line2_end].strip()
                    if (
                        l1
                        and l2
                        and len(l1) <= 40
                        and len(l2) <= 40
                        and not has_real_org_suffix(l1)
                        and not re.search(r"[。；;！？：:]", l1 + l2)
                        and not re.search(r"(?:联合体|牵头|成员|联系人|电话|地址|信用代码|报价|金额|标段)", l2)
                        and has_real_org_suffix(l1 + l2)
                        and len(l1 + l2) <= 64
                    ):
                        end = line2_end
                        extend_nl = True
                if not extend_nl:
                    end = nl
            while start < end and u.text[start] in " \t　":
                start += 1
            while end > start and u.text[end - 1] in " \t　。；;，,":
                end -= 1
            if end > start:
                yield u.span(start, end)
    exact = re.compile(rf"^\s*(?:{alt})\s*[：:]?\s*$")
    exact_colon = re.compile(rf"^\s*(?:{alt})\s*[：:]\s*$")
    for b in doc.blocks:
        if b["kind"] != "table":
            continue
        grid = doc.table_grid(b["index"])
        for r, row in enumerate(grid):
            row_header_hits = (
                sum(
                    1
                    for cell in row
                    if cell is not None and _HORIZONTAL_TABLE_HEADER_RE.match(re.sub(r"\s+", "", cell.text))
                )
                if skip_horizontal_table_headers and r == 0 and len(row) >= 3
                else 0
            )
            for c, cell in enumerate(row):
                if cell is None or cell.col != c or not exact.match(re.sub(r"[\s\u3000]+", "", cell.text)):
                    continue
                c2 = c + 1
                while c2 < len(row) and row[c2] is not None and (row[c2].row, row[c2].col) == (cell.row, cell.col):
                    c2 += 1
                if c2 < len(row) and row[c2] is not None:
                    adj_clean = re.sub(r"\s+", "", row[c2].text)
                    if skip_horizontal_table_headers and r == 0 and len(row) >= 3 and (
                        row_header_hits >= 2 or _HORIZONTAL_TABLE_HEADER_RE.match(adj_clean)
                    ):
                        continue
                    yield row[c2]
    for idx in range(len(doc.blocks) - 1):
        cur = doc.blocks[idx]
        nxt_b = doc.blocks[idx + 1]
        if cur["kind"] == "table" or nxt_b["kind"] == "table":
            continue
        if not exact_colon.match(re.sub(r"[\s\u3000]+", "", cur.get("text", ""))):
            continue
        cand = doc.block_span(nxt_b["index"])
        if not cand.text or "\n" in cand.text:
            continue
        if re.match(r"^\s*[一-龥（）()A-Za-z]{2,12}\s*[：:]\s*$", cand.text):
            continue
        yield cand


UNIT_RATE_PREFIX_RE = re.compile(r"(?:单价|费率|下浮率|折扣率)\s*(?:[：:]|(?:人民币|￥|¥)?\s*[0-9])")
EXPLICIT_TOTAL_PRICE_LABEL_RE = re.compile(
    r"(?:总价|合计|总报价|中标总价|成交总价)\s*[：:]\s*([^\n，,；;]+)"
)


def is_implausible_service_budget(money_obj: dict | None, title: str, max_price_obj: dict | None = None) -> bool:
    """Reject >= 500M CNY parent project total investments attached to pure supervision/consulting/design budgets."""
    if not isinstance(money_obj, dict) or money_obj.get("currency") != "CNY":
        return False
    if not is_pure_ancillary_title(title or ""):
        return False
    try:
        from decimal import Decimal
        bval = Decimal(str(money_obj["value"]))
        if bval < Decimal("500000000"):
            return False
        if isinstance(max_price_obj, dict) and max_price_obj.get("currency") == "CNY":
            mp = Decimal(str(max_price_obj["value"]))
            if mp > 0 and bval <= mp * Decimal("5"):
                return False
        return True
    except Exception:
        return False


def is_unit_rate_price(text: str, end_pos: int | None = None, *, header: str = "") -> bool:
    """Return True if a money span or its header denotes a unit rate (e.g. 6元/KWh, 单价：192.00元)."""
    if header and ("单价" in header or "元/" in header):
        return True
    has_explicit_total = bool(EXPLICIT_TOTAL_PRICE_LABEL_RE.search(text))
    if UNIT_RATE_PREFIX_RE.search(text) and not has_explicit_total:
        return True
    if end_pos is not None and 0 <= end_pos <= len(text):
        if UNIT_RATE_SUFFIX_RE.match(text[end_pos:]):
            return True
    return False if has_explicit_total else bool(UNIT_RATE_INLINE_RE.search(text))


def has_strong_body_termination(doc: Document) -> tuple[str, Span] | None:
    """Detect unambiguous termination/void/failed-bid declarations in amendment-titled notices."""
    for b in doc.blocks:
        if b["kind"] == "table":
            continue
        text = b.get("text", "")
        if text.lstrip().startswith(("历史附件", "附件")):
            break
        unit = TextUnit(text, b["index"])
        for offset_base, line in _iter_lines_with_offsets(text):
            stripped = line.strip()
            if not stripped:
                continue
            for ending_kind, pat in BODY_TERMINATION_PATTERNS:
                if m := pat.search(line):
                    start = offset_base + m.start()
                    end = offset_base + m.end()
                    return ending_kind, unit.span(start, end)
    return None


def _iter_lines_with_offsets(text: str):
    offset = 0
    for raw in text.splitlines(keepends=True):
        yield offset, raw.rstrip("\r\n")
        offset += len(raw)



def strip_glued_org_tail(text: str) -> str:
    return clean_org_surface(text, normalize_inner_spaces=False)


def clean_org_span(span: Span | None) -> Span | None:
    if span is None:
        return None
    raw = span.text
    lead_ws = len(raw) - len(raw.lstrip())
    work = raw.lstrip()
    for _ in range(4):
        changed = False
        if (m := _ESEAL_PLACEHOLDER_RE.match(work)):
            lead_ws += m.end()
            work = work[m.end() :]
            extra_ws = len(work) - len(work.lstrip())
            lead_ws += extra_ws
            work = work.lstrip()
            changed = True
        if (
            (work.startswith("<") and work.rstrip().endswith(">"))
            or (work.startswith("＜") and work.rstrip().endswith("＞"))
            or (work.startswith("【") and work.rstrip().endswith("】") and "】" not in work[1:].rstrip()[:-1])
            or (work.startswith("[") and work.rstrip().endswith("]") and "]" not in work[1:].rstrip()[:-1])
        ):
            lead_ws += 1
            work = work[1:].rstrip()[:-1]
            extra_ws = len(work) - len(work.lstrip())
            lead_ws += extra_ws
            work = work.lstrip()
            changed = True
        if not changed:
            break
    trimmed = strip_glued_org_tail(work)
    if not trimmed or is_junk_org_name(trimmed):
        return None
    if trimmed != raw and span.block_end is None and raw[lead_ws:].startswith(trimmed):
        return Span(
            text=trimmed,
            block=span.block,
            char_start=span.char_start + lead_ws,
            char_end=span.char_start + lead_ws + len(trimmed),
            row=span.row,
            col=span.col,
        )
    return span


def _trim_outer_symmetric_brackets(text: str, s: int, e: int) -> tuple[int, int]:
    """Strip symmetric outer 【...】 or [...] offsets cleanly while keeping verbatim indices."""
    while e - s >= 4:
        o, c = text[s], text[e - 1]
        if (o, c) not in (("【", "】"), ("[", "]")):
            break
        depth = 0
        close_idx = -1
        for idx in range(s, e):
            if text[idx] == o:
                depth += 1
            elif text[idx] == c:
                depth -= 1
                if depth == 0:
                    close_idx = idx
                    break
        if close_idx != e - 1:
            break
        ns, ne = s + 1, e - 1
        while ns < ne and text[ns] in " \t\u3000":
            ns += 1
        while ne > ns and text[ne - 1] in " \t\u3000":
            ne -= 1
        if ne - ns < 2:
            break
        s, e = ns, ne
    return s, e


def clean_org_spans_from_cell(span: Span | None, *, max_bytes: int = MAX_ORG_NAME_BYTES) -> list[Span]:
    """Extract one or more verbatim org Spans from a table cell, handling wrapped tokens and consortiums safely."""
    if span is None:
        return []
    raw = span.text

    def _collect_segments(line: str, line_offset: int, out: list[Span], seen: set[str]) -> None:
        if not line.strip() or _CELL_META_LINE_RE.match(line):
            return
        seg_ranges: list[tuple[int, int]] = []
        for sem_m in re.finditer(r"[^；;]+", line):
            pos = sem_m.start()
            sem_end = sem_m.end()
            for role_m in _INLINE_CONSORTIUM_ROLE_SPLIT_RE.finditer(line, pos, sem_end):
                if role_m.start() > pos:
                    seg_ranges.append((pos, role_m.start()))
                pos = role_m.end()
            if pos < sem_end:
                seg_ranges.append((pos, sem_end))
        if not seg_ranges:
            seg_ranges = [(0, len(line))]
        for seg_s, seg_e in seg_ranges:
            sub_start, sub_end = seg_s, seg_e
            while sub_start < sub_end and line[sub_start] in " \t\u3000":
                sub_start += 1
            while sub_end > sub_start and line[sub_end - 1] in " \t\u3000；;，,":
                sub_end -= 1
            if sub_end <= sub_start:
                continue
            sub_start, sub_end = _trim_outer_symmetric_brackets(line, sub_start, sub_end)
            seg_slice = line[sub_start:sub_end]
            if (pm := _CONSORTIUM_LINE_PREFIX_RE.match(seg_slice)):
                sub_start += pm.end()
            seg_slice = line[sub_start:sub_end]
            if (sm := _CONSORTIUM_LINE_SUFFIX_RE.search(seg_slice)):
                sub_end = sub_start + sm.start()
            while sub_start < sub_end and line[sub_start] in " \t\u3000":
                sub_start += 1
            while sub_end > sub_start and line[sub_end - 1] in " \t\u3000；;，,":
                sub_end -= 1
            sub_start, sub_end = _trim_outer_symmetric_brackets(line, sub_start, sub_end)
            if sub_end > sub_start:
                sub_span = Span(
                    text=raw[line_offset + sub_start : line_offset + sub_end],
                    block=span.block,
                    char_start=span.char_start + line_offset + sub_start,
                    char_end=span.char_start + line_offset + sub_end,
                    row=span.row,
                    col=span.col,
                )
                cleaned = clean_org_span(sub_span)
                if (
                    cleaned is not None
                    and not is_buyer_header_noise(cleaned.text)
                    and len(cleaned.text.strip().encode("utf-8")) <= max_bytes
                ):
                    key = (clean_org_name(cleaned.text) or cleaned.text.strip()).lower()
                    if key not in seen:
                        seen.add(key)
                        out.append(cleaned)

    if "\n" not in raw and "\r" not in raw:
        if ("；" in raw or ";" in raw or _INLINE_CONSORTIUM_ROLE_SPLIT_RE.search(raw)) and span.block_end is None:
            multi: list[Span] = []
            _collect_segments(raw, 0, multi, set())
            if len(multi) >= 2:
                return multi
        if not _CONSORTIUM_LINE_PREFIX_RE.match(raw):
            single = clean_org_span(span)
            if single is not None and not is_buyer_header_noise(single.text) and len(single.text.strip().encode("utf-8")) <= max_bytes:
                return [single]
            return []
        if span.block_end is not None:
            return []
        out_single: list[Span] = []
        _collect_segments(raw, 0, out_single, set())
        return out_single

    if span.block_end is not None:
        return []

    # Mid-token wrapped single organization cell (e.g. "北京蓝波今朝科技\n有限公司"):
    # keep verbatim multiline span intact so validate_field_quotes matches doc.quote(loc).
    t_start = len(raw) - len(raw.lstrip())
    t_end = len(raw.rstrip())
    if t_end > t_start:
        trimmed_span = Span(
            text=raw[t_start:t_end],
            block=span.block,
            char_start=span.char_start + t_start,
            char_end=span.char_start + t_end,
            row=span.row,
            col=span.col,
        )
        if (
            not _CONSORTIUM_LINE_PREFIX_RE.match(trimmed_span.text)
            and clean_org_name(trimmed_span.text)
            and not is_buyer_header_noise(trimmed_span.text)
            and len(trimmed_span.text.encode("utf-8")) <= max_bytes
        ):
            return [trimmed_span]

    out: list[Span] = []
    seen: set[str] = set()
    offset = 0
    for raw_line in raw.splitlines(keepends=True):
        line_len = len(raw_line)
        line = raw_line.rstrip("\r\n")
        _collect_segments(line, offset, out, seen)
        offset += line_len
    return out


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
    if am := ALPHANUM_LOT_CODE_RE.search(title_text or ""):
        return am.group(1)
    m = TITLE_LOT_RE.search(title_text)
    if not m:
        return None
    raw = next((g for g in m.groups() if g), None)
    if not raw:
        return None
    if raw in CN_NUM:
        return str(CN_NUM[raw])
    if raw.isdigit():
        return str(int(raw))
    return raw


_TRAILING_TITLE_BRACKET_CODE_RE = re.compile(r"\[([A-Z]\d{15,25})\]\s*$")


def extract_title_bracket_project_code(doc: Document) -> Span | None:
    for b in doc.blocks[:2]:
        if b["kind"] == "table":
            continue
        btext = b.get("text", "")
        if m := _TRAILING_TITLE_BRACKET_CODE_RE.search(btext):
            span = TextUnit(btext, b["index"]).span(m.start(1), m.end(1))
            if valid_code(span):
                return span
    return None


def extract_project_code(doc: Document) -> Span | None:
    code = doc.find_labeled(PROJECT_CODE_LABELS, skip_horizontal_table_headers=True)
    if valid_code(code):
        return code
    for unit in doc.units():
        if match := BRACKETED_CODE.search(unit.text):
            span = unit.span(*match.span(1))
            if valid_code(span):
                return span
    return extract_title_bracket_project_code(doc)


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


_BUYER_HEADING_RE = re.compile(r"^\s*[一二三四五六七八九十]+[、.．]\s*(?:采购单位|采购人|招标人|建设单位)\s*$")


def _extract_heading_next_line_buyer(doc: Document) -> Span | None:
    """提取“一、采购单位\\nXXX公司”形态（同块换行或相邻段落）的采购主体。"""
    for idx, b in enumerate(doc.blocks):
        if b["kind"] == "table":
            continue
        text = b.get("text", "")
        if "\n" in text:
            lines_with_off = list(_iter_lines_with_offsets(text))
            for li, (off, line) in enumerate(lines_with_off):
                if _BUYER_HEADING_RE.match(line) and li + 1 < len(lines_with_off):
                    n_off, n_line = lines_with_off[li + 1]
                    stripped = n_line.strip()
                    if stripped and not re.match(r"^\s*[一二三四五六七八九十]+[、.．]", stripped) and not stripped.endswith(("：", ":")):
                        ls = len(n_line) - len(n_line.lstrip())
                        le = len(n_line.rstrip())
                        cand = clean_org_span(TextUnit(text, b["index"]).span(n_off + ls, n_off + le))
                        if cand is not None and not is_buyer_header_noise(cand.text) and len(cand.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                            return cand
        elif _BUYER_HEADING_RE.match(text) and idx + 1 < len(doc.blocks):
            nxt_b = doc.blocks[idx + 1]
            if nxt_b["kind"] != "table":
                ntext = nxt_b.get("text", "")
                if "\n" not in ntext and ntext.strip() and not ntext.strip().endswith(("：", ":")):
                    cand = clean_org_span(doc.block_span(nxt_b["index"]))
                    if cand is not None and not is_buyer_header_noise(cand.text) and len(cand.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                        return cand
    return None


def extract_buyer(doc: Document) -> Span | None:
    weak_fallback: Span | None = None
    for raw_cand in iter_labeled(doc, BUYER_LABELS, skip_horizontal_table_headers=True, unwrap_org=True):
        found = clean_org_span(raw_cand)
        if found is not None and not is_buyer_header_noise(found.text) and len(found.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES:
            if has_real_org_suffix(found.text):
                return found
            if weak_fallback is None:
                weak_fallback = found
    sec = section_org(doc, r"采购人信息|招标人信息|采购单位信息|招标单位信息|集中采购(?:实施)?机构信息", r"代理机构信息|项目联系方式|联系方法")
    if sec is not None and not is_buyer_header_noise(sec.text):
        if has_real_org_suffix(sec.text):
            return sec
        if weak_fallback is None:
            weak_fallback = sec
    if (hdr_buyer := _extract_heading_next_line_buyer(doc)) is not None:
        if has_real_org_suffix(hdr_buyer.text):
            return hdr_buyer
        if weak_fallback is None:
            weak_fallback = hdr_buyer
    narr = extract_narrative_buyer(doc)
    if narr is not None and (has_real_org_suffix(narr.text) or weak_fallback is None):
        return narr
    for raw_cand in iter_labeled(doc, ["需求单位"], skip_horizontal_table_headers=True, unwrap_org=True):
        found = clean_org_span(raw_cand)
        if found is not None and not is_buyer_header_noise(found.text) and len(found.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES:
            if has_real_org_suffix(found.text):
                return found
            if weak_fallback is None:
                weak_fallback = found
    return weak_fallback


_NARRATIVE_BUYER_RE = re.compile(
    r"(?:本(?:次|招标|采购)?项目(?:的)?)?(?:招标人|采购人|发包人|项目业主|项目法人)"
    r"(?:[（(](?:项目业主|建设单位|业主|甲方|发包人|采购单位|代建单位)[）)])?(?:名称)?为\s*[：:]?\s*([^\n，,。；;]{3,80}?)(?=[，,。；;\n]|$)"
)
_ENTRUSTED_BUYER_RE = re.compile(
    r"(?:^|[，,；;。\s）)]|(?:有限|有限责任)?公司|中心|研究院|设计院|事务所|代理机构|招标代理)受(?:[ \t\u3000]*|\n)"
    r"([^\n，,。；;（）()]{2,45}?(?:\n[^\n，,。；;（）()]{1,40}?)?(?:[（(][^）)\n]{1,12}[）)][^\n，,。；;（）()]{0,30}?)?"
    r"(?:有\s?限\s?公\s?司(?:[^\n，,。；;（）()]{0,16}?\s?分公司)?|有\s?限\s?责\s?任\s?公\s?司(?:[^\n，,。；;（）()]{0,16}?\s?分公司)?|集团|公司|局|院|大学|医院|中心|政府|厅|委|部|署|站|所))"
    r"[ \t]*(?:[（(][^）)\n]{1,24}[）)])?[ \t]*(?:的)?\s*委\s?托"
)


def extract_narrative_buyer(doc: Document) -> Span | None:
    """从叙述性正文（如“招标人为XXX公司”或“受XXX公司委托”）兜底提取采购/招标主体，经过严格机构清洗。"""
    for pat in (_NARRATIVE_BUYER_RE, _ENTRUSTED_BUYER_RE):
        for unit in doc.units():
            for m in pat.finditer(unit.text):
                raw_start, raw_end = m.start(1), m.end(1)
                while raw_start < raw_end and unit.text[raw_start] in " \t\u3000：:":
                    raw_start += 1
                while raw_end > raw_start and unit.text[raw_end - 1] in " \t\u3000。；;，,":
                    raw_end -= 1
                if raw_end <= raw_start:
                    continue
                cand = clean_org_span(unit.span(raw_start, raw_end))
                if (
                    cand is not None
                    and len(cand.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES
                ):
                    return cand
    entrusted_tail_re = re.compile(
        r"(?:^|[，,；;。\s）)]|(?:有限|有限责任)?公司|中心|研究院|设计院|事务所|代理机构|招标代理)受\s*$"
    )
    next_entrusted_org_re = re.compile(
        r"^\s*([^\n，,。；;（）()]{2,45}?(?:[（(][^）)\n]{1,12}[）)][^\n，,。；;（）()]{0,30}?)?"
        r"(?:有限公司(?:[^\n，,。；;（）()]{0,16}?分公司)?|有限责任公司(?:[^\n，,。；;（）()]{0,16}?分公司)?|集团|公司|局|院|大学|医院|中心|政府|厅|委|部|署|站|所))"
        r"[ \t]*(?:[（(][^）)\n]{1,24}[）)])?[ \t]*(?:的)?(?:委\s*托|委$|$)"
    )
    for idx in range(len(doc.blocks) - 1):
        cur, nxt = doc.blocks[idx], doc.blocks[idx + 1]
        if cur["kind"] == "table" or nxt["kind"] == "table":
            continue
        if not entrusted_tail_re.search(cur.get("text", "")):
            continue
        ntext = nxt.get("text", "")
        if (nm := next_entrusted_org_re.match(ntext)):
            after = ntext[nm.end():].strip()
            has_entrust = "委" in ntext[nm.end(1):] or (
                idx + 2 < len(doc.blocks)
                and doc.blocks[idx + 2]["kind"] != "table"
                and doc.blocks[idx + 2].get("text", "").lstrip().startswith(("托", "委托", "的委托"))
            )
            if has_entrust and not after:
                cand = clean_org_span(TextUnit(ntext, nxt["index"]).span(nm.start(1), nm.end(1)))
                if cand is not None and not is_buyer_header_noise(cand.text) and len(cand.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                    return cand
    if (hdr := _extract_heading_next_line_buyer(doc)) is not None:
        return hdr
    for idx in range(len(doc.blocks) - 1):
        cur_b, nxt_b = doc.blocks[idx], doc.blocks[idx + 1]
        if cur_b["kind"] == "table" or nxt_b["kind"] == "table":
            continue
        nxt_txt = nxt_b.get("text", "").lstrip()
        if not re.match(r"^[（(]?\s*招标人\s*[）)]?\s*的", nxt_txt):
            continue
        cur_txt = cur_b.get("text", "").strip()
        if "\n" in cur_txt or not (2 <= len(cur_txt) <= 60):
            continue
        cand = clean_org_span(doc.block_span(cur_b["index"]))
        if (
            cand is not None
            and has_real_org_suffix(cand.text)
            and not is_buyer_header_noise(cand.text)
            and len(cand.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES
        ):
            return cand
    return None


_MULTI_LOT_MARKER_RE = re.compile(
    r"(?:"
    r"第\s*(?:[一二三四五六七八九十百]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)"
    r"|(?:[一二三四五六七八九十]+|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)"
    r"|(?:标段|分包|标包|包件|标项|包)\s*(?:[一二三四五六七八九十]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2})"
    r")"
)
_MULTI_LOT_LEAD_STRIP_RE = re.compile(r"^(?:(?:预算金额|最高限价|招标控制价|控制价|采购预算)\s*[：:]\s*)?(?:人民币|RMB|约)?\s*")
_NEXT_LABELED_FIELD_RE = re.compile(
    r"[\s\u3000，,；;。]\s*(?:阅读次数|浏览次数|[一-龥（）()A-Za-z]{2,12})\s*[：:]"
)
_EXPLICIT_MONEY_MATCH_RE = re.compile(
    r"(?:人民币|￥|¥|RMB)?\s*([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*"
    r"(?:\(\s*(?:人民币)?\s*(亿元|万元|元)\s*\)|(亿元|万元|元))"
)
_PLAIN_NUMBER_MATCH_RE = re.compile(
    r"^(?:共|约|人民币|￥|¥|RMB|包\s*[0-9一二三四五六七八九十A-Za-z]+\s*[-—:：]\s*|第\s*[0-9一二三四五六七八九十]+\s*[包标段]\s*[-—:：]\s*)*"
    r"([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)(?=$|[\s(（，,。；;/]|亿元|万元|元|人民币|%)"
)
_EXPLICIT_UNIT_RE = re.compile(r"(?:亿元|万元|元)")
_AFTER_NUM_EXPLICIT_UNIT_RE = re.compile(r"^\s*(?:\(\s*(?:人民币)?\s*(?:亿元|万元|元)\s*\)|亿元|万元|元)")


def parse_multi_lot_money_cny_with_unit(text: str, default_unit: str | None = None) -> tuple[str, str] | None:
    """支持各分包省略单位时沿用表头/标签单位（如“最高限价（元）：包1-1454500.00，包2-500000.00”）的多包金额求和。"""
    if (res := parse_multi_lot_money(text)) is not None:
        return res
    if default_unit is None or default_unit not in ZH_UNITS or not isinstance(text, str):
        return None
    from decimal import Decimal, InvalidOperation

    stripped = _MULTI_LOT_LEAD_STRIP_RE.sub("", text.strip(), count=1).strip()
    matches = list(_MULTI_LOT_MARKER_RE.finditer(stripped))
    if len(matches) < 2 or matches[0].start() != 0:
        return None
    total = Decimal(0)
    for idx, marker in enumerate(matches):
        seg_start = marker.end()
        seg_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(stripped)
        seg = stripped[seg_start:seg_end]
        if idx == len(matches) - 1 and "。" in seg:
            seg = seg.split("。", 1)[0]
        seg_norm = seg.replace("，", ",").replace("（", "(").replace("）", ")")
        if is_unit_rate_price(seg):
            return None
        parsed = parse_money(seg_norm.lstrip("-—:： "), default_unit=None)
        if parsed is not None:
            val = Decimal(parsed[0])
        else:
            m_plain = re.match(r"^\s*[-—:：]?\s*(?:人民币|￥|¥|RMB)?\s*([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*(?=$|[,;；。\s(])", seg_norm)
            if not m_plain:
                return None
            after = seg_norm[m_plain.end():].lstrip()
            if after.startswith(("%", "％", "/")):
                return None
            try:
                num_clean = re.sub(r"[,\s]+", "", m_plain.group(1))
                val = Decimal(num_clean) * ZH_UNITS[default_unit]
            except (InvalidOperation, KeyError):
                return None
        if val <= 0:
            return None
        total += val
    if total <= 0:
        return None
    s = format(total.normalize(), "f")
    return (s.rstrip("0").rstrip(".") if "." in s else s), "CNY"


def _narrow_money_span(
    unit: TextUnit,
    tail_start: int,
    tail_end: int,
    header_unit: str | None,
    *,
    allow_multi_lot: bool,
) -> tuple[Span | None, str | None]:
    raw_tail = unit.text[tail_start:tail_end]
    if not raw_tail:
        return None, None
    stripped_for_multi = _MULTI_LOT_LEAD_STRIP_RE.sub("", raw_tail.strip(), count=1).strip()
    lot_markers = list(_MULTI_LOT_MARKER_RE.finditer(stripped_for_multi))
    if len(lot_markers) >= 2 and lot_markers[0].start() == 0:
        if not allow_multi_lot or is_unit_rate_price(raw_tail):
            return None, None
        if parse_multi_lot_money_cny_with_unit(raw_tail, header_unit) is not None:
            return unit.span(tail_start, tail_end), header_unit
        return None, None

    if UNIT_RATE_PREFIX_RE.search(raw_tail) and (tm := EXPLICIT_TOTAL_PRICE_LABEL_RE.search(raw_tail)):
        t_start = tail_start + tm.start(1)
        t_end = tail_start + tm.end(1)
        if t_end > t_start:
            return _narrow_money_span(unit, t_start, t_end, header_unit, allow_multi_lot=allow_multi_lot)
    norm_tail = raw_tail.replace("，", ",").replace("（", "(").replace("）", ")")
    # Priority 1: when header carries a unit (e.g. 预算金额（万元）：200（国库资金：150万元）),
    # capture the leading plain number BEFORE falling into any nested bracket breakdown!
    if header_unit is not None:
        m_num = _PLAIN_NUMBER_MATCH_RE.match(norm_tail)
        if m_num and not _AFTER_NUM_EXPLICIT_UNIT_RE.match(norm_tail[m_num.end(1):]):
            num_rel_start = m_num.start(1)
            num_rel_end = m_num.end(1)
            after = raw_tail[num_rel_end:num_rel_end + 8].lstrip()
            if after.startswith(("%", "％", "/")) or is_unit_rate_price(raw_tail, num_rel_end):
                return None, None
            sub = unit.span(tail_start + num_rel_start, tail_start + num_rel_end)
            if parse_money(sub.text, default_unit=header_unit) is not None:
                return sub, header_unit

    for m in _EXPLICIT_MONEY_MATCH_RE.finditer(norm_tail):
        s_rel, e_rel = m.start(), m.end()
        if is_unit_rate_price(raw_tail, e_rel):
            continue
        sub = unit.span(tail_start + s_rel, tail_start + e_rel)
        if parse_money(sub.text) is not None:
            return sub, None

    if header_unit is not None:
        m_num = _PLAIN_NUMBER_MATCH_RE.match(norm_tail)
        if m_num:
            num_rel_start = m_num.start(1)
            num_rel_end = m_num.end(1)
            after = raw_tail[num_rel_end:num_rel_end + 8].lstrip()
            if not after.startswith(("%", "％", "/")) and not is_unit_rate_price(raw_tail, num_rel_end):
                sub = unit.span(tail_start + num_rel_start, tail_start + num_rel_end)
                if parse_money(sub.text, default_unit=header_unit) is not None:
                    eff_unit = None if _EXPLICIT_UNIT_RE.search(sub.text) else header_unit
                    return sub, eff_unit

    full_span = unit.span(tail_start, tail_end)
    if not is_unit_rate_price(raw_tail) and parse_money(full_span.text) is not None:
        return full_span, None
    return None, None


_QUAL_THRESHOLD_BACK_RE = re.compile(
    r"(?:完成过|类似业绩|业绩|单项合同|合同额|不低于|不少于|超过|达到)\S{0,10}$"
)
_QUAL_THRESHOLD_FWD_RE = re.compile(r"^\s*(?:及?以上|及?以下|以内|[~～至-]\s*[0-9])")


def find_labeled_money(
    doc: Document,
    labels: list[str],
    *,
    allow_multi_lot: bool = False,
    allow_next_block: bool = False,
) -> tuple[Span | None, str | None]:
    """查找带可选括号单位（如“预算金额（元）：”）的金额字段；仅当取值无显式单位时返回 default_unit。"""
    alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
    inline = re.compile(
        rf"(?:^|[\s\u3000，,；;。）)】\].、0-9\u2460-\u2473(（【\[]|(?:本项目|本标段|本包|相应)(?:的)?)"
        rf"(?:{alt})\s*(?:"
        rf"[（(]\s*(?:最高限额|暂估价|控制价|不含税|含税|人民币\s*[/／]?\s*|单位\s*[：:]\s*)?(亿元|万元|元|人民币)?\s*(?:[/／]\s*人民币)?\s*[)）]"
        rf"|[（(][^（）()\n]{{1,24}}[)）]"
        rf")?"
        rf"(?:\s*[：:]|\s*(?:约为?|共计|共|为)\s*(?=(?:人民币|￥|¥|RMB)?\s*[0-9])|\s*(?=(?:人民币|￥|¥|RMB)?\s*[0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*(?:亿元|万元|元)))"
    )
    for unit in doc.units():
        for m in inline.finditer(unit.text):
            raw_unit = m.group(1)
            header_unit = raw_unit if raw_unit in ZH_UNITS else None
            back_ctx = unit.text[max(0, m.start() - 20) : m.start()]
            if _QUAL_THRESHOLD_BACK_RE.search(back_ctx):
                continue
            start = m.end()
            end = len(unit.text)
            if (nxt := _NEXT_LABELED_FIELD_RE.search(unit.text[start:])):
                end = start + nxt.start()
            if 0 <= (nl := unit.text.find("\n", start)) < end:
                end = nl
            while start < end and unit.text[start] in " \t\u3000":
                start += 1
            while end > start and unit.text[end - 1] in " \t\u3000。；;，,":
                end -= 1
            if end > start:
                found, eff_unit = _narrow_money_span(
                    unit, start, end, header_unit, allow_multi_lot=allow_multi_lot,
                )
                if found is not None:
                    fwd_ctx = unit.text[found.char_end : min(len(unit.text), found.char_end + 12)]
                    if _QUAL_THRESHOLD_FWD_RE.match(fwd_ctx):
                        continue
                    return found, eff_unit
            elif allow_next_block and unit.row is None and unit.block + 1 < len(doc.blocks):
                nxt_blk = doc.blocks[unit.block + 1]
                if nxt_blk.get("kind") != "table":
                    ntext = nxt_blk.get("text", "")
                    ns, ne = 0, len(ntext)
                    while ns < ne and ntext[ns] in " \t\u3000":
                        ns += 1
                    while ne > ns and ntext[ne - 1] in " \t\u3000。；;，,":
                        ne -= 1
                    if ne > ns:
                        nunit = TextUnit(ntext, nxt_blk["index"])
                        found, eff_unit = _narrow_money_span(
                            nunit, ns, ne, header_unit, allow_multi_lot=False,
                        )
                        if found is not None:
                            fwd_ctx = ntext[found.char_end : min(len(ntext), found.char_end + 12)]
                            if _QUAL_THRESHOLD_FWD_RE.match(fwd_ctx):
                                continue
                            return found, eff_unit

    exact_table = re.compile(
        rf"^\s*(?:\d+\s*[.．、]?\s*)?(?:{alt})\s*(?:[（(]\s*(?:最高限额|暂估价|控制价|不含税|含税|人民币\s*[/／]?\s*|单位\s*[：:]\s*)?(亿元|万元|元|人民币)?\s*(?:[/／]\s*(?:人民币|控制价|不含税|含税))?\s*[)）])?\s*[：:]?\s*$"
    )
    for b in doc.blocks:
        if b["kind"] != "table":
            continue
        grid = doc.table_grid(b["index"])
        for r, row in enumerate(grid):
            for c, cell in enumerate(row):
                if cell is None or cell.row != r or cell.col != c:
                    continue
                compact = re.sub(r"\s+", "", cell.text).rstrip("：:")
                tm = exact_table.fullmatch(compact)
                if not tm:
                    continue
                raw_unit = tm.group(1)
                header_unit = raw_unit if raw_unit in ZH_UNITS else (
                    "亿元" if "亿元" in compact else ("万元" if "万元" in compact else ("元" if "元" in compact else None))
                )
                c2 = c + 1
                while c2 < len(row) and row[c2] is not None and (row[c2].row, row[c2].col) == (cell.row, cell.col):
                    c2 += 1
                if c2 < len(row) and row[c2] is not None:
                    val = row[c2]
                    eff_unit = None if _EXPLICIT_UNIT_RE.search(val.text) else header_unit
                    if not is_unit_rate_price(val.text, header=cell.text) and parse_money(val.text, default_unit=eff_unit) is not None:
                        return val, eff_unit
    return None, None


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
    if publication is None:
        alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
        pat = re.compile(
            rf"(?:^|[\s\u3000，,；;。）)】\].、0-9(（【\[])(?:{alt})\s*[：:]\s*([^\n\]】]{{4,60}})"
        )
        for u in doc.units():
            if m := pat.search(u.text):
                s, e = m.start(1), m.end(1)
                sub = u.text[s:e]
                for cutter in ("阅读次数", "浏览次数", "来源", "【", "】"):
                    pos = sub.find(cutter)
                    if pos >= 0:
                        e = s + pos
                        sub = u.text[s:e]
                while s < e and u.text[s] in " \t\u3000":
                    s += 1
                while e > s and u.text[e - 1] in " \t\u3000。；;，,":
                    e -= 1
                if e > s:
                    cand = u.span(s, e)
                    if (inst := ctx.instant(cand)) is not None:
                        return inst
    published = ctx.instant(publication) if publication is not None else None
    if published is None and (sig := signature_date(doc)) is not None:
        published = ctx.instant(sig)
    return published


_USCC_EXACT_PAT = r"[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}"
_USCC_LABEL_PART = (
    r"(?:统\s*一\s*社\s*会\s*信\s*用\s*代\s*码|社\s*会\s*信\s*用\s*代\s*码|信\s*用\s*代\s*码"
    r"|组\s*织\s*机\s*构\s*代\s*码|纳\s*税\s*人\s*识\s*别\s*号)"
)
_LABELED_USCC_RE = re.compile(
    rf"{_USCC_LABEL_PART}\s*[：:为是]?\s*({_USCC_EXACT_PAT})"
)
_BARE_USCC_LABEL_BLOCK_RE = re.compile(
    rf"^\s*(?:[（(]\d+[)）]\s*|\d+[.．、]\s*)?{_USCC_LABEL_PART}\s*[：:]?\s*$"
)
_PAREN_USCC_RE = re.compile(
    rf"[（(]\s*(?:{_USCC_LABEL_PART}\s*[：:]\s*)?({_USCC_EXACT_PAT})\s*[）)]"
)
_USCC_STOP_HEADING_RE = re.compile(
    r"(?:采购人信息|招标人信息|代理机构信息|采购代理机构|招标代理机构|供应商信息|中标人|成交人|候选人|项目联系方式|联系方法|地址[：:]|开户行|银行账号|账号[：:])"
)


def attach_org_uscc(
    doc: Document,
    ctx: ExtractionContext,
    org_obj: dict,
    *,
    span: Span | None,
    allow_next_blocks: bool = True,
    confidence: float = 0.95,
) -> bool:
    """Deterministically attach verbatim-grounded USCC near an extracted org span without orphan ev_."""
    if not isinstance(org_obj, dict) or "uscc" in org_obj or span is None or span.block_end is not None:
        return False

    def _try_attach(b_idx: int, text_val: str, start_off: int, end_off: int, row: int | None = None, col: int | None = None, *, require_label: bool = True) -> bool:
        sub = text_val[start_off:end_off]
        m_lbl = _LABELED_USCC_RE.search(sub)
        m = m_lbl or _PAREN_USCC_RE.search(sub)
        has_explicit_label = m_lbl is not None or (m is not None and re.search(_USCC_LABEL_PART, m.group(0)) is not None)
        if m is None and not require_label:
            m = re.search(rf"(?<![0-9A-Za-z])({_USCC_EXACT_PAT})(?![0-9A-Za-z])", sub)
            has_explicit_label = True  # Caller verified adjacent label cell/block
        if m is None:
            return False
        abs_s = start_off + m.start(1)
        abs_e = start_off + m.end(1)
        code = text_val[abs_s:abs_e]
        if not is_plausible_uscc(code, require_checksum=(not has_explicit_label)):
            return False
        u_span = Span(code, b_idx, abs_s, abs_e, row=row, col=col)
        try:
            if doc.quote(u_span.locator()) != code:
                return False
        except (IndexError, KeyError, TypeError):
            return False
        org_obj["uscc"] = code
        org_obj["uscc_prov"] = ctx.prov(u_span, confidence=confidence)
        return True

    if span.row is not None and span.col is not None:
        block = doc.blocks[span.block]
        if block.get("kind") != "table":
            return False
        rows = block.get("rows") or []
        if span.row >= len(rows) or span.col >= len(rows[span.row]):
            return False
        cell_text = rows[span.row][span.col].get("text", "")
        tail_end = min(len(cell_text), span.char_end + 140)
        if _try_attach(span.block, cell_text, span.char_start, tail_end, span.row, span.col):
            return True
        if not allow_next_blocks:
            return False
        grid = doc.table_grid(span.block)
        # Check same row (only to the right of span.col before hitting another org role label)
        row_cells = grid[span.row]
        for c_idx in range(span.col + 1, len(row_cells) - 1):
            lbl_cell = row_cells[c_idx]
            if lbl_cell is not None and re.search(r"采购人|招标人|代理机构|供应商|中标人", re.sub(r"\s+", "", lbl_cell.text)):
                break
            val_cell = row_cells[c_idx + 1]
            if lbl_cell is not None and val_cell is not None and re.search(_USCC_LABEL_PART, lbl_cell.text):
                if _try_attach(val_cell.block, rows[val_cell.row][val_cell.col]["text"], 0, len(rows[val_cell.row][val_cell.col]["text"]), val_cell.row, val_cell.col, require_label=False):
                    return True
        # Check following KV rows in 2-col or 4-col side-by-side contact tables (scoped to this org's label/value column pair)
        lbl_col_cand = span.col - 1 if span.col >= 1 else 0
        if len(row_cells) in (2, 4) and lbl_col_cand + 1 == span.col:
            _role_boundary_re = re.compile(
                r"^(?:名称|单位名称|采购人|招标人|代理机构|采购代理|招标代理|供应商|中标人|成交人|候选人|第[一二三四五六七八九十\d]+)"
            )
            for nr in range(span.row + 1, min(len(grid), span.row + 5)):
                if span.col >= len(grid[nr]):
                    break
                if len(row_cells) == 4 and span.col == 3:
                    left_c = grid[nr][0]
                    left_compact = re.sub(r"\s+", "", left_c.text) if left_c is not None else ""
                    if left_compact and _role_boundary_re.search(left_compact):
                        break
                lbl_c, val_c = grid[nr][lbl_col_cand], grid[nr][span.col]
                lbl_compact = re.sub(r"\s+", "", lbl_c.text) if lbl_c is not None else ""
                if lbl_compact and _role_boundary_re.search(lbl_compact):
                    break
                if lbl_c is not None and val_c is not None and re.search(_USCC_LABEL_PART, lbl_c.text):
                    raw_vt = rows[val_c.row][val_c.col]["text"]
                    if _try_attach(val_c.block, raw_vt, 0, len(raw_vt), val_c.row, val_c.col, require_label=False):
                        return True
        return False

    blk = doc.blocks[span.block]
    blk_text = blk.get("text", "")
    tail = blk_text[span.char_end:]
    stop_m = _USCC_STOP_HEADING_RE.search(tail)
    lim = span.char_end + (stop_m.start() if stop_m else min(len(tail), 220))
    if _try_attach(span.block, blk_text, span.char_start, lim):
        return True
    if not allow_next_blocks:
        return False
    pending_bare_label = False
    for nxt_idx in range(span.block + 1, min(len(doc.blocks), span.block + 5)):
        nb = doc.blocks[nxt_idx]
        if nb.get("kind") == "table":
            break
        ntext = nb.get("text", "")
        if not ntext.strip():
            continue
        if pending_bare_label:
            if _try_attach(nxt_idx, ntext, 0, min(len(ntext), 120), require_label=False):
                return True
            pending_bare_label = False
        if _BARE_USCC_LABEL_BLOCK_RE.match(ntext):
            pending_bare_label = True
            continue
        if _USCC_STOP_HEADING_RE.search(ntext) and not _LABELED_USCC_RE.search(ntext):
            break
        if _try_attach(nxt_idx, ntext, 0, min(len(ntext), 240)):
            return True
        if _USCC_STOP_HEADING_RE.search(ntext):
            break
    return False


def attach_title_subject_categories(
    ctx: ExtractionContext,
    fact: dict,
    title_span: Span | None,
    *,
    confidence: float = 0.85,
) -> None:
    """Attach T+0 rule-based subject_categories anchored to the verified notice title span."""
    if fact.get("subject_categories") or title_span is None:
        return
    codes = classify_title_subject_categories(title_span.text)
    if not codes:
        return
    conf = round(confidence, 3)
    items: list[dict] = []
    for code in codes:
        items.append({
            "category": {
                "scheme": SUBJECT_CATEGORY_SCHEME,
                "scheme_version": SUBJECT_CATEGORY_SCHEME_VERSION,
                "code": code,
                "confidence": conf,
            },
            "prov": ctx.prov(title_span, confidence=conf, method="rule"),
            "scope": "notice_subject",
            "source_field": "/title/value",
        })
    fact["subject_categories"] = items


_PCAT_LABELS = [
    "采购类别", "采购品目", "品目类型", "招标类型", "项目类型",
    "采购类型", "标的类别", "标的物类别", "交易类型", "工程类别",
]
_PCAT_GOODS_LBL_RE = re.compile(r"货物|物资|设备采购|器材")
_PCAT_GOODS_EXC_RE = re.compile(r"工程|施工|服务")
_PCAT_SVC_LBL_RE = re.compile(r"服务|监理|勘察|设计|咨询|运维|物业|代理|检测|测绘|审计")
_PCAT_SVC_EXC_RE = re.compile(r"工程总承包|施工总承包|施工")
_PCAT_WORKS_LBL_RE = re.compile(r"工程总承包|施工总承包|施工|房建|市政|水利|交通|建筑工程|建设工程|工程类|工程")
_PCAT_WORKS_EXC_RE = re.compile(r"工程咨询|工程监理|工程设计|工程勘察|工程检测|工程造价|工程大学|工程学院|工程职业|工程系|工程中心|工程研究院")
_PCAT_BODY_WORKS_RE = re.compile(
    r"建安工程造价|建筑安装工程费|建筑安装工程造价|交易公告\s*/\s*建设工程"
    r"|工程建设\s*>\s*(?:房建市政|交通工程|水利工程|其他工程)|施工总承包|工程总承包|施工图预算|工程量清单"
)
_PCAT_BODY_GOODS_RE = re.compile(r"货物类|交货期[：:]|供货期[：:]|交货地点[：:]")
_PCAT_BODY_SVC_RE = re.compile(r"服务类|服务期限[：:]|服务期[：:]|服务内容[：:]|服务地点[：:]|服务标准[：:]|合同期限[（(]服务期[)）][：:]")


def extract_procurement_category(
    doc: Document,
    title_text: str = "",
    subject_categories: list[str] | tuple[str, ...] = (),
) -> str | None:
    """Deterministically infer procurement_category via explicit labels -> title -> unambiguous body cues."""
    raw_cat: str | None = None
    for sp in iter_labeled(doc, _PCAT_LABELS, skip_horizontal_table_headers=True):
        val = re.sub(r"\s+", "", sp.text)
        if not val or PLACEHOLDER_TEXT.fullmatch(val):
            continue
        if _PCAT_GOODS_LBL_RE.search(val) and not _PCAT_GOODS_EXC_RE.search(val):
            raw_cat = "goods"
            break
        if _PCAT_SVC_LBL_RE.search(val) and not _PCAT_SVC_EXC_RE.search(val):
            raw_cat = "services"
            break
        if _PCAT_WORKS_LBL_RE.search(val) and not _PCAT_WORKS_EXC_RE.search(val):
            raw_cat = "works"
            break
    if raw_cat is None:
        title_cat = normalize_procurement_category(None, title_text, subject_categories)
        if title_cat is not None:
            return title_cat
        hay = "\n".join(u.text for u in doc.units())[:4000]
        if _PCAT_BODY_WORKS_RE.search(hay):
            raw_cat = "works"
        elif _PCAT_BODY_GOODS_RE.search(hay) and not re.search(r"施工|工程", hay[:400]):
            raw_cat = "goods"
        elif _PCAT_BODY_SVC_RE.search(hay) and not re.search(r"施工总承包|建安工程造价", hay):
            raw_cat = "services"
    return normalize_procurement_category(raw_cat, title_text, subject_categories)


_NATIONAL_URL_AREA_RE = re.compile(r"/information/(?:deal/)?html/[ab]/([1-6]\d{5})(?:/|\b|[?#.])")


def resolve_fallback_location(
    doc: Document,
    ctx: ExtractionContext,
    *,
    loc_span: Span | None,
    project_code_span: Span | None,
    title_span: Span | None,
    confidence: float = 0.9,
    method: str = "rule",
) -> dict | None:
    """Resolve notice location from verbatim span, structured project_code, or source_url fallback."""
    if loc_span is not None:
        if (loc := ctx.region(loc_span, confidence=confidence, method=method)) is not None:
            return loc
    if project_code_span is not None and project_code_span.text:
        if code := resolve_region_from_project_code(project_code_span.text):
            return {"code": code, "prov": ctx.prov(project_code_span, confidence=min(confidence, 0.85), method=method)}
    src_url = doc.data.get("source_url") if isinstance(doc.data, dict) else None
    if isinstance(src_url, str) and title_span is not None:
        if m := _NATIONAL_URL_AREA_RE.search(src_url):
            if code := normalize_region_code6(m.group(1)):
                return {"code": code, "prov": ctx.prov(title_span, confidence=min(confidence, 0.75), method=method)}
    return None


def attach_procurement_category(
    doc: Document,
    fact: dict,
    title_span: Span | None,
) -> None:
    """Populate fact['procurement_category'] deterministically if missing."""
    if fact.get("procurement_category") in ("goods", "works", "services"):
        return
    title_text = title_span.text if title_span is not None else (
        fact["title"].get("value", "") if isinstance(fact.get("title"), dict) else ""
    )
    cats = [
        c["category"]["code"]
        for c in (fact.get("subject_categories") or ())
        if isinstance(c, dict) and isinstance(c.get("category"), dict) and isinstance(c["category"].get("code"), str)
    ]
    cat = extract_procurement_category(doc, title_text, cats)
    if cat in ("goods", "works", "services"):
        fact["procurement_category"] = cat


def attach_common_metadata(
    doc: Document,
    ctx: ExtractionContext,
    fact: dict,
    *,
    extra_published_labels: list[str] | None = None,
    title_span: Span | None = None,
) -> None:
    attach_title_subject_categories(ctx, fact, title_span)
    attach_procurement_category(doc, fact, title_span)
    if (code := extract_project_code(doc)) is not None:
        fact["project_code"] = ctx.text(code)
    buyer_span = extract_buyer(doc)
    if buyer_span is not None:
        fact["buyer"] = ctx.org(buyer_span)
        attach_org_uscc(doc, ctx, fact["buyer"], span=buyer_span)
    if (agency_span := extract_agency(doc)) is not None:
        fact["agency"] = ctx.org(agency_span)
        attach_org_uscc(doc, ctx, fact["agency"], span=agency_span)
    loc_span = find_region_span(doc, buyer_span=buyer_span)
    if loc_span is None and title_span is not None:
        loc_span = find_title_region_span(doc, title_span)
    if loc_span is None and buyer_span is not None:
        loc_span = find_buyer_region_span(doc, buyer_span)
    if loc_span is None:
        loc_span = find_source_area_region_span(doc)
    if (
        loc := resolve_fallback_location(
            doc,
            ctx,
            loc_span=loc_span,
            project_code_span=code,
            title_span=title_span,
        )
    ) is not None:
        fact["location"] = loc
    if (published := extract_published_at(doc, ctx, extra_labels=extra_published_labels)) is not None:
        fact["published_at"] = published
