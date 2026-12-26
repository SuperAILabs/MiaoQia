"""DOM-aware table grid parser, column binding strategies, and cell validation specifications."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
import re
from typing import Callable, Iterator

from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.canon import (
    MAX_ORG_NAME_BYTES,
    clean_org_name,
    clean_org_surface,
    has_real_org_suffix,
    is_bare_generic_org_suffix,
    is_junk_org,
    is_plausible_uscc,
    load_bundle,
)
from miaoqia.sdk.document import Span
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE, is_footnote_or_junk_lot_key
from miaoqia.sdk.zh import parse_strict_grouped_decimal

_ORG_PATTERNS = load_bundle()["orgs"]["patterns"]
_ESEAL_PLACEHOLDER_RE = re.compile(_ORG_PATTERNS["eseal_placeholder_pattern"])
_ENTITY_END_FOR_MFR_RE = re.compile(_ORG_PATTERNS["entity_end_pattern"])

PLACEHOLDER_TEXT = re.compile(r"^[-—/\\无暂无空]+$")
PLACEHOLDER_ORG = PLACEHOLDER_TEXT
USCC_EXACT = re.compile(r"[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}")
PENDING = re.compile(r"详见(?:PDF|pdf)?附件|见(?:PDF|pdf)?附件")
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

BUYER_HEADER_NOISE = frozenset({
    "合同签订时间", "合同签署时间", "签订时间", "签约时间",
    "合同金额", "履约期限", "合同名称", "项目名称", "业绩名称",
    "人员类别", "主要人员", "招标人名称", "采购人名称",
    "项目业主", "业主单位", "建设单位", "发包人",
    "需求分类", "需求单位", "项目分类", "物资分类", "采购分类", "标的分类", "招标分类",
    "分包名称", "最大中标包数", "一级分类", "二级分类", "三级分类", "文件售价(元)", "文件售价（元）", "文件售价",
})
_HORIZONTAL_TABLE_HEADER_RE = re.compile(
    r"^(?:序号|项目名称|标的名称|分包名称|最大中标包数|需求单位|需求分类|招标人|采购人|项目业主|业主单位|建设单位|发包人|合同签订时间|合同签署时间|签订时间|签约时间|合同金额|履约期限|合同名称|业绩名称|人员类别|开工日期|竣工日期|中标价|投标报价|报价|名称|品目号|品目名称|采购标的|报价明细内容|一级分类|二级分类|三级分类)$"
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

KV_AWARD_WINNER = re.compile(
    r"^(?:拟中标人|中标人名称|中标人|中标单位名称|中标单位|中标企业名称|中标企业|中标方|成交方|"
    r"中标供应商名称|中标供应商|成交供应商名称|成交供应商|成交人|成交单位|中标联合体|联合体牵头人(?:名称)?|牵头单位(?:名称)?)"
    r"(?:[（(]\s*(?:联合体)?(?:牵头人|牵头单位|主办方|牵头方)\s*[）)])?$"
)
_KV_CONSORTIUM_MEMBER_RE = re.compile(
    r"^(?:联合体)?成员(?:单位|方)?(?:[一二三四五六七八九十\d]+)?(?:名称)?$"
)
KV_AWARD_PRICE = re.compile(
    r"^(?:中标价|中标金额|中标价格|中标报价|中标总价|中标总金额|成交金额|成交价|成交报价|成交总价|成交总金额|"
    r"中标[（(]成交[)）](?:金额|价|价格|报价)|中标[（(]成交金额[)）]|投标报价|投标总报价|签约合同价|合同价)"
    r"(?:[（(](?:人民币|单位[：:])?(亿元|万元|元)(?:\s*[/／]\s*[%％])?[)）])?$"
)
KV_CANDIDATE_LABEL = re.compile(
    r"^(?:第\s*([一二三四五六七八九十\d]+)\s*(?:名)?\s*(?:中标|成交)?(?:候选人|候选供应商)(?:名称)?"
    r"|(?:中标|成交)?(?:候选人|候选供应商)\s*[（(]\s*第\s*([一二三四五六七八九十\d]+)\s*名?\s*[）)])$"
)
KV_CANDIDATE_PRICE = re.compile(
    r"^(?:投标报价|响应报价|报价|评审价|中标价|投标总价)(?:[（(](?:人民币)?(亿元|万元|元)[)）])?$"
)
_LOT_KEY_STRIP_RE = re.compile(
    r"^(?:第\s*)?([一二三四五六七八九十]+|[0-9]+|[A-Za-z]|[A-Za-z]{1,6}[-_]?\d{1,3}[A-Za-z]?)(?:\s*(?:采购包|标段|标包|分包|包件|标项|包|标))?$"
    r"|^(?:采购包|标段|标包|分包|包件|标项|包)\s*(?:[（(]([一二三四五六七八九十]+|[0-9]+|[A-Za-z])[）)]|([一二三四五六七八九十]+|[0-9]+|[A-Za-z]))$"
)
_LOT_HEADER_WORDS = (
    "包号", "包件号", "标包号", "标段", "标段号", "标段名称", "标段编号",
    "标包", "标包名称", "标包编号", "包名称", "分包号", "分包", "分包名称", "分包编号",
    "包件", "包件名称", "包件编号", "标项", "标项号", "标项名称",
    "采购包", "采购包号", "采购包名称", "包别", "品目号",
    "标段（包）号", "标段(包)号", "标段（包）名称", "标段(包)名称", "标包(段)", "标段/包号", "包号/标段",
)
_CANDIDATE_SUB_LABELS = frozenset({
    "单位名称", "企业名称", "名称", "投标人名称", "候选人名称", "供应商名称", "中标人名称",
    "中标单位名称", "联合体名称", "联合体牵头人", "牵头人", "牵头人名称", "牵头单位",
    "联合体成员", "成员单位", "成员单位名称", "联合体成员名称",
})
_COLUMN_HEADER_WORDS = (
    "采购内容", "项目名称", "标段", "包号", "包件", "地址", "信用代码",
    "数量", "单价", "备注", "品牌", "规格", "型号", "名称", "金额", "价格", "报价",
    "项目经理", "项目负责人", "工期", "交货期", "质量",
    "人员类别", "姓名", "职务", "业绩名称", "合同签订时间", "角色", "类型", "资质",
)
_HENAN_UNIT_HEADERS = frozenset({"单位", "金额单位", "币种/单位"})
_STRICT_CNY_UNITS = frozenset({"元", "万元", "亿元"})
_CONTINUATION_RESET_RE = re.compile(
    r"评审专家|代理服务收费|公告期限|其他补充事宜|凡对本次公告内容提出询问|采购人信息|采购代理机构信息"
)
_CONTINUATION_HEADER_WORDS = ("供应商", "中标人", "中标金额", "成交金额", "包号", "采购内容")
_STRICT_AWARD_WINNER_COL_RE = re.compile(
    r"^(?:中标人|中标人名称|中标单位|中标单位名称|中标供应商|中标供应商名称|成交人|成交供应商|成交供应商名称|拟中标人|中标联合体|联合体牵头人)(?:[（(](?:联合体)?(?:牵头人|牵头单位|主办方|牵头方)[）)])?$"
)
_ROLE_COL_RE = re.compile(
    r"^(?:角色|单位角色|联合体角色|成员角色|中标人类型|中标人角色|主体角色|成员类型)$"
)
_NO_PRICE_AWARD_ANCHOR_RE = re.compile(
    r"^(?:包号|包件号|标包号|包名称|标包|标包编号|标的|标段|标段编号|标段名称|标段（包）名称|标段[（(]包[)）]号|采购包|采购包号|采购包名称|分包|分包号|序号|排名"
    r"|资质等级|资质证书|企业资质|项目经理|项目负责人|统一社会信用代码|社会信用代码|信用代码|工期|质量标准|质量)$"
)
_CANDIDATE_TABLE_STOP_RE = re.compile(
    r"^(?:异议|提出异议|异议与投诉|投诉|监督|行政监督|监管部门|公示时间|公示期|公示期限|公示开始|公示截止|公示结束"
    r"|联系方式|联系方法|招标人|采购人|建设单位|业主单位|代理机构|招标代理|采购代理|评标委员会|评标情况|评审情况"
    r"|被否决|否决投标|废标|无效标|其他投标人|未中标|附表|附件|备注|说明|发布媒介|信息发布"
    r"|不合格原因|否决原因|废标原因|无效原因|定标方法|定标方式"
    r"|中标日期|成交日期|定标日期|开标日期|签发日期|公告日期|中标时间|成交时间|定标时间)"
)
_SUBTOTAL_ROW_RE = re.compile(
    r"^(?:合计|总计|小计|汇总|总金额|预算合计|限价合计|金额合计|报价合计|成交合计|中标合计)(?:[：:（(].*)?$"
)
_FOOTNOTE_ROW_RE = re.compile(
    r"^(?:注\s*[0-9一二三四五六七八九十]*\s*[：:]|备注\s*[：:]|附注\s*[：:]|说明\s*[：:]|温馨提示\s*[：:]|特别提示\s*[：:]|※|\*注)"
)
_PURE_NUMERIC_OR_MONEY_OR_PCT_RE = re.compile(
    r"^[￥¥$]?\s*[0-9][0-9,\s]*(?:\.[0-9]+)?\s*(?:亿元|万元|元|%|％|折|分|天|日历天)?$"
)
_ORG_DATE_OR_TIME_RE = re.compile(
    r"(?:^|\b)(?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?$|^\d{1,2}:\d{2}(?::\d{2})?$"
)
_HEADER_NOISE_ORG_NAMES = frozenset({
    "中标价格", "中标金额", "成交金额", "投标报价", "中标价", "成交价", "大写中标价格", "中标总价",
    "响应报价", "评审价", "投标总价", "项目经理", "项目负责人", "工期", "工期（天）", "工期/交货期",
    "交货期", "质量标准", "统一社会信用代码", "信用代码", "中标人", "中标人名称", "中标单位",
    "中标单位名称", "成交人", "成交供应商", "成交供应商名称", "中标供应商", "中标供应商名称",
    "供应商名称", "投标人名称", "供应商地址", "中标供应商地址", "成交供应商地址", "候选人地址", "投标人地址",
    "地址", "名称", "备注", "序号", "排名",
    "包号", "包名称", "标段名称", "标段（包）名称",
    "投标报价（元）", "投标报价(元)", "质量目标", "环保目标（如有）", "安全目标（如有）", "工期（日历天）", "详细评",
    "工程总承包项目经理", "设计项目负责人", "施工项目负责人", "技术负责人", "施工员", "质量员", "材料员", "资料员", "安全员",
    "职务", "岗位", "姓名", "职称", "专业", "执业资格", "证书编号", "注册编号", "资格证书", "拟派项目经理", "总监理工程师",
    "合同签订时间", "合同签署时间", "签订时间", "签约时间", "合同金额", "履约期限", "合同名称", "项目名称",
    "业绩名称", "人员类别", "主要人员", "招标人名称", "采购人名称",
    "技术标", "商务标", "综合标", "经济标", "资信标", "评标总价", "评标总价（万元）", "评标总价(万元)",
    "资质等级", "质量", "资格条件",
})
_TRANSPOSED_CANDIDATE_ROW_RE = re.compile(
    r"投标报价|响应报价|报价|质量目标|工期|安全目标|环保目标|项目经理|项目负责人|资质证书|安全生产许可证|施工员|质量员|材料员|资料员|安全员|详细评|职务|岗位|职称|执业资格|证书编号|注册编号|资格证书|拟派项目经理|总监理工程师|评标总价|中标价|单位名称"
)
_CANDIDATE_SKIP_BANNER_RE = re.compile(
    r"其他投标人|除中标候选人之外|否决投标|废标情况|评审情况|类似业绩|项目管理机构|评标专家|主要人员"
    r"|打分|评分情况|评标委员会对.*打分|被确定为废标|废标投标|不合格投标|无效投标|未通过|淘汰|报价修正|定标投票|得票数"
)
_AWARD_WINNER_BANNER_RE = re.compile(r"^(?:中标|成交)(?:人|单位|供应商)(?:信息|情况|名单)?$")
_EXPERT_NOISE_ORG_RE = re.compile(r"^(?:(?:评标|评审)?专家\s*\d+|招标人代表\s*\d+)$")
_EVAL_TABLE_NOISE_ORG_RE = re.compile(
    r"综合评估得分|综合评标得分|经评审的投标价|否决投标|评分项|评审情况|除中标候选人之外"
)
_NON_CANDIDATE_HEADER_KEYWORDS = (
    "不合格原因", "否决原因", "废标原因", "无效原因", "未通过原因", "淘汰原因", "修正原因",
    "得票数", "资审得分", "人员类别", "业绩名称", "合同签订时间",
)
_PROJECT_OR_PERF_HEADER_RE = re.compile(r"工程名称|项目名称|电站名称|主要业绩|类似业绩|项目业绩")
_QTY_VAL_UNIT_RE = re.compile(r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z\u4e00-\u9fa5²³/%／]{1,12})?\s*$")
_UNIT_PRICE_UNIT_RE = re.compile(r"(?:亿元|万元|元)\s*[/／]\s*([A-Za-z\u4e00-\u9fa5²³]{1,10})")
_SUB_HEADER_TEXT_RE = re.compile(
    r"^(?:金额|总价|单价|报价|费率|下浮率|折扣|比例|数量|品牌|规格|型号|名称|代码|信用代码|地址|备注|单位|人民币|元|万元|亿元|%|％|(?:金额|报价)[（(][^）)]{1,10}[)）])$"
)


def is_junk_org_name(name: str) -> bool:
    """Return True if an extracted organization string is a placeholder, header label, bare suffix, or glued clause."""
    if not isinstance(name, str) or not name.strip():
        return True
    return is_junk_org(name) or is_bare_generic_org_suffix(name)


def is_buyer_header_noise(name: str) -> bool:
    return re.sub(r"\s+", "", name).rstrip("：:") in BUYER_HEADER_NOISE or is_junk_org_name(name)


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


def _within_org_bytes(span: Span | None) -> bool:
    return span is not None and len(span.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES


def _clean_kv_label(text: str) -> str:
    return re.sub(r"\s+", "", text).rstrip("：:")


def _cn_lot_to_int(tok: str) -> str:
    if tok in CN_NUM:
        return str(CN_NUM[tok])
    if len(tok) == 2 and tok[0] == "十" and tok[1] in CN_NUM:
        return str(10 + CN_NUM[tok[1]])
    if len(tok) == 2 and tok[1] == "十" and tok[0] in CN_NUM:
        return str(CN_NUM[tok[0]] * 10)
    if len(tok) == 3 and tok[1] == "十" and tok[0] in CN_NUM and tok[2] in CN_NUM:
        return str(CN_NUM[tok[0]] * 10 + CN_NUM[tok[2]])
    return tok


def normalize_lot_key(raw: str) -> str:
    s = re.sub(r"\s+", "", raw or "").rstrip("：:")
    if not s:
        return "1"
    if (am := ALPHANUM_LOT_CODE_RE.fullmatch(s.upper() if s.isascii() else s)):
        return am.group(1)
    m = _LOT_KEY_STRIP_RE.fullmatch(s)
    if m:
        tok = next((g for g in m.groups() if g), s)
        if tok.isdigit():
            return str(int(tok))
        conv = _cn_lot_to_int(tok)
        return conv.upper() if conv.isascii() else conv
    return str(CN_NUM[s]) if s in CN_NUM else s


def is_lot_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h or "")
    if cleaned in _LOT_HEADER_WORDS:
        return True
    return bool(
        re.fullmatch(
            r"(?:采购包|标段|标包|分包|包件)[（(]?(?:编号|号|名称)?[)）]?|标段[（(]包[)）](?:号|名称)",
            cleaned,
        )
    )


def _is_non_candidate_table_header(compact_header: list[str]) -> bool:
    if any(kw in h for h in compact_header for kw in _NON_CANDIDATE_HEADER_KEYWORDS):
        return True
    if "评审结果" in compact_header and any("原因" in h for h in compact_header):
        return True
    if sum(1 for h in compact_header if "评委" in h or "专家" in h) >= 2:
        return True
    if any("姓名" in h for h in compact_header) and any("职务" in h or "岗位" in h for h in compact_header):
        return True
    has_proj_or_perf = any(_PROJECT_OR_PERF_HEADER_RE.search(h) for h in compact_header)
    if has_proj_or_perf:
        has_explicit_rank = any(_is_explicit_rank_header(h) for h in compact_header)
        has_bid_price = any(_is_candidate_price_header(h) for h in compact_header)
        if not has_explicit_rank and not has_bid_price:
            return True
    return False


def _is_header_noise_org(raw: str) -> bool:
    cleaned = _clean_kv_label(raw)
    if not cleaned:
        return True
    if cleaned in _HEADER_NOISE_ORG_NAMES:
        return True
    if _EXPERT_NOISE_ORG_RE.fullmatch(cleaned) or _EVAL_TABLE_NOISE_ORG_RE.search(cleaned):
        return True
    if _ORG_DATE_OR_TIME_RE.search(cleaned) or _CANDIDATE_TABLE_STOP_RE.fullmatch(cleaned):
        return True
    if _TRANSPOSED_CANDIDATE_ROW_RE.match(cleaned) and (
        len(cleaned) <= 24 or "（" in cleaned or "(" in cleaned or cleaned.endswith(("名", "称", "号", "标", "价", "员", "理", "人"))
    ):
        return True
    if is_junk_org(cleaned):
        return True
    return bool(KV_AWARD_PRICE.fullmatch(cleaned) or KV_AWARD_WINNER.fullmatch(cleaned))


def _preceding_block_matches_skip_banner(doc: Document, block_index: int) -> bool:
    checked = 0
    for i in range(block_index - 1, -1, -1):
        blk = doc.blocks[i]
        if blk.get("kind") == "table":
            break
        txt = (blk.get("text") or "").strip()
        if not txt:
            continue
        if _CANDIDATE_SKIP_BANNER_RE.search(txt):
            return True
        checked += 1
        if checked >= 2:
            break
    return False


def _is_manufacturer_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    if any(bad in cleaned for bad in ("地址", "电话", "联系", "国别", "国家", "品牌")):
        return False
    return bool(re.search(r"制造商|生产厂家|生产厂商", cleaned))


def _item_name_header_tier(h: str) -> int | None:
    """Rank item-name column headers by SKU specificity (1=detail, 2=target/name, 3=fiscal catalog)."""
    cleaned = re.sub(r"\s+", "", h or "")
    if not cleaned:
        return None
    if cleaned in ("报价明细内容", "报价明细", "明细内容", "具体标的", "具体货物名称", "具体产品名称"):
        return 1
    if any(
        bad in cleaned
        for bad in (
            "地址", "代码", "电话", "联系", "报价", "金额", "单价", "总价", "数量",
            "品牌", "型号", "规格", "供应商", "中标人", "成交人", "采购人", "招标人",
            "代理", "项目", "标段", "包件", "标项",
        )
    ):
        return None
    if cleaned in ("采购标的", "名称") or any(
        k in cleaned
        for k in ("主要标的名称", "货物名称", "设备名称", "产品名称", "商品名称", "物资名称", "标的名称", "服务名称", "采购内容")
    ):
        return 2
    if "品目名称" in cleaned:
        return 3
    return None


def _is_item_name_header(h: str) -> bool:
    return _item_name_header_tier(h) is not None


def _detect_ranked_item_name_cols(header: list[str]) -> tuple[int, ...]:
    """Return all item-name column indices ordered from most specific SKU detail to generic catalog."""
    tiered: list[tuple[int, int]] = []
    for idx, h in enumerate(header):
        tier = _item_name_header_tier(h)
        if tier is not None:
            tiered.append((tier, idx))
    tiered.sort(key=lambda pair: (pair[0], pair[1]))
    return tuple(idx for _, idx in tiered)


def _is_valid_legal_manufacturer(raw: str) -> bool:
    cleaned = clean_org_name(raw)
    return bool(cleaned and len(cleaned) >= 4 and _ENTITY_END_FOR_MFR_RE.search(cleaned))


def _detect_lot_cols(header: list[str]) -> tuple[int | None, int | None]:
    norm_headers = [re.sub(r"\s+", "", h or "") for h in header]
    num_col: int | None = None
    name_col: int | None = None
    for i, nh in enumerate(norm_headers):
        if not is_lot_header(nh):
            continue
        if nh.endswith("名称"):
            if name_col is None:
                name_col = i
        elif num_col is None:
            num_col = i
    if num_col is None and name_col is not None:
        return name_col, name_col
    return num_col, name_col


def _detect_item_cols(
    header: list[str],
) -> tuple[int | None, int | None, int | None, int | None, int | None, int | None, int | None, int | None]:
    norm_headers = [re.sub(r"\s+", "", h or "") for h in header]
    mfr_col = next((i for i, h in enumerate(header) if _is_manufacturer_header(h)), None)
    ranked_item_cols = _detect_ranked_item_name_cols(header)
    item_col = ranked_item_cols[0] if ranked_item_cols else None
    brand_col = next((i for i, nh in enumerate(norm_headers) if "品牌" in nh), None)
    model_col = next(
        (i for i, nh in enumerate(norm_headers) if any(k in nh for k in ("规格型号", "型号", "规格")) and "名称" not in nh),
        None,
    )
    qty_col = next((i for i, nh in enumerate(norm_headers) if "数量" in nh and "序号" not in nh), None)
    unit_price_col = next(
        (i for i, nh in enumerate(norm_headers) if "单价" in nh and "数量" not in nh and "总" not in nh),
        None,
    )
    item_unit_col = next(
        (i for i, nh in enumerate(norm_headers) if nh in ("单位", "计量单位", "计价单位") and "中标" not in nh and "成交" not in nh and "采购" not in nh and "招标" not in nh),
        None,
    )
    total_price_col = next(
        (
            i for i, nh in enumerate(norm_headers)
            if "数量" not in nh
            and "单价" not in nh
            and "评审" not in nh
            and "中标" not in nh
            and "成交" not in nh
            and any(k in nh for k in ("总价", "合价", "小计"))
        ),
        None,
    )
    return mfr_col, item_col, brand_col, model_col, qty_col, unit_price_col, item_unit_col, total_price_col


def _build_item_quantity(ctx: ExtractionContext, qcell: Span, default_unit_span: Span | None = None) -> dict | None:
    m = _QTY_VAL_UNIT_RE.match(qcell.text or "")
    if not m:
        return None
    dec_num = parse_strict_grouped_decimal(m.group(1))
    if dec_num is None or dec_num <= 0:
        return None
    raw_num = format(dec_num, "f")
    out: dict = {"value": raw_num, "prov": ctx.prov(qcell, 0.9)}
    unit_str = (m.group(2) or "").strip()
    if not unit_str and default_unit_span is not None:
        du = default_unit_span.text.strip()
        if du and not PLACEHOLDER_ORG.fullmatch(du) and du not in _STRICT_CNY_UNITS:
            unit_str = du
    if unit_str:
        out["unit"] = unit_str
        out["unit_raw"] = unit_str
    return out


_SPEC_PACK_UNIT_ALLOWLIST: frozenset[str] = frozenset({
    "盒", "支", "瓶", "包", "箱", "袋", "桶", "罐", "卷", "张", "片", "条",
    "双", "副", "对", "套", "台", "个", "只", "件", "根", "米", "升", "毫升",
    "克", "千克", "公斤", "吨", "m²", "㎡", "m³", "㎥",
})
_SPEC_PACK_UNIT_RE = re.compile(
    r"[0-9]+(?:\.[0-9]+)?\s*[A-Za-z\u4e00-\u9fa5]{0,4}\s*[/／]\s*"
    r"(盒|支|瓶|包|箱|袋|桶|罐|卷|张|片|条|双|副|对|套|台|个|只|件|根|米|升|毫升|克|千克|公斤|吨|m²|㎡|m³|㎥)"
    r"(?![A-Za-z0-9\u4e00-\u9fa5])"
)


def _resolve_unit_price_unit_span(
    up_cell: Span,
    qty_cell: Span | None,
    item_unit_cell: Span | None,
    header_text: str | Span | None = None,
    *,
    spec_cell: Span | None = None,
) -> Span | None:
    if (um := _UNIT_PRICE_UNIT_RE.search(up_cell.text or "")) is not None:
        u_txt = um.group(1).strip()
        if u_txt and u_txt not in _STRICT_CNY_UNITS and not u_txt.isdigit():
            return Span(
                text=u_txt,
                block=up_cell.block,
                char_start=up_cell.char_start + um.start(1),
                char_end=up_cell.char_start + um.end(1),
                row=up_cell.row,
                col=up_cell.col,
            )
    if item_unit_cell is not None:
        ut = item_unit_cell.text.strip()
        if ut and not PLACEHOLDER_ORG.fullmatch(ut) and not re.fullmatch(r"(?:无|/|暂无|-+)", ut) and ut not in _STRICT_CNY_UNITS:
            return item_unit_cell
    if qty_cell is not None and (qm := _QTY_VAL_UNIT_RE.match(qty_cell.text or "")) is not None and qm.group(2):
        u_txt = qm.group(2).strip()
        if u_txt and u_txt not in _STRICT_CNY_UNITS and not u_txt.isdigit():
            return Span(
                text=u_txt,
                block=qty_cell.block,
                char_start=qty_cell.char_start + qm.start(2),
                char_end=qty_cell.char_start + qm.end(2),
                row=qty_cell.row,
                col=qty_cell.col,
            )
    if isinstance(header_text, Span) and (hm := _UNIT_PRICE_UNIT_RE.search(header_text.text or "")) is not None:
        u_txt = hm.group(1).strip()
        if u_txt and u_txt not in _STRICT_CNY_UNITS and not u_txt.isdigit():
            return Span(
                text=u_txt,
                block=header_text.block,
                char_start=header_text.char_start + hm.start(1),
                char_end=header_text.char_start + hm.end(1),
                row=header_text.row,
                col=header_text.col,
            )
    if spec_cell is not None and (sm := _SPEC_PACK_UNIT_RE.search(spec_cell.text or "")) is not None:
        u_txt = sm.group(1).strip()
        if (
            u_txt in _SPEC_PACK_UNIT_ALLOWLIST
            and u_txt not in _STRICT_CNY_UNITS
            and not (len(u_txt) == 1 and u_txt.isascii())
        ):
            return Span(
                text=u_txt,
                block=spec_cell.block,
                char_start=spec_cell.char_start + sm.start(1),
                char_end=spec_cell.char_start + sm.end(1),
                row=spec_cell.row,
                col=spec_cell.col,
            )
    return None


def _next_row_value(row: list[Span | None], col: int, label_cell: Span) -> Span | None:
    c2 = col + 1
    while c2 < len(row) and row[c2] is not None and (row[c2].row, row[c2].col) == (label_cell.row, label_cell.col):
        c2 += 1
    if c2 < len(row) and row[c2] is not None:
        return row[c2]
    return None


def _is_candidate_name_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    if any(bad in cleaned for bad in ("地址", "信用代码", "代码", "电话", "联系", "邮箱", "备注", "报价", "金额", "价格", "名次", "排名", "排序", "得分", "工期", "评分项", "评审情况")):
        return False
    return (
        "候选人名称" in cleaned
        or "候选供应商" in cleaned
        or "投标人名称" in cleaned
        or "供应商名称" in cleaned
        or cleaned in ("中标候选人", "成交候选人", "候选人", "投标人", "单位名称")
    )


def _is_explicit_rank_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    return cleaned in ("名次", "排名", "排序", "候选人排序", "候选人名次")


def _is_rank_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    return _is_explicit_rank_header(cleaned) or cleaned == "序号"


def _is_candidate_price_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    return any(k in cleaned for k in ("投标报价", "响应报价", "评审价", "中标价", "投标总价", "报价", "金额"))


def _parse_rank(raw: str, fallback: int) -> int:
    if raw in CN_NUM:
        return CN_NUM[raw]
    if raw.isdigit():
        parsed = int(raw)
        if parsed >= 1:
            return parsed
    return fallback


_AWARD_ROLE_QUALIFIER_RE = re.compile(r"[（(]\s*(?:联合体)?(?:牵头人|牵头单位|主办方|牵头方)\s*[）)]$")


def _is_winner_name_header(h: str, *, allow_generic_org: bool = False) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    if any(bad in cleaned for bad in ("地址", "信用代码", "代码", "电话", "联系", "邮箱", "备注", "报价", "金额", "价格")):
        return False
    if "候选人" in cleaned:
        return allow_generic_org and cleaned == "中标候选人"
    base = _AWARD_ROLE_QUALIFIER_RE.sub("", cleaned)
    if allow_generic_org and base in ("单位名称", "企业名称", "名称"):
        return True
    return (
        "供应商名称" in base
        or "中标人名称" in base
        or "中标单位" in base
        or "中标企业名称" in base
        or base in ("中标人", "成交人", "成交供应商", "中标供应商", "中标方", "成交方", "中标联合体", "联合体牵头人", "牵头单位", "牵头单位名称")
    )


def _is_award_price_header(h: str, *, strict_winner_col: bool = False) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    if any(bad in cleaned for bad in ("最高限价", "控制价", "预算", "单价", "得分", "大写")):
        return False
    if (
        ("金额" in cleaned and ("中标" in cleaned or "成交" in cleaned))
        or any(k in cleaned for k in ("中标价", "成交价", "中标报价", "成交报价", "中标总价", "成交总价", "签约合同价", "合同价"))
    ):
        return True
    if strict_winner_col:
        if any(bad in cleaned for bad in ("费率", "下浮率", "折扣率")) and not any(k in cleaned for k in ("金额", "报价", "总价")):
            return False
        return any(k in cleaned for k in ("投标报价", "响应报价", "总报价", "总价", "报价"))
    return False


class RowRole(str, Enum):
    BANNER = "banner"
    HEADER = "header"
    DATA = "data"
    SUBTOTAL = "subtotal"
    FOOTNOTE = "footnote"
    STOP = "stop"


@dataclass(frozen=True)
class GridCell:
    span: Span
    row: int
    col: int
    origin_row: int
    origin_col: int
    row_span: int
    col_span: int
    is_header: bool
    is_covered: bool

    @property
    def text(self) -> str:
        return self.span.text

    @property
    def compact(self) -> str:
        return re.sub(r"\s+", "", self.span.text)


@dataclass(frozen=True)
class ParsedTableGrid:
    block_index: int
    rows: list[list[GridCell | None]]
    raw_spans: list[list[Span | None]]

    def __len__(self) -> int:
        return len(self.rows)

    def cell_text(self, r: int, c: int) -> str:
        cell = self.rows[r][c] if (0 <= r < len(self.rows) and 0 <= c < len(self.rows[r])) else None
        return cell.text if cell is not None else ""


class DOMTableGridParser:
    """Template-method DOM table parser preserving rowspan/colspan/header metadata and classifying rows."""

    @staticmethod
    def parse_block(doc: Document, block_index: int) -> ParsedTableGrid:
        raw_spans = doc.table_grid(block_index)
        raw_rows = doc.blocks[block_index].get("rows") or []
        grid_rows: list[list[GridCell | None]] = []
        for r, span_row in enumerate(raw_spans):
            raw_r = raw_rows[r] if r < len(raw_rows) else []
            out_row: list[GridCell | None] = []
            for c, sp in enumerate(span_row):
                if sp is None:
                    out_row.append(None)
                    continue
                raw_c = raw_r[c] if c < len(raw_r) else {}
                is_cov = "covered_by" in raw_c
                orig_r, orig_c = (
                    (raw_c["covered_by"]["row"], raw_c["covered_by"]["col"])
                    if is_cov
                    else (r, c)
                )
                orig_cell = (
                    raw_rows[orig_r][orig_c]
                    if orig_r < len(raw_rows) and orig_c < len(raw_rows[orig_r])
                    else {}
                )
                rs = int(orig_cell.get("row_span") or 1)
                cs = int(orig_cell.get("col_span") or 1)
                is_hdr = bool(orig_cell.get("header", False))
                out_row.append(
                    GridCell(
                        span=sp,
                        row=r,
                        col=c,
                        origin_row=orig_r,
                        origin_col=orig_c,
                        row_span=rs,
                        col_span=cs,
                        is_header=is_hdr,
                        is_covered=is_cov,
                    )
                )
            grid_rows.append(out_row)
        return ParsedTableGrid(block_index=block_index, rows=grid_rows, raw_spans=raw_spans)

    @staticmethod
    def is_single_merged_banner(row: list[GridCell | None] | list[Span | None]) -> bool:
        nonempty = [
            (c.origin_row, c.origin_col) if isinstance(c, GridCell) else (c.row, c.col)
            for c in row
            if c is not None and c.text.strip()
        ]
        return bool(nonempty) and len(set(nonempty)) == 1

    @staticmethod
    def is_subtotal_row(row: list[GridCell | None]) -> bool:
        checked = 0
        for c in row:
            if c is None or not c.text.strip():
                continue
            compact = _clean_kv_label(c.text)
            if compact and _SUBTOTAL_ROW_RE.match(compact) and not clean_org_name(c.text):
                return True
            checked += 1
            if checked >= 2:
                break
        return False

    @classmethod
    def is_footnote_row(cls, row: list[GridCell | None], *, name_col: int = 0) -> bool:
        if cls.is_single_merged_banner(row):
            first = next((c for c in row if c is not None and c.text.strip()), None)
            if first is not None:
                return bool(_FOOTNOTE_ROW_RE.match(first.text.strip()) or is_footnote_or_junk_lot_key(first.text))
        if 0 <= name_col < len(row) and (nc := row[name_col]) is not None:
            if _FOOTNOTE_ROW_RE.match(nc.text.strip()):
                return True
        if row and (c0 := row[0]) is not None and _FOOTNOTE_ROW_RE.match(c0.text.strip()):
            return True
        return False

    @staticmethod
    def is_stop_row(row: list[GridCell | None] | list[Span | None], name_col: int) -> bool:
        if len(row) > 0 and row[0] is not None:
            lbl0 = _clean_kv_label(row[0].text)
            if lbl0 and _CANDIDATE_TABLE_STOP_RE.match(lbl0):
                return True
        for c_idx in range(min(name_col, len(row))):
            cell = row[c_idx]
            if cell is not None:
                lbl = _clean_kv_label(cell.text)
                if lbl and _CANDIDATE_TABLE_STOP_RE.match(lbl):
                    return True
        return False

    @staticmethod
    def is_repeated_header_row(row: list[GridCell | None], expected_compact_headers: tuple[str, ...]) -> bool:
        matches = 0
        nonempty = 0
        for idx, cell in enumerate(row):
            if cell is None or cell.is_covered or not cell.text.strip():
                continue
            nonempty += 1
            if idx < len(expected_compact_headers) and expected_compact_headers[idx] and cell.compact == expected_compact_headers[idx]:
                matches += 1
        return nonempty >= 2 and matches >= 2 and matches >= (nonempty + 1) // 2

    @classmethod
    def classify_row(
        cls,
        row: list[GridCell | None],
        *,
        name_col: int,
        expected_compact_headers: tuple[str, ...] = (),
    ) -> RowRole:
        if cls.is_single_merged_banner(row):
            if cls.is_footnote_row(row, name_col=name_col):
                return RowRole.FOOTNOTE
            if cls.is_stop_row(row, name_col):
                return RowRole.STOP
            return RowRole.BANNER
        if cls.is_repeated_header_row(row, expected_compact_headers):
            return RowRole.HEADER
        if cls.is_subtotal_row(row):
            return RowRole.SUBTOTAL
        if cls.is_footnote_row(row, name_col=name_col):
            return RowRole.FOOTNOTE
        if cls.is_stop_row(row, name_col):
            return RowRole.STOP
        return RowRole.DATA

    @staticmethod
    def _looks_like_sub_header_row(r0: list[GridCell | None], r1: list[GridCell | None]) -> bool:
        has_span_parent = any(c is not None and (c.row_span >= 2 or c.col_span >= 2) for c in r0)
        both_hdr = any(c is not None and c.is_header for c in r0) and any(
            c is not None and c.is_header and not c.is_covered for c in r1
        )
        if not (has_span_parent or both_hdr):
            return False
        sub_candidates = 0
        for c_idx, c1 in enumerate(r1):
            if c1 is None or c1.is_covered or not c1.text.strip():
                continue
            c0 = r0[c_idx] if c_idx < len(r0) else None
            if c0 is not None and (c0.origin_row, c0.origin_col) == (c1.origin_row, c1.origin_col):
                continue
            txt = c1.text.strip()
            compact = c1.compact
            if _PURE_NUMERIC_OR_MONEY_OR_PCT_RE.fullmatch(txt) or _ORG_DATE_OR_TIME_RE.search(txt):
                return False
            if re.fullmatch(r"(?:[1-9]\d?|第一?名?|[一二三四五六七八九十])", compact):
                return False
            looks_sub = (
                bool(_SUB_HEADER_TEXT_RE.match(compact))
                or any(k in compact for k in _COLUMN_HEADER_WORDS)
                or c1.is_header
            )
            if not looks_sub or has_real_org_suffix(txt):
                return False
            sub_candidates += 1
        return sub_candidates >= 1

    @classmethod
    def compose_header_rows(cls, grid: ParsedTableGrid, header_start: int) -> tuple[tuple[int, ...], list[str]]:
        row0 = grid.rows[header_start]
        if header_start + 1 < len(grid.rows) and cls._looks_like_sub_header_row(row0, grid.rows[header_start + 1]):
            row1 = grid.rows[header_start + 1]
            width = max(len(row0), len(row1))
            composed: list[str] = []
            for col in range(width):
                c0 = row0[col] if col < len(row0) else None
                c1 = row1[col] if col < len(row1) else None
                t0 = c0.text.strip() if c0 is not None else ""
                t1 = c1.text.strip() if c1 is not None else ""
                if c0 is not None and c1 is not None and (c0.origin_row, c0.origin_col) == (c1.origin_row, c1.origin_col):
                    composed.append(t0)
                elif t0 and t1 and t1 != t0:
                    composed.append(f"{t0}/{t1}")
                else:
                    composed.append(t0 or t1)
            return (header_start, header_start + 1), composed
        return (header_start,), [c.text if c is not None else "" for c in row0]


class OrgCellSpec:
    """Validation specification for organization table cells (excludes numeric/date/header noise)."""

    @staticmethod
    def is_pure_numeric_or_money_or_pct(text: str) -> bool:
        return bool(_PURE_NUMERIC_OR_MONEY_OR_PCT_RE.fullmatch((text or "").strip()))

    @classmethod
    def extract_org_spans(
        cls,
        cell_span: Span | None,
        *,
        max_bytes: int = MAX_ORG_NAME_BYTES,
        reject_header_fn: Callable[[str], bool] | None = None,
    ) -> list[Span]:
        if cell_span is None or cls.is_pure_numeric_or_money_or_pct(cell_span.text):
            return []
        out: list[Span] = []
        for s in clean_org_spans_from_cell(cell_span, max_bytes=max_bytes):
            txt = s.text.strip()
            if (
                not txt
                or cls.is_pure_numeric_or_money_or_pct(txt)
                or PENDING.search(s.text)
                or PLACEHOLDER_ORG.fullmatch(txt)
                or _is_header_noise_org(s.text)
                or (reject_header_fn is not None and reject_header_fn(s.text))
            ):
                continue
            out.append(s)
        return out


class UsccCellSpec:
    """Validation specification for verbatim 18-char USCC table cells (single or consortium multi-USCC)."""

    @staticmethod
    def extract_uscc_spans(cell_span: Span | None, *, header_compact: str) -> list[tuple[str, Span]]:
        if cell_span is None or "银行" in header_compact or "账号" in header_compact:
            return []
        raw_txt = cell_span.text
        require_checksum = "信用代码" not in header_compact
        out: list[tuple[str, Span]] = []
        seen: set[str] = set()
        for m in USCC_EXACT.finditer(raw_txt):
            if (m.start() > 0 and raw_txt[m.start() - 1].isalnum()) or (
                m.end() < len(raw_txt) and raw_txt[m.end()].isalnum()
            ):
                continue
            code = m.group(0)
            if code in seen or not is_plausible_uscc(code, require_checksum=require_checksum):
                continue
            seen.add(code)
            u_sp = Span(
                text=code,
                block=cell_span.block,
                char_start=cell_span.char_start + m.start(),
                char_end=cell_span.char_start + m.end(),
                row=cell_span.row,
                col=cell_span.col,
            )
            out.append((code, u_sp))
        return out

    @classmethod
    def extract_uscc_span(cell_span: Span | None, *, header_compact: str) -> tuple[str, Span] | None:
        if cell_span is None:
            return None
        clean = cell_span.text.strip()
        if not USCC_EXACT.fullmatch(clean):
            return None
        spans = UsccCellSpec.extract_uscc_spans(cell_span, header_compact=header_compact)
        return spans[0] if len(spans) == 1 else None

    @classmethod
    def attach_to_results(
        cls,
        ctx: object,
        cell_span: Span | None,
        created: list[dict],
        *,
        header_compact: str,
    ) -> None:
        """Bind single USCC to lead or 1-to-1 multi-USCC codes to consortium lead + members."""
        usccs = cls.extract_uscc_spans(cell_span, header_compact=header_compact)
        if not usccs or not created:
            return
        targets: list[dict] = (
            [created[0]["bidder"], *(m for m in (created[0].get("consortium_members") or ()) if isinstance(m, dict))]
            if len(created) == 1
            else [c["bidder"] for c in created if isinstance(c.get("bidder"), dict)]
        )
        if len(usccs) == len(targets):
            for target, (code, u_sp) in zip(targets, usccs):
                if "uscc" not in target:
                    target["uscc"] = code
                    target["uscc_prov"] = ctx.prov(u_sp, 0.95)  # type: ignore[attr-defined]
        elif len(usccs) == 1 and len(created) == 1 and targets and "uscc" not in targets[0]:
            code, u_sp = usccs[0]
            targets[0]["uscc"] = code
            targets[0]["uscc_prov"] = ctx.prov(u_sp, 0.95)  # type: ignore[attr-defined]


class LotKeyCellSpec:
    """Validation specification for table lot keys, rejecting footnotes & disclaimer strings."""

    _COMPOUND_TOK = r"(?:[0-9]{1,3}|[一二三四五六七八九十]{1,3}|[A-Za-z])"
    _COMPOUND_PREF = r"(?:(?:第\s*)?(?:采购包|标段|标包|分包|包件|标项|包)\s*)"
    _COMPOUND_SUF = r"(?:\s*(?:标段|标包|分包|包件|标项|包))"
    _COMPOUND_LOT_CELL_RE = re.compile(
        rf"^{_COMPOUND_PREF}?"
        rf"({_COMPOUND_TOK}{_COMPOUND_SUF}?(?:\s*[、,，及和与]\s*{_COMPOUND_PREF}?{_COMPOUND_TOK}{_COMPOUND_SUF}?)+)$"
    )

    @classmethod
    def extract_lot_keys(cls, cell_span: Span | None, *, fallback: str = "1") -> list[str]:
        """Extract one or multiple atomic lot keys from cells like '采购包1、3' or '第1包、第3包'."""
        if cell_span is None or not cell_span.text.strip():
            return [fallback]
        raw = re.sub(r"\s+", "", cell_span.text.strip())
        if is_footnote_or_junk_lot_key(raw):
            return []
        if m := cls._COMPOUND_LOT_CELL_RE.fullmatch(raw):
            parts = [normalize_lot_key(p) for p in re.split(r"[、,，及和与]+", m.group(1)) if p]
            deduped: list[str] = []
            seen: set[str] = set()
            for k in parts:
                if k and not is_footnote_or_junk_lot_key(k) and k not in seen:
                    seen.add(k)
                    deduped.append(k)
            if 2 <= len(deduped) <= 20:
                return deduped
        single = cls.extract_lot_key(cell_span, fallback=fallback)
        return [single] if single is not None else []

    @staticmethod
    def extract_lot_key(cell_span: Span | None, *, fallback: str = "1") -> str | None:
        if cell_span is None or not cell_span.text.strip():
            return fallback
        if is_footnote_or_junk_lot_key(cell_span.text):
            return None
        key = normalize_lot_key(cell_span.text)
        if is_footnote_or_junk_lot_key(key):
            return None
        return key


@dataclass(frozen=True)
class AwardColumnBinding:
    header_rows: tuple[int, ...]
    header: tuple[str, ...]
    compact_header: tuple[str, ...]
    from_winner_banner: bool
    name_col: int
    price_col: int | None
    lot_col: int | None
    lot_name_col: int | None
    uscc_col: int | None
    addr_col: int | None
    unit_col: int | None
    role_col: int | None
    item_cols: tuple[int | None, int | None, int | None, int | None, int | None, int | None, int | None, int | None]
    hdr_unit: str | None
    is_kv: bool
    is_valid_no_price: bool

    @property
    def data_start_row(self) -> int:
        return self.header_rows[-1] + 1


class AwardTableColumnStrategy:
    """Column resolution strategy for horizontal award tables (supporting optional banner & 2-level headers)."""

    @staticmethod
    def resolve_header(grid: ParsedTableGrid) -> tuple[tuple[int, ...], list[str], bool]:
        header_start = 0
        from_winner_banner = False
        if len(grid.rows) >= 3:
            unique_row0 = {
                (c.origin_row, c.origin_col): c.text.strip()
                for c in grid.rows[0]
                if c is not None and c.text.strip()
            }
            if len(unique_row0) <= 1:
                banner = next(iter(unique_row0.values()), "")
                from_winner_banner = bool(_AWARD_WINNER_BANNER_RE.fullmatch(re.sub(r"\s+", "", banner)))
                row1_texts = [c.text if c is not None else "" for c in grid.rows[1]]
                if any(_is_winner_name_header(h, allow_generic_org=from_winner_banner) for h in row1_texts):
                    header_start = 1
        header_rows, header = DOMTableGridParser.compose_header_rows(grid, header_start)
        return header_rows, header, from_winner_banner

    @classmethod
    def _build_binding_from(
        cls,
        grid: ParsedTableGrid,
        header_rows: tuple[int, ...],
        header: list[str],
        *,
        from_winner_banner: bool,
        embedded: bool,
    ) -> AwardColumnBinding | None:
        h_start = header_rows[0]
        data_start = header_rows[-1] + 1
        if data_start >= len(grid.rows):
            return None
        if embedded:
            name_col = next(
                (i for i, h in enumerate(header) if _STRICT_AWARD_WINNER_COL_RE.fullmatch(re.sub(r"\s+", "", h)) is not None),
                None,
            )
            strict_winner = name_col is not None
        else:
            name_col = next(
                (i for i, h in enumerate(header) if _is_winner_name_header(h, allow_generic_org=from_winner_banner)),
                None,
            )
            strict_winner = (
                name_col is not None
                and _STRICT_AWARD_WINNER_COL_RE.fullmatch(re.sub(r"\s+", "", header[name_col])) is not None
            )
        if name_col is None:
            return None
        price_col = next((i for i, h in enumerate(header) if _is_award_price_header(h, strict_winner_col=strict_winner)), None)
        if embedded and (price_col is None or price_col == name_col):
            return None
        all_th_hdr = bool(grid.rows[h_start]) and all(c.is_header for c in grid.rows[h_start] if c is not None and c.text.strip())
        adj_is_kv_entity = False
        if not all_th_hdr and len(header_rows) == 1 and name_col + 1 < len(grid.rows[h_start]):
            adj_cell = grid.rows[h_start][name_col + 1]
            if adj_cell is not None:
                adj_txt = adj_cell.text.strip()
                if adj_txt and not _is_header_noise_org(adj_txt) and not any(w in adj_txt for w in _COLUMN_HEADER_WORDS):
                    adj_is_kv_entity = bool(has_real_org_suffix(adj_txt) or USCC_EXACT.fullmatch(adj_txt))
        is_kv = (
            not all_th_hdr
            and len(header_rows) == 1
            and (
                (price_col is not None and looks_like_kv_row0(grid.raw_spans[h_start], name_col, price_col))
                or adj_is_kv_entity
            )
        )
        if is_kv:
            return None
        compact_hdr = tuple(re.sub(r"\s+", "", h) for h in header)
        role_col = next((i for i, ch in enumerate(compact_hdr) if _ROLE_COL_RE.fullmatch(ch)), None)
        has_explicit_lot_col = any(_NO_PRICE_AWARD_ANCHOR_RE.fullmatch(ch) for ch in compact_hdr)
        is_valid_no_price = (
            price_col is None
            and (has_explicit_lot_col or role_col is not None)
            and len(grid.rows) > data_start
            and strict_winner
        )
        if price_col is None and not is_valid_no_price:
            return None
        lot_col, lot_name_col = _detect_lot_cols(header)
        uscc_col = next(
            (
                i
                for i, ch in enumerate(compact_hdr)
                if "银行" not in ch
                and "账号" not in ch
                and (
                    "信用代码" in ch
                    or ch in ("中标人代码", "中标单位代码", "供应商代码", "中标供应商代码", "成交供应商代码", "组织机构代码")
                )
            ),
            None,
        )
        addr_col = next((i for i, h in enumerate(header) if "地址" in re.sub(r"\s+", "", h)), None)
        unit_col = next((i for i, ch in enumerate(compact_hdr) if ch in _HENAN_UNIT_HEADERS), None)
        item_cols = _detect_item_cols(header)
        hdr_unit = None
        if price_col is not None:
            ph = header[price_col]
            hdr_unit = "亿元" if "亿元" in ph else ("万元" if "万元" in ph else ("元" if "元" in ph else None))
        return AwardColumnBinding(
            header_rows=header_rows,
            header=tuple(header),
            compact_header=compact_hdr,
            from_winner_banner=from_winner_banner,
            name_col=name_col,
            price_col=price_col,
            lot_col=lot_col,
            lot_name_col=lot_name_col,
            uscc_col=uscc_col,
            addr_col=addr_col,
            unit_col=unit_col,
            role_col=role_col,
            item_cols=item_cols,
            hdr_unit=hdr_unit,
            is_kv=is_kv,
            is_valid_no_price=is_valid_no_price,
        )

    @classmethod
    def bind(cls, grid: ParsedTableGrid) -> AwardColumnBinding | None:
        if not grid.rows:
            return None
        header_rows, header, from_winner_banner = cls.resolve_header(grid)
        if (primary := cls._build_binding_from(grid, header_rows, header, from_winner_banner=from_winner_banner, embedded=False)) is not None:
            return primary
        for r in range(1, min(len(grid.rows) - 1, 20)):
            non_cov = [c for c in grid.rows[r] if c is not None and not c.is_covered and c.text.strip()]
            if len(non_cov) < 3:
                continue
            cand_hrows, cand_hdr = DOMTableGridParser.compose_header_rows(grid, r)
            if (emb := cls._build_binding_from(grid, cand_hrows, cand_hdr, from_winner_banner=False, embedded=True)) is not None:
                return emb
        return None


@dataclass(frozen=True)
class CandidateColumnBinding:
    header_rows: tuple[int, ...]
    header: tuple[str, ...]
    compact_header: tuple[str, ...]
    table_lot: str
    name_col: int
    rank_col: int | None
    price_col: int | None
    lot_col: int | None
    lot_name_col: int | None
    uscc_col: int | None
    unit: str | None

    @property
    def data_start_row(self) -> int:
        return self.header_rows[-1] + 1


class CandidateTableColumnStrategy:
    """Column resolution strategy for horizontal row-header candidate tables."""

    @classmethod
    def _bind_from_start(
        cls,
        grid: ParsedTableGrid,
        header_start: int,
        *,
        table_lot: str,
        embedded: bool,
    ) -> CandidateColumnBinding | None:
        header_rows, header = DOMTableGridParser.compose_header_rows(grid, header_start)
        compact_hdr = [re.sub(r"\s+", "", h) for h in header]
        if _is_non_candidate_table_header(compact_hdr):
            return None
        name_col = next((i for i, h in enumerate(header) if _is_candidate_name_header(h)), None)
        if name_col is None:
            return None
        if name_col == 1 and header[0] and KV_CANDIDATE_LABEL.fullmatch(_clean_kv_label(header[0])):
            return None
        data_start = header_rows[-1] + 1
        if len(grid.rows) <= data_start:
            return None
        if name_col == 0 and grid.rows[data_start] and grid.rows[data_start][0] is not None:
            if _clean_kv_label(grid.rows[data_start][0].text) in _CANDIDATE_SUB_LABELS:
                return None
        if name_col == 0 and any(
            len(r_cells) > 0 and r_cells[0] is not None and _TRANSPOSED_CANDIDATE_ROW_RE.search(r_cells[0].compact)
            for r_cells in grid.rows[data_start : min(data_start + 5, len(grid.rows))]
        ):
            return None
        lot_col, lot_name_col = _detect_lot_cols(header)
        rank_col = next((i for i, h in enumerate(header) if _is_explicit_rank_header(h)), None)
        if rank_col is None:
            rank_col = next((i for i, h in enumerate(header) if _is_rank_header(h)), None)
        price_col = next((i for i, h in enumerate(header) if _is_candidate_price_header(h)), None)
        if embedded:
            if price_col is None and rank_col is None:
                return None
            all_th_hdr = bool(grid.rows[header_start]) and all(
                c.is_header for c in grid.rows[header_start] if c is not None and c.text.strip()
            )
            if not all_th_hdr and price_col is not None and looks_like_kv_row0(grid.raw_spans[header_start], name_col, price_col):
                return None
        uscc_col = next(
            (
                i
                for i, h in enumerate(compact_hdr)
                if "银行" not in h
                and "账号" not in h
                and (
                    "信用代码" in h
                    or h in ("候选人代码", "中标候选人代码", "成交候选人代码", "投标人代码", "供应商代码", "中标人代码", "成交供应商代码", "组织机构代码")
                )
            ),
            None,
        )
        unit = None
        if price_col is not None:
            ph = header[price_col]
            unit = "亿元" if "亿元" in ph else ("万元" if "万元" in ph else ("元" if "元" in ph else None))
        return CandidateColumnBinding(
            header_rows=header_rows,
            header=tuple(header),
            compact_header=tuple(compact_hdr),
            table_lot=table_lot,
            name_col=name_col,
            rank_col=rank_col,
            price_col=price_col,
            lot_col=lot_col,
            lot_name_col=lot_name_col,
            uscc_col=uscc_col,
            unit=unit,
        )

    @classmethod
    def bind(cls, grid: ParsedTableGrid, *, default_lot: str = "1") -> CandidateColumnBinding | None:
        if len(grid.rows) < 2:
            return None
        unique_row0 = {c.text.strip() for c in grid.rows[0] if c is not None and c.text.strip()}
        table_lot = default_lot
        header_start = 0
        if len(unique_row0) == 1:
            row0_txt = next(iter(unique_row0))
            if _CANDIDATE_SKIP_BANNER_RE.search(row0_txt):
                return None
            if len(grid.rows) >= 3:
                row1_hdr = [c.text if c is not None else "" for c in grid.rows[1]]
                if any(_is_candidate_name_header(h) for h in row1_hdr):
                    header_start = 1
        if (primary := cls._bind_from_start(grid, header_start, table_lot=table_lot, embedded=False)) is not None:
            return primary
        for r in range(1, min(len(grid.rows) - 1, 20)):
            non_cov = [c for c in grid.rows[r] if c is not None and not c.is_covered and c.text.strip()]
            if len(non_cov) < 3:
                continue
            if (emb := cls._bind_from_start(grid, r, table_lot=default_lot, embedded=True)) is not None:
                return emb
        return None


class KvTableReader:
    """Shared KV-pair reader over ParsedTableGrid skipping colspan repeats and horizontal table headers."""

    @staticmethod
    def iter_kv_pairs(
        grid: ParsedTableGrid,
        *,
        skip_horizontal_headers: bool = False,
    ) -> Iterator[tuple[int, int, GridCell, GridCell]]:
        for r, row in enumerate(grid.rows):
            has_adjacent_headers = (
                any(
                    row[i] is not None
                    and row[i + 1] is not None
                    and _HORIZONTAL_TABLE_HEADER_RE.match(row[i].compact)
                    and _HORIZONTAL_TABLE_HEADER_RE.match(row[i + 1].compact)
                    for i in range(len(row) - 1)
                )
                if skip_horizontal_headers and len(row) >= 3
                else False
            )
            for c, cell in enumerate(row):
                if cell is None or cell.col != c:
                    continue
                c2 = c + 1
                while c2 < len(row) and row[c2] is not None and (row[c2].origin_row, row[c2].origin_col) == (cell.origin_row, cell.origin_col):
                    c2 += 1
                if c2 < len(row) and row[c2] is not None:
                    val_cell = row[c2]
                    if skip_horizontal_headers and len(row) >= 3 and (
                        has_adjacent_headers or _HORIZONTAL_TABLE_HEADER_RE.match(val_cell.compact)
                    ):
                        continue
                    yield r, c, cell, val_cell


def looks_like_kv_row0(row0: list[Span | None], name_col: int, price_col: int) -> bool:
    """Detect a 4-column KV data row at row 0 so horizontal award table yields to KV card extraction."""
    from miaoqia.sdk.zh import parse_money

    if price_col + 1 < len(row0) and (pv := row0[price_col + 1]) is not None:
        ph = row0[price_col].text if row0[price_col] else ""
        unit = "亿元" if "亿元" in ph else ("万元" if "万元" in ph else ("元" if "元" in ph else None))
        if parse_money(pv.text, default_unit=unit) is not None or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?%", pv.text.strip()):
            return True
    if name_col + 1 < len(row0) and price_col == name_col + 2 and price_col + 1 < len(row0) and row0[name_col] is not None:
        if KV_AWARD_WINNER.fullmatch(_clean_kv_label(row0[name_col].text)):
            nv = row0[name_col + 1]
            if (
                nv is not None
                and not _ROLE_COL_RE.fullmatch(_clean_kv_label(nv.text))
                and not _is_header_noise_org(nv.text)
                and not any(w in nv.text for w in _COLUMN_HEADER_WORDS)
            ):
                return True
    return False


def looks_like_horizontal_award_table(grid: ParsedTableGrid) -> bool:
    """Return True when grid represents a multi-column horizontal award table (with or without banner row 0)."""
    if len(grid.rows) < 2:
        return False
    row0 = grid.rows[0]
    row1 = grid.rows[1]
    if len(row0) >= 2 and row0[0] is not None and KV_AWARD_WINNER.fullmatch(_clean_kv_label(row0[0].text)):
        if row1[0] is not None and row1[0].origin_row == 0 and row1[0].origin_col == 0:
            return False
        if len(row0) >= 3 and row0[1] is not None:
            sub0 = _clean_kv_label(row0[1].text)
            if sub0 in _CANDIDATE_SUB_LABELS or sub0 in ("地址", "统一社会信用代码", "信用代码", "报价", "中标价", "金额"):
                return False
    binding = AwardTableColumnStrategy.bind(grid)
    return binding is not None and not binding.is_kv


_STANDALONE_LOT_HEADING_RE = re.compile(
    r"^(?:(?:采购包|合同包|标段|标包|包件|分包|标项|包)\s*([0-9A-Za-z一二三四五六七八九十]+)"
    r"|第\s*([0-9一二三四五六七八九十]+)\s*(?:采购包|合同包|标段|标包|包件|分包|标项|包))\s*[：:]?$"
)
_MAJOR_SECTION_RESET_RE = re.compile(r"^[一二三四五六七八九十]+[、.．]\s*\S")


def extract_standalone_lot_heading(text: str | None) -> str | None:
    """Return canonical lot_key when a standalone paragraph introduces a following table (e.g. '采购包1:')."""
    if not isinstance(text, str):
        return None
    s = re.sub(r"\s+", " ", text.strip())
    if not s or len(s) > 24:
        return None
    m = _STANDALONE_LOT_HEADING_RE.fullmatch(s)
    if not m:
        return None
    tok = m.group(1) or m.group(2)
    if not tok or is_footnote_or_junk_lot_key(tok):
        return None
    return normalize_lot_key(tok)


def is_major_section_reset(text: str | None) -> bool:
    """Return True when a block starts a new top-level Chinese numbered section."""
    if not isinstance(text, str):
        return False
    return bool(_MAJOR_SECTION_RESET_RE.match(text.strip()))
