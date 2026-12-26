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
    detect_body_procurement_category,
    detect_raw_procurement_category_label,
    has_real_org_suffix,
    is_bare_generic_org_suffix,
    is_blocked_medical_title,
    is_plausible_uscc,
    is_pure_ancillary_title,
    is_pure_guard_notice as is_blocked_security_or_it_title,
    normalize_procurement_category,
    normalize_region_code6,
    resolve_region_from_project_code,
    strip_glued_meta_tail,
)
from miaoqia.sdk.document import (
    _CROSS_BLOCK_LABEL_REJECT_RE,
    _OPT_LABEL_NUM_RE,
    Span,
    TextUnit,
    _first_nonempty_line_span,
)
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE
from miaoqia.sdk.normalize import STRICT_HTML_TAG_RE, strip_html_tags
from miaoqia.sdk.zh import UNITS as ZH_UNITS, parse_money, parse_multi_lot_money

from .notice_title import FULL_TENDER_TITLE, NOT_TENDER, TENDER_MARK, TitleKind, classify_title_text, primary_title
from .table_grid import (
    BUYER_HEADER_NOISE,
    CN_NUM,
    DOMTableGridParser,
    KvTableReader,
    PLACEHOLDER_TEXT,
    clean_org_span,
    clean_org_spans_from_cell,
    is_buyer_header_noise,
    is_junk_org_name,
    strip_glued_org_tail,
)

SUBJECT_CATEGORY_SCHEME = "miaoqia:procurement-subject"
SUBJECT_CATEGORY_SCHEME_VERSION = "1.0.0"

UNIT_RATE_SUFFIX_RE = re.compile(
    r"^\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日|人份|测试|项次|样本|管|检测)(?![A-Za-z0-9\u4e00-\u9fff])",
    re.IGNORECASE,
)
UNIT_RATE_INLINE_RE = re.compile(
    r"(?:亿元|万元|元|[0-9])\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日|人份|测试|项次|样本|管|检测)(?![A-Za-z0-9\u4e00-\u9fff])",
    re.IGNORECASE,
)
BODY_TERMINATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("terminated", re.compile(r"(?:更正|变更)事项\s*[：:]\s*[^\n]{0,40}?(?:终止|废标|流标|作废)|(?:^|\n)\s*[一二三四五六七八九十\d]+[、.．]\s*(?:项目)?终止(?:的)?(?:原因|理由)\s*[：:]?")),
    ("failed_bid", re.compile(r"(?<!如)(?<!若)有效投标人不足\s*(?:三|3|法定)[^。\n]{0,20}(?:流标|废标|终止)|(?:^|\n)\s*[一二三四五六七八九十\d]+[、.．]\s*(?:项目)?流标(?:的)?(?:原因|理由)\s*[：:]?")),
    ("voided", re.compile(r"(?:做|作)废标处理|(?:^|\n)\s*[一二三四五六七八九十\d]+[、.．]\s*(?:项目)?废标(?:的)?(?:原因|理由)\s*[：:]?")),
    ("terminated", re.compile(r"(?<![如若将拟可能])本项目(?:现|已)?(?:研究)?(?:决定)?(?:终止|流标|作废|做?废标处理)")),
)
PLACEHOLDER_TEXT = PLACEHOLDER_TEXT
DATE_ONLY = re.compile(r"^(?:\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}-\d{1,2}-\d{1,2})$")
TITLE_LOT_RE = re.compile(
    r"(?:第\s*([一二三四五六七八九十\d]+)\s*(?:采购包|合同包|品目包|子包|标段|标包|包件|分包|标项|包)"
    r"|(?:采购包|合同包|品目包|子包|标段|标包|包件|分包|标项|(?<![总承打])包)\s*([一二三四五六七八九十\d]+)"
    r"|(?<![一二三四五六七八九十0-9A-Za-z总承打_-])([一二三四五六七八九十0-9]+)\s*(?:采购包|合同包|品目包|子包|标段|标包|包(?![装括含退换修服务期]))"
    r"|[（(]\s*([一二三四五六七八九十0-9]+)\s*(?:采购包|合同包|品目包|子包|标段?|包)\s*[）)])"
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
PRIMARY_PUBLISHED_LABELS = [
    "公告发布时间",
    "发布时间",
    "发布日期",
    "信息时间",
    "公告时间",
    "公告日期",
]
SECONDARY_PUBLISHED_LABELS = [
    "公示时间",
]
PUBLISHED_LABELS = [*PRIMARY_PUBLISHED_LABELS, *SECONDARY_PUBLISHED_LABELS]
_PUBLICITY_RANGE_RE = re.compile(
    r"^\s*自|(?:至|到|~|～|—|–|\s+-\s+)\s*(?:\d{4}|\d{1,2}\s*[月/.])|起\s*\d+\s*(?:日|天|个工作日)"
)
_PERF_CUE_RE = re.compile(
    r"类似业绩|投标人资格门槛业绩|资格门槛业绩|投标人业绩|供应商业绩|候选人业绩|"
    r"项目负责人业绩|项目经理业绩|企业业绩|过往业绩|历史业绩|资审业绩|评分业绩|"
    r"打分业绩|加分业绩|业绩荣誉|业绩证明|业绩材料|业绩信息|同类业绩|相关业绩|"
    r"主要业绩|业绩情况|业绩表|类似项目业绩|工程业绩|业绩名称|业绩明细|合同业绩|业绩公示"
)
_PERF_TABLE_EXTRA_RE = re.compile(r"获奖情况|获奖名称|竣工时间|竣工日期|开工时间|开工日期|资格预审得分")
_PERF_SECTION_RESET_RE = re.compile(
    r"^\s*(?:[一二三四五六七八九十]+|\d+)[、.．]|^[（(][一二三四五六七八九十\d]+[）)]|^【[^】]{2,30}】|"
    r"(?:采购人信息|招标人信息|采购单位信息|招标单位信息|代理机构信息|项目联系方式|联系方法|异议|监督)"
)
_TRADING_CENTER_RE = re.compile(
    r"(?:公共资源交易(?:服务)?中心|政府采购(?:服务|交易)?中心|集中采购(?:实施)?中心|"
    r"招投标交易中心|招标投标交易中心|产权交易中心)(?:[（(][^）)]{1,24}[）)])?(?:分中心|有限公司)?$"
)
_AGENCY_SUFFIX_TITLE_CUE_RE = re.compile(r"关于|受.{1,40}委托|集中采购")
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
    "集中采购机构名称",
    "集中采购实施机构",
    "集中采购机构",
    "招标组织单位",
    "代理机构名称",
    "代理机构",
]


_HEADER_CODE_NOISE_RE = re.compile(
    r"^(?:项目名称|采购项目名称|招标项目名称|采购名称|标段名称|包件名称|项目编号|采购编号|招标编号|招标人|采购人|采购单位|招标单位|代理机构|序号|预算金额|最高限价|中标价|成交价|报价|金额|规格|数量|单位|备注)$"
)


def narrow_code_span(span: Span | None) -> Span | None:
    """Shrink leading/trailing HTML tags or paired outer angle brackets off a verbatim code Span."""
    if span is None:
        return None
    raw = span.text
    s = 0
    e = len(raw)
    for _ in range(4):
        while s < e and raw[s].isspace():
            s += 1
        while e > s and raw[e - 1].isspace():
            e -= 1
        changed = False
        sub = raw[s:e]
        if (m_open := re.match(r"^(?:<[A-Za-z][A-Za-z0-9]*(?:\s[^<>]{0,200})?/?>)+", sub)):
            s += m_open.end()
            changed = True
            sub = raw[s:e]
        if (m_close := re.search(r"(?:</[A-Za-z][A-Za-z0-9]*>)+$", sub)):
            e -= len(m_close.group(0))
            changed = True
            sub = raw[s:e]
        if len(sub) >= 6 and (
            (sub.startswith("<") and sub.endswith(">") and ">" not in sub[1:-1])
            or (sub.startswith("＜") and sub.endswith("＞"))
        ):
            s += 1
            e -= 1
            changed = True
        if not changed:
            break
    while s < e and raw[s].isspace():
        s += 1
    while e > s and raw[e - 1].isspace():
        e -= 1
    if s >= e:
        return None
    if s == 0 and e == len(raw):
        return span
    if span.block_end is not None:
        return None
    return Span(
        text=raw[s:e],
        block=span.block,
        char_start=span.char_start + s,
        char_end=span.char_start + e,
        row=span.row,
        col=span.col,
    )


def valid_code(span: Span | None) -> bool:
    if span is None:
        return False
    cleaned = span.text.strip()
    if not cleaned or PLACEHOLDER_TEXT.fullmatch(cleaned) or _HEADER_CODE_NOISE_RE.fullmatch(re.sub(r"\s+", "", cleaned)):
        return False
    if "\n" in cleaned or "\r" in cleaned:
        return False
    if STRICT_HTML_TAG_RE.search(cleaned):
        return False
    if (cleaned.startswith("<") and cleaned.endswith(">")) or (cleaned.startswith("＜") and cleaned.endswith("＞")):
        return False
    if not re.search(r"[A-Za-z0-9]", cleaned):
        return False
    return len(cleaned) <= 128 and len(cleaned.encode("utf-8")) <= 512


_JUNK_LOT_NAME_PREFIX_RE = re.compile(r"^[□■☑✓√¨£￡]")
_JUNK_LOT_NAME_CLAUSE_RE = re.compile(
    r"^(?:允许进口|不允许进口|不接受进口|接受进口|是否允许进口|专门面向|非专门面向|是否专门面向|中标(?:人|供应商)|成交供应商|投标人)"
    r"|(?:严格按合同约定|按招标文件要求|响应招标文件|详见(?:招标|采购|磋商|谈判)?文件|详见附件|未提供不分包声明)"
)


def _eligible_buyer_block_indices(doc: Document) -> set[int]:
    """Return block indices eligible for buyer extraction, excluding prior-performance sections/tables."""
    eligible: set[int] = set()
    in_perf = False
    recent_non_empty: list[str] = []
    for b in doc.blocks:
        bi = b["index"]
        if b.get("kind") == "table":
            rows = b.get("rows") or ()
            hdr_txt = " ".join(
                ((c or {}).get("text") or "")
                for r in rows[:2]
                for c in (r or ())
            )
            joined_txt = " ".join(
                ((c or {}).get("text") or "")
                for r in rows
                for c in (r or ())
            )
            prev_has_perf = any(_PERF_CUE_RE.search(pt) for pt in recent_non_empty[-2:])
            if (
                in_perf
                or prev_has_perf
                or _PERF_CUE_RE.search(hdr_txt)
                or _PERF_TABLE_EXTRA_RE.search(hdr_txt)
                or (_PERF_CUE_RE.search(joined_txt) and _PERF_TABLE_EXTRA_RE.search(joined_txt))
            ):
                continue
            eligible.add(bi)
            continue
        txt = (b.get("text") or "").strip()
        if not txt:
            continue
        if _PERF_CUE_RE.search(txt):
            in_perf = True
        elif in_perf and _PERF_SECTION_RESET_RE.search(txt):
            in_perf = False
        if not in_perf:
            eligible.add(bi)
        recent_non_empty.append(txt)
    return eligible


def is_trading_center_or_gov_proc_center(name: str | None) -> bool:
    """Return True if org name is a public-resource trading center or government/central procurement center."""
    if not name or not isinstance(name, str):
        return False
    cleaned = clean_org_name(name) or name.strip()
    if _TRADING_CENTER_RE.search(cleaned):
        return True
    # Check outer prefix and parenthetical core for dual-plaque names.
    outer = re.sub(r"[（(][^）)]{1,30}[）)]\s*$", "", cleaned).strip()
    if outer and _TRADING_CENTER_RE.search(outer):
        return True
    for pm in re.finditer(r"[（(]([^）)]{2,30})[）)]", cleaned):
        inner = pm.group(1).strip()
        if _TRADING_CENTER_RE.search(inner):
            return True
    return False


def _is_center_self_procurement_title(title_text: str, center_name: str) -> bool:
    """Return True only when the trading/gov-procurement center is genuinely buying for itself."""
    if not title_text or not center_name:
        return False
    from miaoqia.sdk.canon import strip_agency_about_prefix
    body = strip_agency_about_prefix(title_text).strip()
    if not body:
        return False
    cands = [center_name.strip()]
    cleaned = clean_org_name(center_name)
    if cleaned and cleaned not in cands:
        cands.append(cleaned)
    outer = re.sub(r"[（(][^）)]{1,30}[）)]\s*$", "", cleaned or center_name).strip()
    if outer and outer not in cands:
        cands.append(outer)
    for pm in re.finditer(r"[（(]([^）)]{2,30})[）)]", cleaned or center_name):
        inner = pm.group(1).strip()
        if inner and inner not in cands:
            cands.append(inner)
    for cand in cands:
        pos = body.find(cand)
        if pos >= 0:
            after = body[pos + len(cand) : pos + len(cand) + 24]
            if not _AGENCY_SUFFIX_TITLE_CUE_RE.search(after):
                return True
    return False


def _has_prior_perf_before(u: TextUnit, pos: int) -> bool:
    """Return True if a prior-performance cue precedes pos without an intervening section reset."""
    prefix = u.text[:pos] if u.row is not None else u.text[max(0, pos - 400) : pos]
    last_end = -1
    for pm in _PERF_CUE_RE.finditer(prefix):
        last_end = pm.end()
    if last_end < 0:
        return False
    return not bool(_PERF_SECTION_RESET_RE.search(prefix[last_end:]))


def _table_cell_in_perf_column(doc: Document, u: TextUnit) -> bool:
    """Return True if a table cell sits beneath a prior-performance column header or row label."""
    if u.row is None or u.col is None or not (0 <= u.block < len(doc.blocks)):
        return False
    blk = doc.blocks[u.block]
    if blk.get("kind") != "table":
        return False
    rows = blk.get("rows") or ()
    for r_idx in range(min(u.row, 13)):
        if r_idx >= len(rows):
            break
        row = rows[r_idx] or ()
        if u.col < len(row):
            cell = row[u.col]
            txt = (cell.get("text") if isinstance(cell, dict) else str(cell or "")) or ""
            if txt and _PERF_CUE_RE.search(re.sub(r"\s+", "", txt)):
                return True
    if u.row < len(rows) and rows[u.row]:
        cell0 = rows[u.row][0]
        txt0 = (cell0.get("text") if isinstance(cell0, dict) else str(cell0 or "")) or ""
        if txt0 and _PERF_CUE_RE.search(re.sub(r"\s+", "", txt0)):
            return True
    return False


_KV_ORG_CARD_NAME_RE = re.compile(r"^\s*(?:单位)?名\s*称\s*[：:]\s*([^\n]+)")


def _unwrap_kv_org_card_span(span: Span) -> Span:
    """Slice verbatim org name from multi-line KV card cell ('名称:XXX\\n地址:...')."""
    if span.block_end is not None or not span.text:
        return span
    m = _KV_ORG_CARD_NAME_RE.match(span.text)
    if not m:
        return span
    raw_val = m.group(1)
    val = raw_val.strip()
    if not val:
        return span
    lead = len(raw_val) - len(raw_val.lstrip())
    s_off = m.start(1) + lead
    return Span(
        text=val,
        block=span.block,
        char_start=span.char_start + s_off,
        char_end=span.char_start + s_off + len(val),
        row=span.row,
        col=span.col,
    )


def iter_labeled(
    doc: Document,
    labels: list[str],
    *,
    skip_horizontal_table_headers: bool = False,
    unwrap_org: bool = False,
    exclude_perf: bool = False,
):
    """Yield candidate labeled Span objects in document order (inline -> KV tables -> block pairs)."""
    eligible_blocks = _eligible_buyer_block_indices(doc) if exclude_perf else None
    alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
    sep = r"\s*[：:]\s*"
    inline = re.compile(rf"(?:^|[\s　，,；;。）)】\].、0-9\u2460-\u2473])(?:{alt}){sep}")
    for u in doc.units():
        if eligible_blocks is not None and u.block not in eligible_blocks:
            continue
        for m in inline.finditer(u.text):
            if exclude_perf and (_has_prior_perf_before(u, m.start()) or _table_cell_in_perf_column(doc, u)):
                continue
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
    exact_colon = re.compile(rf"^{_OPT_LABEL_NUM_RE}(?:{alt})[：:]$")
    for b in doc.blocks:
        if b["kind"] != "table":
            continue
        if eligible_blocks is not None and b["index"] not in eligible_blocks:
            continue
        pgrid = DOMTableGridParser.parse_block(doc, b["index"])
        for r_idx, _, lcell, vcell in KvTableReader.iter_kv_pairs(pgrid, skip_horizontal_headers=skip_horizontal_table_headers):
            if exclude_perf:
                row_txt = " ".join((c.text if hasattr(c, "text") else str(c or "")) for c in pgrid.rows[r_idx]) if r_idx < len(pgrid.rows) else ""
                if _PERF_CUE_RE.search(row_txt):
                    continue
            if exact.match(re.sub(r"[\s\u3000]+", "", lcell.text)):
                yield _unwrap_kv_org_card_span(vcell.span)
    for idx in range(len(doc.blocks) - 1):
        cur = doc.blocks[idx]
        if cur["kind"] == "table":
            continue
        if eligible_blocks is not None and cur["index"] not in eligible_blocks:
            continue
        if not exact_colon.match(re.sub(r"[\s\u3000]+", "", cur.get("text", ""))):
            continue
        blanks_skipped = 0
        for off in range(1, 4):
            if idx + off >= len(doc.blocks):
                break
            nxt_b = doc.blocks[idx + off]
            if nxt_b["kind"] == "table":
                break
            raw_nxt = nxt_b.get("text", "")
            if not raw_nxt.strip():
                blanks_skipped += 1
                if blanks_skipped > 2:
                    break
                continue
            cand = _first_nonempty_line_span(raw_nxt, nxt_b["index"])
            if cand is None or _CROSS_BLOCK_LABEL_REJECT_RE.match(cand.text):
                break
            yield cand
            break


UNIT_RATE_PREFIX_RE = re.compile(
    r"(?:(?:年|综合|固定|控制)?单价(?:\s*(?:总价|合计|汇总|总计|小计))?(?:报价)?|费率|下浮率|折扣率|优惠率|让利率|报价率|取费率|收费率|得分|评标得分)\s*(?:[：:]|(?:人民币|￥|¥)?\s*[0-9])"
)
UNIT_RATE_COMPOUND_TOTAL_RE = re.compile(r"单价\s*(?:总价|合计|汇总|总计|小计|报价)")
EXPLICIT_TOTAL_PRICE_LABEL_RE = re.compile(
    r"(?:总价|合计|总报价|中标总价|成交总价)\s*[：:]\s*([^\n，,；;]+)"
)
_REAGENT_CONSUMABLE_CUE_RE = re.compile(
    r"试剂|耗材|体外诊断|检测试剂|检验试剂|化验|试纸|血透|人份|测试|样本|检测|生物制剂"
)
_EMALL_SMALL_ORDER_RE = re.compile(
    r"网上超市|电子卖场|协议供货|商城直购|政采云超市|徽采商城|徽采云|竞价超市|定点直购|电子商城|网上商城"
)
EMALL_STRONG_TITLE_RE = re.compile(
    r"网上超市|电子卖场|政采云超市|徽采商城|徽采云|商城直购|定点直购|竞价超市|电子商城|网上商城"
)


def extract_emall_method(title: str | None) -> str | None:
    """Return 'e_mall' when title strongly identifies an e-mall / direct-purchase platform."""
    if title and EMALL_STRONG_TITLE_RE.search(title):
        return "e_mall"
    return None


def is_reagent_sub_1k_unit_price(money_obj: dict | None, text: str) -> bool:
    """Classify non-e-mall sub-1000 CNY reagent/consumable awards as per-unit prices."""
    if not isinstance(money_obj, dict) or money_obj.get("currency") != "CNY":
        return False
    if _EMALL_SMALL_ORDER_RE.search(text or "") or not _REAGENT_CONSUMABLE_CUE_RE.search(text or ""):
        return False
    try:
        from decimal import Decimal
        val = Decimal(str(money_obj.get("value")))
        return Decimal(0) < val < Decimal(1000)
    except Exception:
        return False


def is_implausible_service_budget(money_obj: dict | None, title: str, max_price_obj: dict | None = None) -> bool:
    """Delegate >= 500M CNY ancillary total-investment guard to the shared SDK NoticeAmountSlotPolicy."""
    from miaoqia.sdk.canon.amount_policy import is_implausible_service_budget as _sdk_is_implausible

    return _sdk_is_implausible(money_obj, title, max_price_obj)


def block_clause_prefix_before_span(doc: Document, span: Span, max_chars: int = 36) -> str:
    """Return the immediate clause prefix before span within its own block/cell for unit-rate disambiguation."""
    if getattr(span, "block_end", None) is not None or not (0 <= span.block < len(doc.blocks)):
        return ""
    blk = doc.blocks[span.block]
    text: str | None = None
    if blk.get("kind") == "table":
        r_i, c_i = getattr(span, "row", None), getattr(span, "col", None)
        rows = blk.get("rows") or []
        if r_i is not None and c_i is not None and 0 <= r_i < len(rows) and 0 <= c_i < len(rows[r_i]):
            text = rows[r_i][c_i].get("text")
    else:
        text = blk.get("text")
    if not isinstance(text, str) or span.char_start <= 0 or span.char_start > len(text):
        return ""
    raw_prefix = text[max(0, span.char_start - max_chars) : span.char_start]
    return re.split(r"[\n，,；;。（(]", raw_prefix)[-1]


def is_unit_rate_price(
    text: str,
    end_pos: int | None = None,
    *,
    header: str = "",
    block_prefix: str = "",
) -> bool:
    """Return True if a money span, clause prefix, or header denotes a unit rate (e.g. 6元/KWh, 单价合计：20720元)."""
    if header and ("单价" in header or "元/" in header):
        return True
    ctx_text = f"{block_prefix}{text}" if block_prefix else text
    has_explicit_total = bool(
        EXPLICIT_TOTAL_PRICE_LABEL_RE.search(UNIT_RATE_COMPOUND_TOTAL_RE.sub("", ctx_text))
    )
    if UNIT_RATE_PREFIX_RE.search(ctx_text) and not has_explicit_total:
        return True
    if end_pos is not None and 0 <= end_pos <= len(text):
        if UNIT_RATE_SUFFIX_RE.match(text[end_pos:]):
            return True
    return False if has_explicit_total else bool(UNIT_RATE_INLINE_RE.search(ctx_text))


def has_strong_body_termination(doc: Document) -> tuple[str, Span] | None:
    """Detect unambiguous termination/void/failed-bid declarations in amendment-titled notices."""
    head_text = ""
    for hb in doc.blocks:
        if hb["kind"] == "table":
            continue
        t = (hb.get("text") or "").strip()
        if t:
            head_text = t.splitlines()[0].strip()
            break
    is_pause_titled = ("暂停" in head_text) and not any(
        w in head_text for w in ("终止", "废标", "流标", "作废", "取消", "失败")
    )
    non_table_blocks = [b for b in doc.blocks if b["kind"] != "table"]
    for pos, b in enumerate(non_table_blocks):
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
                    if (
                        is_pause_titled
                        and pat is BODY_TERMINATION_PATTERNS[0][1]
                        and ("的原因" in m.group(0) or "理由" in m.group(0))
                        and "更正事项" not in m.group(0)
                        and "变更事项" not in m.group(0)
                    ):
                        reason_tail = text[offset_base + m.end() :]
                        if pos + 1 < len(non_table_blocks):
                            reason_tail = f"{reason_tail}\n{non_table_blocks[pos + 1].get('text', '')}"
                        if not any(w in reason_tail for w in ("终止", "废标", "流标", "作废", "失败")):
                            continue
                    start = offset_base + m.start()
                    end = offset_base + m.end()
                    return ending_kind, unit.span(start, end)
    return None


def _iter_lines_with_offsets(text: str):
    offset = 0
    for raw in text.splitlines(keepends=True):
        yield offset, raw.rstrip("\r\n")
        offset += len(raw)



def sanitize_lot_name(raw: str | None) -> str | None:
    """Filter out checkbox policy lines, placeholders, and contract-fulfillment clauses leaked as lot names."""
    from miaoqia.sdk.canon import is_junk_lot_name

    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or PLACEHOLDER_TEXT.fullmatch(s) or is_junk_lot_name(s):
        return None
    if _JUNK_LOT_NAME_PREFIX_RE.match(s) or _JUNK_LOT_NAME_CLAUSE_RE.search(s):
        return None
    return s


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


def extract_lot_key_from_title_single(title_text: str) -> str | None:
    """Return normalized lot key ONLY when title names a single unambiguous lot (never '一包、二包')."""
    if not title_text:
        return None
    if (am := ALPHANUM_LOT_CODE_RE.search(title_text)):
        return am.group(1)
    keys: list[str] = []
    for m in TITLE_LOT_RE.finditer(title_text):
        raw = next((g for g in m.groups() if g), None)
        if not raw:
            continue
        k = str(CN_NUM[raw]) if raw in CN_NUM else (str(int(raw)) if raw.isdigit() else raw.upper())
        if k not in keys:
            keys.append(k)
    return keys[0] if len(keys) == 1 else None


def extract_project_code(doc: Document) -> Span | None:
    code = narrow_code_span(doc.find_labeled(PROJECT_CODE_LABELS, skip_horizontal_table_headers=True))
    if valid_code(code):
        return code
    for unit in doc.units():
        if match := BRACKETED_CODE.search(unit.text):
            span = narrow_code_span(unit.span(*match.span(1)))
            if valid_code(span):
                return span
    return narrow_code_span(extract_title_bracket_project_code(doc))


def section_org(doc: Document, start_pat: str, stop_pat: str) -> Span | None:
    """CCGP “采购人信息 / 代理机构信息” 小节中的 “名 称：X”。"""
    start_re = re.compile(start_pat)
    stop_re = re.compile(stop_pat)
    name_re = re.compile(r"^\s*(?:单位)?名\s*称[：:]\s*(\S.{1,80}?)\s*$")
    name_colon_re = re.compile(rf"^{_OPT_LABEL_NUM_RE}(?:单位)?名\s*称[：:]$")
    in_section = False
    for idx, b in enumerate(doc.blocks):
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
            elif name_colon_re.match(re.sub(r"[\s\u3000]+", "", text)):
                blanks_skipped = 0
                for off in range(1, 4):
                    if idx + off >= len(doc.blocks):
                        break
                    nxt_b = doc.blocks[idx + off]
                    if nxt_b["kind"] == "table":
                        break
                    raw_nxt = nxt_b.get("text", "")
                    if not raw_nxt.strip():
                        blanks_skipped += 1
                        if blanks_skipped > 2:
                            break
                        continue
                    if stop_re.search(raw_nxt):
                        break
                    raw_cand = _first_nonempty_line_span(raw_nxt, nxt_b["index"])
                    if raw_cand is None or _CROSS_BLOCK_LABEL_REJECT_RE.match(raw_cand.text):
                        break
                    cand = clean_org_span(raw_cand)
                    if cand is not None:
                        return cand
                    break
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


_OBJECTION_DEPT_LABELS = [
    "异议受理部门",
    "异议受理单位",
    "异议受理机构",
    "异议接收部门",
    "质疑受理部门",
    "投诉受理部门",
]
_NON_BUYER_OBJECTION_ORG_CUES = (
    "监督", "监管", "财政局", "财政厅", "财政部", "发改", "发展和改革", "住建", "住房和城乡",
    "交通运输局", "交通运输厅", "交通运输委", "水利局", "水利厅", "水务", "农业农村",
    "政务服务", "公共资源交易", "交易中心", "纪检", "监察", "审计", "招标代理", "代理机构",
    "招投标管理", "招标办", "采购办",
)
_CORP_WITH_DEPT_TAIL_RE = re.compile(
    r"^(.*?(?:有限责任公司|股份有限公司|集团有限公司|有限公司|集团公司|集团))"
    r"(?:[（(][^）)\n]{1,16}[）)])?(?:[\s\-/]*[一-龥A-Za-z0-9]{1,12}(?:部|室|科|处|办|办公室|中心|小组))?$"
)
_CORP_SUFFIXES = ("有限责任公司", "股份有限公司", "集团有限公司", "有限公司", "集团公司", "集团")


def extract_objection_dept_corporate_buyer(
    doc: Document,
    *,
    agency_text: str | None = None,
) -> Span | None:
    """Last-resort buyer fallback from 异议受理部门 when it identifies a corporate owner (not gov/agency)."""
    ag_norm = clean_org_name(agency_text) if agency_text else ""
    for raw_cand in iter_labeled(doc, _OBJECTION_DEPT_LABELS, skip_horizontal_table_headers=True):
        if raw_cand.block_end is not None:
            continue
        txt = raw_cand.text
        if not txt or any(c in txt for c in _NON_BUYER_OBJECTION_ORG_CUES):
            continue
        sub_span = raw_cand
        if (m := _CORP_WITH_DEPT_TAIL_RE.match(txt.strip())) and m.group(1):
            corp_raw = m.group(1)
            off = txt.find(corp_raw)
            if off >= 0:
                sub_span = Span(
                    text=corp_raw,
                    block=raw_cand.block,
                    char_start=raw_cand.char_start + off,
                    char_end=raw_cand.char_start + off + len(corp_raw),
                    row=raw_cand.row,
                    col=raw_cand.col,
                )
        cleaned = clean_org_span(sub_span)
        if cleaned is None:
            continue
        if is_buyer_header_noise(cleaned.text) or any(c in cleaned.text for c in _NON_BUYER_OBJECTION_ORG_CUES):
            continue
        if len(cleaned.text.strip().encode("utf-8")) > MAX_ORG_NAME_BYTES:
            continue
        if not cleaned.text.endswith(_CORP_SUFFIXES):
            continue
        if ag_norm:
            cand_norm = clean_org_name(cleaned.text)
            if cand_norm and (cand_norm == ag_norm or cand_norm in ag_norm or ag_norm in cand_norm):
                continue
        return cleaned
    return None


def _strip_arrow_prefix(doc: Document, s: Span | None) -> Span | None:
    if s is not None and "->" in s.text and s.block_end is None:
        prefix = next((seg.strip() for seg in s.text.split("->") if seg.strip()), "")
        if not prefix:
            return None
        start = s.text.find(prefix)
        sub = Span(
            text=prefix,
            block=s.block,
            char_start=s.char_start + start,
            char_end=s.char_start + start + len(prefix),
            row=s.row,
            col=s.col,
        )
        if doc.quote(sub.locator()) == sub.text:
            return sub
    return s


def extract_buyer_and_agency(doc: Document, *, title_text: str = "") -> tuple[Span | None, Span | None]:
    """Extract (buyer, agency), guarding prior-performance blocks and routing non-self-procurement centers to agency."""
    explicit_agency = extract_agency(doc)
    deferred_center: Span | None = None
    weak_fallback: Span | None = None

    def _consider(raw: Span | None) -> Span | None:
        nonlocal deferred_center, weak_fallback
        found = clean_org_span(_strip_arrow_prefix(doc, raw))
        if found is None or is_buyer_header_noise(found.text) or len(found.text.strip().encode("utf-8")) > MAX_ORG_NAME_BYTES:
            return None
        if is_trading_center_or_gov_proc_center(found.text) and not _is_center_self_procurement_title(title_text, found.text):
            if deferred_center is None:
                deferred_center = found
            return None
        if has_real_org_suffix(found.text):
            return found
        if weak_fallback is None:
            weak_fallback = found
        return None

    for raw_cand in iter_labeled(doc, BUYER_LABELS, skip_horizontal_table_headers=True, unwrap_org=True, exclude_perf=True):
        if (hit := _consider(raw_cand)) is not None:
            return hit, explicit_agency or deferred_center
    sec = section_org(doc, r"采购人信息|招标人信息|采购单位信息|招标单位信息", r"代理机构信息|集中采购(?:实施)?机构信息|项目联系方式|联系方法")
    if (hit := _consider(sec)) is not None:
        return hit, explicit_agency or deferred_center
    if (hit := _consider(_extract_heading_next_line_buyer(doc))) is not None:
        return hit, explicit_agency or deferred_center
    if (hit := _consider(extract_narrative_buyer(doc))) is not None:
        return hit, explicit_agency or deferred_center
    for raw_cand in iter_labeled(doc, ["需求单位"], skip_horizontal_table_headers=True, unwrap_org=True, exclude_perf=True):
        if (hit := _consider(raw_cand)) is not None:
            return hit, explicit_agency or deferred_center
    return weak_fallback, explicit_agency or deferred_center


def extract_buyer(doc: Document, *, title_text: str = "") -> Span | None:
    buyer, _ = extract_buyer_and_agency(doc, title_text=title_text)
    return buyer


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
    eligible = _eligible_buyer_block_indices(doc)
    for pat in (_NARRATIVE_BUYER_RE, _ENTRUSTED_BUYER_RE):
        for unit in doc.units():
            if unit.block not in eligible:
                continue
            for m in pat.finditer(unit.text):
                if _has_prior_perf_before(unit, m.start()) or _table_cell_in_perf_column(doc, unit):
                    continue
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
    r"[\s\u3000，,；;。]\s*(阅读次数|浏览次数|[一-龥（）()A-Za-z0-9]{2,12})\s*[：:]"
)
_NEXT_SECTION_HEADING_RE = re.compile(r"[。；;]\s*[一二三四五六七八九十]+[、.．]")
_EXPLICIT_MONEY_MATCH_RE = re.compile(
    r"(?:人民币|￥|¥|RMB)?\s*(?<![0-9.])([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*"
    r"(?:\(\s*(?:人民币)?\s*(亿元|万元|元)\s*\)|(亿元|万元|元))"
)
_PLAIN_NUMBER_MATCH_RE = re.compile(
    r"^(?:共|约|人民币|￥|¥|RMB|包\s*[0-9一二三四五六七八九十A-Za-z]+\s*[-—:：]\s*|第\s*[0-9一二三四五六七八九十]+\s*[包标段]\s*[-—:：]\s*)*"
    r"(?<![0-9.])([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)(?=$|[\s(（，,。；;/]|亿元|万元|元|人民币|%)"
)
_EXPLICIT_UNITS = ("亿元", "万元", "元")


def _has_qual_threshold_fwd(text: str) -> bool:
    s = text.lstrip()
    if not s:
        return False
    if s.startswith(("及以上", "以上", "及以下", "以下", "以内")):
        return True
    if s[0] in ("~", "～", "至", "-"):
        rest = s[1:].lstrip()
        return bool(rest and rest[0].isdigit())
    return False
_AFTER_NUM_EXPLICIT_UNIT_RE = re.compile(r"^\s*(?:\(\s*(?:人民币)?\s*(?:亿元|万元|元)\s*\)|亿元|万元|元)")
_INLINE_LOT_ALLOC_RE = re.compile(
    r"(?:^|[\s(（，,;；。.:：其中各包分包及、])\s*"
    r"(?:第?\s*([一二三四五六七八九十0-9]+|[A-Za-z])\s*[包标]段?|包\s*([一二三四五六七八九十0-9]+|[A-Za-z]))"
    r"\s*(?:预算(?:金额)?|最高限价|控制价)?\s*[：:为—\-]?\s*"
)


def _norm_alloc_lot_key(raw: str) -> str:
    s = (raw or "").strip()
    if s in CN_NUM:
        return str(CN_NUM[s])
    if s.isdigit():
        return str(int(s))
    return s.upper()


def extract_multi_lot_allocations(
    unit: TextUnit,
    tail_start: int,
    tail_end: int,
    header_unit: str | None = None,
) -> list[tuple[str, Span, str | None]]:
    """Extract verbatim per-lot money spans when a line contains >= 2 explicit lot allocations."""
    raw_tail = unit.text[tail_start:tail_end]
    if not raw_tail:
        return []
    norm_tail = raw_tail.replace("，", ",").replace("（", "(").replace("）", ")")
    matches = list(_INLINE_LOT_ALLOC_RE.finditer(norm_tail))
    if len(matches) < 2:
        return []
    allocs: list[tuple[str, Span, str | None]] = []
    seen_keys: set[str] = set()
    for idx, lm in enumerate(matches):
        tok = lm.group(1) or lm.group(2) or ""
        lk = _norm_alloc_lot_key(tok)
        seg_s = lm.end()
        seg_e = matches[idx + 1].start() if idx + 1 < len(matches) else len(norm_tail)
        seg = norm_tail[seg_s:seg_e]
        lstrip_len = len(seg) - len(seg.lstrip())
        seg_clean = seg.lstrip()
        if (mm := _EXPLICIT_MONEY_MATCH_RE.match(seg_clean)):
            ms_rel = seg_s + lstrip_len + mm.start()
            me_rel = seg_s + lstrip_len + mm.end()
            if not is_unit_rate_price(raw_tail, me_rel):
                sp = unit.span(tail_start + ms_rel, tail_start + me_rel)
                if parse_money(sp.text) is not None and lk not in seen_keys:
                    seen_keys.add(lk)
                    allocs.append((lk, sp, None))
        elif header_unit is not None and (pm := _PLAIN_NUMBER_MATCH_RE.match(seg_clean)):
            ms_rel = seg_s + lstrip_len + pm.start(1)
            me_rel = seg_s + lstrip_len + pm.end(1)
            if not is_unit_rate_price(raw_tail, me_rel):
                sp = unit.span(tail_start + ms_rel, tail_start + me_rel)
                if parse_money(sp.text, default_unit=header_unit) is not None and lk not in seen_keys:
                    seen_keys.add(lk)
                    allocs.append((lk, sp, header_unit))
    return allocs if len(allocs) >= 2 else []


def extract_single_lot_allocation_span(
    unit: TextUnit,
    tail_start: int,
    tail_end: int,
    header_unit: str | None,
    target_lot_key: str | None,
) -> tuple[Span | None, str | None]:
    """Slice exact sub-lot money Span when a single-lot title sees >=2 explicit lot allocations."""
    if not target_lot_key:
        return None, None
    want = _norm_alloc_lot_key(target_lot_key)
    for lk, sp, u in extract_multi_lot_allocations(unit, tail_start, tail_end, header_unit):
        if lk == want:
            return sp, u
    return None, None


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
            m_plain = re.match(r"^\s*[-—:：]?\s*(?:人民币|￥|¥|RMB)?\s*(?<![0-9.])([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*(?=$|[,;；。\s(])", seg_norm)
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
    target_lot_key: str | None = None,
) -> tuple[Span | None, str | None]:
    raw_tail = unit.text[tail_start:tail_end]
    if not raw_tail:
        return None, None
    if target_lot_key:
        lot_sp, lot_unit = extract_single_lot_allocation_span(
            unit, tail_start, tail_end, header_unit, target_lot_key,
        )
        if lot_sp is not None:
            return lot_sp, lot_unit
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
                    eff_unit = None if any(u in sub.text for u in _EXPLICIT_UNITS) else header_unit
                    return sub, eff_unit

    full_span = unit.span(tail_start, tail_end)
    if not is_unit_rate_price(raw_tail) and parse_money(full_span.text) is not None:
        return full_span, None
    return None, None


_QUAL_THRESHOLD_BACK_RE = re.compile(
    r"(?:完成过|类似业绩|业绩|单项合同|合同额|不低于|不少于|超过|达到)\S{0,10}$"
)


def find_labeled_money(
    doc: Document,
    labels: list[str],
    *,
    allow_multi_lot: bool = False,
    allow_next_block: bool = False,
    target_lot_key: str | None = None,
) -> tuple[Span | None, str | None]:
    """查找带可选括号单位（如“预算金额（元）：”）的金额字段；仅当取值无显式单位时返回 default_unit。"""
    if not labels:
        return None, None
    alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
    inline = re.compile(
        rf"(?:^|[\s\u3000，,；;。）)】\].、0-9\u2460-\u2473(（【\[]|其中|(?:本项目|本标段|本包|相应)(?:的)?)"
        rf"(?:{alt})\s*(?:"
        rf"[（(]\s*(?:最高限额|暂估价|控制价|不含税|含税|人民币\s*[/／]?\s*|单位\s*[：:]\s*)?(亿元|万元|元|人民币)?\s*(?:[/／]\s*人民币)?\s*[)）]"
        rf"|[（(][^（）()\n]{{1,24}}[)）]"
        rf")?"
        rf"(?:\s*[：:]|\s*(?:约为?|共计|共|为)\s*(?=(?:人民币|￥|¥|RMB)?\s*[0-9])|\s*(?=(?:人民币|￥|¥|RMB)?\s*(?<![0-9.])[0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*(?:亿元|万元|元)))"
    )
    for unit in doc.units():
        for m in inline.finditer(unit.text):
            raw_unit = m.group(1)
            header_unit = raw_unit if raw_unit in ZH_UNITS else None
            back_ctx = unit.text[max(0, m.start() - 20) : m.start()]
            if _QUAL_THRESHOLD_BACK_RE.search(back_ctx):
                continue
            start = m.end()
            while start < len(unit.text) and unit.text[start] in " \t\u3000":
                start += 1
            if start < len(unit.text) and unit.text[start] == "\n":
                # Advance past empty rest-of-line to next non-empty line within same block when it starts with a lot marker.
                nl_pos = start
                while nl_pos < len(unit.text) and unit.text[nl_pos] in " \t\u3000\r\n":
                    nl_pos += 1
                if nl_pos < len(unit.text) and (allow_multi_lot or target_lot_key) and _MULTI_LOT_MARKER_RE.match(unit.text[nl_pos:]):
                    start = nl_pos
            end = len(unit.text)
            for nxt in _NEXT_LABELED_FIELD_RE.finditer(unit.text, start):
                lbl_tok = (nxt.group(1) or "").strip()
                if (allow_multi_lot or target_lot_key) and _MULTI_LOT_MARKER_RE.match(lbl_tok):
                    continue
                seg = unit.text[start : nxt.start()]
                if (seg.count("（") + seg.count("(")) <= (seg.count("）") + seg.count(")")):
                    end = nxt.start()
                    break
            if (sec_m := _NEXT_SECTION_HEADING_RE.search(unit.text, start, end)) is not None:
                end = sec_m.start()
            if 0 <= (nl := unit.text.find("\n", start)) < end:
                end = nl
            while start < end and unit.text[start] in " \t\u3000":
                start += 1
            while end > start and unit.text[end - 1] in " \t\u3000。；;，,":
                end -= 1
            if end > start:
                found, eff_unit = _narrow_money_span(
                    unit, start, end, header_unit,
                    allow_multi_lot=allow_multi_lot,
                    target_lot_key=target_lot_key,
                )
                if found is not None:
                    fwd_ctx = unit.text[found.char_end : min(len(unit.text), found.char_end + 12)]
                    if _has_qual_threshold_fwd(fwd_ctx):
                        continue
                    return found, eff_unit
            elif allow_next_block and unit.row is None:
                blanks_skipped = 0
                for off in range(1, 4):
                    if unit.block + off >= len(doc.blocks):
                        break
                    nxt_blk = doc.blocks[unit.block + off]
                    if nxt_blk.get("kind") == "table":
                        break
                    ntext = nxt_blk.get("text", "")
                    if not ntext.strip():
                        blanks_skipped += 1
                        if blanks_skipped > 2:
                            break
                        continue
                    line_sp = _first_nonempty_line_span(ntext, nxt_blk["index"])
                    if line_sp is None:
                        break
                    is_lot_line = bool(_MULTI_LOT_MARKER_RE.match(line_sp.text.strip()))
                    if not is_lot_line and _CROSS_BLOCK_LABEL_REJECT_RE.match(line_sp.text):
                        break
                    if is_lot_line and allow_multi_lot and not target_lot_key:
                        # If a subsequent non-empty block also starts with a lot marker, let lot-sum
                        # derive the full multi-lot total instead of returning only Lot 1's money.
                        nunit_chk = TextUnit(ntext, nxt_blk["index"])
                        if len(extract_multi_lot_allocations(nunit_chk, line_sp.char_start, line_sp.char_end, header_unit)) < 2:
                            has_sibling_lot = False
                            for sib_off in range(1, 4):
                                si = unit.block + off + sib_off
                                if si >= len(doc.blocks):
                                    break
                                sblk = doc.blocks[si]
                                if sblk.get("kind") == "table":
                                    break
                                stxt = (sblk.get("text") or "").strip()
                                if not stxt:
                                    continue
                                if _MULTI_LOT_MARKER_RE.match(stxt):
                                    has_sibling_lot = True
                                break
                            if has_sibling_lot:
                                break
                    nunit = TextUnit(ntext, nxt_blk["index"])
                    found, eff_unit = _narrow_money_span(
                        nunit,
                        line_sp.char_start,
                        line_sp.char_end,
                        header_unit,
                        allow_multi_lot=allow_multi_lot,
                        target_lot_key=target_lot_key,
                    )
                    if found is not None:
                        fwd_ctx = ntext[found.char_end : min(len(ntext), found.char_end + 12)]
                        if _has_qual_threshold_fwd(fwd_ctx):
                            break
                        return found, eff_unit
                    break

    exact_table = re.compile(
        rf"^\s*(?:\d+\s*[.．、]?\s*)?(?:{alt})\s*(?:[（(]\s*(?:最高限额|暂估价|控制价|不含税|含税|人民币\s*[/／]?\s*|单位\s*[：:]\s*)?(亿元|万元|元|人民币)?\s*(?:[/／]\s*(?:人民币|控制价|不含税|含税))?\s*[)）])?\s*[：:]?\s*$"
    )
    for b in doc.blocks:
        if b["kind"] != "table":
            continue
        pgrid = DOMTableGridParser.parse_block(doc, b["index"])
        for _, _, cell, val_cell in KvTableReader.iter_kv_pairs(pgrid):
            compact = re.sub(r"\s+", "", cell.text).rstrip("：:")
            tm = exact_table.fullmatch(compact)
            if not tm:
                continue
            raw_unit = tm.group(1)
            header_unit = raw_unit if raw_unit in ZH_UNITS else (
                "亿元" if "亿元" in compact else ("万元" if "万元" in compact else ("元" if "元" in compact else None))
            )
            val = val_cell.span
            eff_unit = None if any(u in val.text for u in _EXPLICIT_UNITS) else header_unit
            if not is_unit_rate_price(val.text, header=cell.text) and parse_money(val.text, default_unit=eff_unit) is not None:
                return val, eff_unit
    return None, None


def extract_agency(doc: Document) -> Span | None:
    raw = doc.find_labeled(AGENCY_LABELS)
    if raw is not None:
        found = clean_org_span(_unwrap_kv_org_card_span(raw))
        if found is not None:
            return found
    return section_org(doc, r"(?:采购|招标)?代理机构信息|集中采购(?:实施)?机构信息", r"项目联系方式|联系方法|采购人信息|招标人信息")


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


def _iter_labeled_published_spans(doc: Document, labels: list[str]):
    if not labels:
        return
    primary = doc.find_labeled(labels)
    if primary is not None:
        yield primary
    alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
    pat = re.compile(
        rf"(?:^|[\s\u3000，,；;。）)】\].、0-9(（【\[])(?:{alt})\s*[：:]\s*([^\n\]】]{{4,60}})"
    )
    for u in doc.units():
        for m in pat.finditer(u.text):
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
                yield u.span(s, e)


def extract_published_at(
    doc: Document,
    ctx: ExtractionContext,
    *,
    extra_labels: list[str] | None = None,
) -> dict | None:
    tier1_labels = list(extra_labels or []) + PRIMARY_PUBLISHED_LABELS
    for cand in _iter_labeled_published_spans(doc, tier1_labels):
        if (inst := ctx.instant(cand)) is not None:
            return inst

    sig_span = signature_date(doc)
    sig_inst = ctx.instant(sig_span) if sig_span is not None else None
    for cand in _iter_labeled_published_spans(doc, SECONDARY_PUBLISHED_LABELS):
        if _PUBLICITY_RANGE_RE.search(cand.text):
            continue
        if (inst := ctx.instant(cand)) is not None:
            if sig_inst is not None and str(inst.get("value") or "") > str(sig_inst.get("value") or ""):
                return sig_inst
            return inst
    return sig_inst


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
_USCC_STOP_HEADINGS = (
    "采购人信息", "招标人信息", "代理机构信息", "采购代理机构", "招标代理机构",
    "供应商信息", "中标人", "成交人", "候选人", "项目联系方式", "联系方法",
    "地址：", "地址:", "开户行", "银行账号", "账号：", "账号:",
)
_ROLE_BOUNDARY_PREFIXES = (
    "名称", "单位名称", "采购人", "招标人", "代理机构", "采购代理", "招标代理",
    "供应商", "中标人", "成交人", "候选人", "第",
)


def _find_uscc_stop_pos(text: str) -> int | None:
    best: int | None = None
    for tok in _USCC_STOP_HEADINGS:
        pos = text.find(tok)
        if pos >= 0 and (best is None or pos < best):
            best = pos
    return best


def _is_role_boundary_label(compact_label: str) -> bool:
    if not compact_label:
        return False
    if compact_label.startswith(_ROLE_BOUNDARY_PREFIXES[:-1]):
        return True
    return len(compact_label) >= 2 and compact_label[0] == "第" and compact_label[1] in "一二三四五六七八九十0123456789"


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
            for nr in range(span.row + 1, min(len(grid), span.row + 5)):
                if span.col >= len(grid[nr]):
                    break
                if len(row_cells) == 4 and span.col == 3:
                    left_c = grid[nr][0]
                    left_compact = re.sub(r"\s+", "", left_c.text) if left_c is not None else ""
                    if _is_role_boundary_label(left_compact):
                        break
                lbl_c, val_c = grid[nr][lbl_col_cand], grid[nr][span.col]
                lbl_compact = re.sub(r"\s+", "", lbl_c.text) if lbl_c is not None else ""
                if _is_role_boundary_label(lbl_compact):
                    break
                if lbl_c is not None and val_c is not None and re.search(_USCC_LABEL_PART, lbl_c.text):
                    raw_vt = rows[val_c.row][val_c.col]["text"]
                    if _try_attach(val_c.block, raw_vt, 0, len(raw_vt), val_c.row, val_c.col, require_label=False):
                        return True
        return False

    blk = doc.blocks[span.block]
    blk_text = blk.get("text", "")
    tail = blk_text[span.char_end:]
    stop_pos = _find_uscc_stop_pos(tail)
    lim = span.char_end + (stop_pos if stop_pos is not None else min(len(tail), 220))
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
        if _find_uscc_stop_pos(ntext) is not None and not _LABELED_USCC_RE.search(ntext):
            break
        if _try_attach(nxt_idx, ntext, 0, min(len(ntext), 240)):
            return True
        if _find_uscc_stop_pos(ntext) is not None:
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
        detected = detect_raw_procurement_category_label(val)
        if detected is not None:
            raw_cat = detected
            break
    if raw_cat is None:
        title_cat = normalize_procurement_category(None, title_text, subject_categories)
        if title_cat is not None:
            return title_cat
        hay = "\n".join(u.text for u in doc.units())[:4000]
        raw_cat = detect_body_procurement_category(hay)
    return normalize_procurement_category(raw_cat, title_text, subject_categories)


_NATIONAL_URL_AREA_RE = re.compile(r"/information/(?:deal/)?html/[ab]/([1-6]\d{5})(?:/|\b|[?#.])")


def find_approval_code_span(doc: Document) -> Span | None:
    """Locate structured 投资项目代码 / 审批核准备案项目代码 for project-level region resolution."""
    for raw in iter_labeled(
        doc,
        ["投资项目代码", "投资项目统一代码", "审批核准备案项目代码", "项目统一代码"],
        skip_horizontal_table_headers=True,
    ):
        if raw.text and resolve_region_from_project_code(raw.text):
            return raw
    return None


def resolve_fallback_location(
    doc: Document,
    ctx: ExtractionContext,
    *,
    loc_span: Span | None,
    project_code_span: Span | None,
    title_span: Span | None,
    source_area_span: Span | None = None,
    approval_code_span: Span | None = None,
    confidence: float = 0.9,
    method: str = "rule",
) -> dict | None:
    """Resolve notice location from explicit span, approval/project code, portal metadata, or source_url."""
    if loc_span is not None:
        if (loc := ctx.region(loc_span, confidence=confidence, method=method)) is not None:
            return loc
    if approval_code_span is not None and approval_code_span.text:
        if code := resolve_region_from_project_code(approval_code_span.text):
            return {"code": code, "prov": ctx.prov(approval_code_span, confidence=min(confidence, 0.85), method=method)}
    if project_code_span is not None and project_code_span.text:
        if code := resolve_region_from_project_code(project_code_span.text):
            return {"code": code, "prov": ctx.prov(project_code_span, confidence=min(confidence, 0.85), method=method)}
    if source_area_span is not None:
        if (loc := ctx.region(source_area_span, confidence=confidence, method=method)) is not None:
            return loc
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
        from miaoqia.sdk.fingerprint import is_ndrc_approval_code
        if is_ndrc_approval_code(code.text):
            fact.setdefault("approval_code", ctx.text(code))
            code = None
        else:
            fact["project_code"] = ctx.text(code)
    buyer_span, agency_span = extract_buyer_and_agency(doc, title_text=(title_span.text if title_span is not None else ""))
    if buyer_span is not None:
        fact["buyer"] = ctx.org(buyer_span)
        attach_org_uscc(doc, ctx, fact["buyer"], span=buyer_span)
    if agency_span is not None:
        fact["agency"] = ctx.org(agency_span)
        attach_org_uscc(doc, ctx, fact["agency"], span=agency_span)
    loc_span = find_region_span(doc, buyer_span=buyer_span)
    if loc_span is None and title_span is not None:
        loc_span = find_title_region_span(doc, title_span)
    if loc_span is None and buyer_span is not None:
        loc_span = find_buyer_region_span(doc, buyer_span)
    source_area_span = find_source_area_region_span(doc) if loc_span is None else None
    approval_code_span = find_approval_code_span(doc) if loc_span is None else None
    if (
        loc := resolve_fallback_location(
            doc,
            ctx,
            loc_span=loc_span,
            project_code_span=code,
            title_span=title_span,
            source_area_span=source_area_span,
            approval_code_span=approval_code_span,
        )
    ) is not None:
        fact["location"] = loc
    if (published := extract_published_at(doc, ctx, extra_labels=extra_published_labels)) is not None:
        fact["published_at"] = published
