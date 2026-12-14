"""结果公告解析器：中标（成交）结果公告、框架协议入围结果公告与中标候选人公示。

只依赖规范化文档，不依赖具体站点的页面结构；准确率以语料对照人工映射的评测为准（mq-corpus check --gold reviewed）。
输出 contracts/schemas/domains/procurement/notice.schema.json 中的领域字段（公共字段由平台补齐）。

按原文表达，不推断：
  - 候选人只记 stage=candidate 与名次，不记 is_winner；
  - 框架协议第一阶段入围记 result_kind=framework_shortlist、is_winner=false，不当作第二阶段成交；
  - “年单价合计”等非总价报价记 price_kind，不当作项目成交总额；
  - 中标人只在附件中（“详见附件”）时不伪造中标人，记 result_details_pending 与质量警告；
  - 标包未编号时记为 "1"；原文明确“多名中标人共享同一采购”而无包号时记为 unpartitioned（与人工映射一致）。
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from miaoqia.sdk import (
    Document,
    ExtractionContext,
    ExtractionResult,
    find_buyer_region_span,
    find_region_span,
    find_source_area_region_span,
    find_title_region_span,
)
from miaoqia.sdk.canon import (
    clean_org_name,
    has_explicit_consortium_cue,
    has_real_org_suffix,
    is_junk_brand,
    is_junk_org,
    is_plausible_uscc,
    load_bundle,
)
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE, is_footnote_or_junk_lot_key
from miaoqia.sdk.validation import evidence_links
from miaoqia.sdk.zh import parse_money

from ._common import (
    EXPLICIT_TOTAL_PRICE_LABEL_RE,
    MAX_ORG_NAME_BYTES,
    UNIT_RATE_PREFIX_RE,
    _iter_lines_with_offsets,
    sanitize_lot_name,
    attach_org_uscc,
    attach_procurement_category,
    attach_title_subject_categories,
    clean_org_span,
    clean_org_spans_from_cell,
    extract_buyer,
    extract_project_code,
    extract_published_at,
    find_labeled_money,
    is_buyer_header_noise,
    is_unit_rate_price,
    iter_labeled,
    resolve_fallback_location,
)
from .notice_title import CANDIDATE, RESULT_MARK, RESULT_SUFFIX, classify_title_text, primary_title

RESULT_TITLE = re.compile(rf"(?:{RESULT_MARK})[^\n]{{0,12}}{RESULT_SUFFIX}|(?:中标|成交)信息|{CANDIDATE.pattern}|\S{{4,}}结果(?:公告|公示)|采购的结果公告")
RESULT_KINDS = ("award", "candidate", "framework")
NOT_RESULT = re.compile(
    r"(?:更正|澄清|变更|补充|补遗|答疑|延期|修改|终止|中止|废标|流标|失败|取消|验收|合同|资格(?:预审|后审|审查))(?:结果)?(?:公告|公示|通知|函)"
    r"|(?:中标|成交|结果|候选人|候选供应商|入围)(?:更正|澄清|变更|补充|补遗|答疑|延期|修改|终止|中止|废标|流标|取消)(?:公告|公示|通知|函)?"
    r"|入围(?:公开)?(?:招标|采购|遴选|比选|磋商|谈判|询价|询比)公告"
    r"|采购意向|招标计划(?:公开|公告|公示)?"
)   # 结果的更正与其他阶段由各自解析器处理
BODY_CANDIDATE_HEAD = re.compile(
    r"^\s*[^\n：:]{0,60}(?:中标|成交)候选(?:人|供应商)(?:结果)?(?:公示|公告)\s*$"
)
BODY_CANDIDATE_DECL = re.compile(r"现将(?:中标|成交)?候选(?:人|供应商)公示如下")
BODY_ATTACHMENT_LINE = re.compile(r"^\s*(?:历史)?附件[：:]")
BODY_RESULT_EXPLICIT = re.compile(r"(?:中标|成交)结果(?:公告|公示)")
BODY_RESULT_SECTION = re.compile(
    r"^\s*(?:[二三四]、\s*(?:(?:中标|成交)情况|采购结果)|(?:五|六)、\s*(?:中标|成交)公告发布的媒介)[：:]?\s*$"
)
BODY_PROJECT_NAME = re.compile(r"^\s*(?:\d+[、.．]\s*)?(?:采购)?项目名称[：:]\s*(.+?)\s*$")
UI_BANNER_LINE = re.compile(
    r"^(?:中小微企业融资申请|一、项目基本情况[：:]?|打印|关闭|返回|收藏|分享|Document|"
    r"(?:信息)?发布时间[：:].*|来源[：:].*|阅读次数[：:].*|"
    r"(?:中标|成交|评标|入围)?(?:候选人)?(?:结果)?(?:公告|公示))$",
)
_GENERIC_RESULT_TITLE_RE = re.compile(
    r"^(?:(?:采购|招标)?(?:中标|成交|评标|入围)?(?:候选(?:人|供应商))?(?:结果)?(?:公告|公示))$"
)
CODE = re.compile(r"(?:采购项目编号|项目编号|招标编号|采购编号|工程编号|交易编号)[：:]\s*([A-Za-z0-9][A-Za-z0-9_.\-/]*)")
PUBLISHED_LABELS = ["公示时间", "发布时间", "发布日期", "公告时间", "公告日期", "公告发布时间", "信息时间"]
DATE_ONLY = re.compile(r"^(?:\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}-\d{1,2}-\d{1,2})$")
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
LOT_HEAD = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.．]\s*|[（(][一二三四五六七八九十\d]+[）)]\s*)?"
    r"(?:"
    r"第\s*([一二三四五六七八九十\d]+|[A-Za-z]{1,6}[-_]?\d{1,3}[A-Za-z]?)\s*(?:采购包|包件|标段|标包|分包|包|标)"
    r"|(?:采购包|包件|标段|标包|分包|包)\s*([一二三四五六七八九十\dA-Za-z]+)"
    r"|([一二三四五六七八九十]+)\s*(?:采购包|包件|标段|标包|分包|包)"
    r")(?:\s*([：:（(].*))?$"
)
FRAMEWORK_LOT = re.compile(r"^包(\d+)（排序及入围供应商名称）[：:]$")
RANKED_LINE = re.compile(r"^(\d{1,3})\s+(\S.{1,60})$")
PDF_WINNER = re.compile(r"中标人\d+[：:]\s*([^，,\n]{2,60})[，,]\s*投标报价[：:]\s*(年单价合计)?\s*([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*(?:亿元|万元|元))")
SUPPLIER = re.compile(
    r"^(?:(?:中标|成交)?供应商(?:名称)?|中标人名称|中标单位名称|中标人|中标单位)[：:]\s*(.+?)\s*$"
)
AMOUNT = re.compile(
    r"^(?:中标（成交）金额|中标\(成交\)金额|中标金额|成交金额|中标价|中标价格|成交价)[：:]\s*(?:人民币)?\s*(.+?)\s*$"
)
CANDIDATE_LINE = re.compile(
    r"^\s*第\s*([一二三四五六七八九十\d]+)\s*(?:名)?\s*(?:中标|成交)?(?:候选人|候选供应商)(?:名称)?[：:]\s*(.+?)\s*$"
)
CANDIDATE_USCC = re.compile(
    r"[（(]\s*(?:统\s*一\s*社\s*会\s*信\s*用\s*代\s*码|社\s*会\s*信\s*用\s*代\s*码|信\s*用\s*代\s*码|组\s*织\s*机\s*构\s*代\s*码|(?:中标|成交)?候选人代码|投标人代码|供应商代码)\s*[：:]\s*([0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10})\s*[）)]"
)
CANDIDATE_PRICE = re.compile(r"^\s*(?:[（(]\d+[)）]\s*|\d+[.．、]\s*)?(?:投标报价|响应报价|投标价格|报价)[：:]\s*(?:人民币)?\s*(.+?)\s*$")
_CANDIDATE_BLOCK_HEAD_RE = re.compile(
    r"^\s*(?:\d+[.．、]\s*)?第\s*([一二三四五六七八九十\d]+)\s*(?:名)?\s*(?:中标|成交)?(?:候选人|候选供应商)\s*[：:]?\s*$"
)
_CANDIDATE_BLOCK_ORG_RE = re.compile(
    r"^\s*(?:[（(]\d+[)）]\s*|\d+[.．、]\s*)?(?:单位名称|企业名称|供应商名称|候选人名称|中标候选人名称|名称)\s*[：:]\s*(.+?)\s*$"
)
_CANDIDATE_BLOCK_NUMBERED_ORG_RE = re.compile(
    r"^\s*(?:[（(]\d+[)）]|\d+[.．、])\s*(?!(?:投标报价|响应报价|投标价格|报价|得分|评分|工期|交货期|服务期|质量|项目经理|项目负责人|技术负责人|资格|资质|业绩|地址|联系)|[^（(【\[\n]{1,14}[：:])(.{3,160}?)\s*$"
)
_CANDIDATE_INLINE_RE = re.compile(
    r"(?:^|[\s\u3000，,；;。：:])第\s*([一二三四五六七八九十\d]+)\s*(?:名)?\s*(?:中标|成交)?(?:候选人|候选供应商)(?:名称)?\s*[：:]\s*([^\n，,；;。]{3,80}?)(?=[，,；;。\n]|$)"
)
_CANDIDATE_INLINE_PRICE_RE = re.compile(
    r"^\s*[，,]?\s*(?:投标报价|响应报价|投标价格|报价)\s*[：:]\s*(?:人民币)?\s*([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*(?:亿元|万元|元))"
)
_EXPLICIT_CNY_TAX_TAIL_RE = re.compile(
    r"([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*(?:亿元|万元|元))(?=\s*(?:[，,;；]?\s*(?:增值税)?税率|$))"
)
KV_AWARD_WINNER = re.compile(
    r"^(?:拟中标人|中标人名称|中标人|中标单位名称|中标单位|中标供应商名称|中标供应商|成交供应商名称|成交供应商|成交人|成交单位)$"
)
KV_AWARD_PRICE = re.compile(
    r"^(?:中标价|中标金额|中标价格|成交金额|成交价|中标[（(]成交[)）]金额|投标报价|中标总价)"
    r"(?:[（(](?:人民币)?(亿元|万元|元)(?:\s*[/／]\s*[%％])?[)）])?$"
)
KV_CANDIDATE_LABEL = re.compile(
    r"^(?:第\s*([一二三四五六七八九十\d]+)\s*(?:名)?\s*(?:中标|成交)?(?:候选人|候选供应商)(?:名称)?"
    r"|(?:中标|成交)?(?:候选人|候选供应商)\s*[（(]\s*第\s*([一二三四五六七八九十\d]+)\s*名?\s*[）)])$"
)
KV_CANDIDATE_PRICE = re.compile(
    r"^(?:投标报价|响应报价|报价|评审价|中标价|投标总价)(?:[（(](?:人民币)?(亿元|万元|元)[)）])?$"
)
USCC_EXACT = re.compile(r"[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}")
PLACEHOLDER_ORG = re.compile(r"^[-—/\\无暂无空]+$")
PENDING = re.compile(r"详见(?:PDF|pdf)?附件|见(?:PDF|pdf)?附件")
VOIDED = re.compile(r"第([一二三四五六七八九十\d]+)包[^。]*?废标")
CONSORTIUM = re.compile(r"中标供应商([^，,。]{4,60})[，,]\s*联合体成员(?:单位)?为[：:]\s*([^。]{4,200})")
MONEY_PAREN = re.compile(r"^([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*[（(](亿元|万元|元)[）)]$")
UNITS = {"元": Decimal(1), "万元": Decimal(10000), "亿元": Decimal(100000000)}
_LOT_KEY_STRIP_RE = re.compile(
    r"^(?:第\s*)?([一二三四五六七八九十]+|[0-9]+|[A-Za-z]|[A-Za-z]{1,6}[-_]?\d{1,3}[A-Za-z]?)(?:\s*(?:标段|标包|分包|包件|标项|包|标))?$"
    r"|^(?:标段|标包|分包|包件|标项|包)\s*(?:[（(]([一二三四五六七八九十]+|[0-9]+|[A-Za-z])[）)]|([一二三四五六七八九十]+|[0-9]+|[A-Za-z]))$"
)
_LOT_HEADER_WORDS = (
    "包号", "包件号", "标包号", "标段", "标段号", "标段名称", "标段编号",
    "标包", "标包名称", "标包编号", "包名称", "分包号", "分包", "分包名称", "分包编号",
    "包件", "包件名称", "包件编号", "标项", "标项号", "标项名称",
    "采购包", "采购包号", "采购包名称", "包别", "品目号",
    "标段（包）号", "标段(包)号", "标段（包）名称", "标段(包)名称", "标包(段)", "标段/包号", "包号/标段",
)


def _is_lot_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h or "")
    if cleaned in _LOT_HEADER_WORDS:
        return True
    return bool(
        re.fullmatch(
            r"(?:采购包|标段|标包|分包|包件)[（(]?(?:编号|号|名称)?[)）]?|标段[（(]包[)）](?:号|名称)",
            cleaned,
        )
    )


def _match_lot_heading(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or len(stripped) > 80:
        return None
    if SUPPLIER.match(stripped) or AMOUNT.match(stripped) or VOIDED.search(stripped):
        return None
    if re.search(r"废标|流标|终止|失败|候选人|招标人|采购人|供应商", stripped):
        return None
    m = LOT_HEAD.match(stripped)
    if not m:
        return None
    tok = next((g for g in m.groups()[:3] if g), m.group(0))
    return _lot_key(tok), stripped
_KV_LOT_LABEL_RE = re.compile(r"^(?:标段|标包|分包|包件|包)号?$|^标段[（(]包[)）]号?$")
_SINGLE_AWARD_TITLE_LOT_RE = re.compile(
    r"(?:第\s*([一二三四五六七八九十\d]+)\s*(?:标段|标包|包件|分包|包)"
    r"|(?<![A-Za-z0-9总承打])(?:标段|标包|包件|分包|包)\s*([0-9]+)"
    r"|([0-9]+)\s*(?:标段|标包)\s*$"
    r"|(?:项目|公告|公示)[）)]?\s*([一二三四五六七八九十0-9]+)\s*(?:标段|标包|包)(?=(?:公开|邀请)?(?:招标|采购|中标|成交|结果|公示|公告|$)))"
)


def _head(doc: Document) -> str:
    """标题区：前三个文本块各自的首行（PDF 文本层一页为一块，不能把正文当标题）。"""
    return "\n".join(b.get("text", "").split("\n", 1)[0] for b in doc.blocks[:3] if b["kind"] != "table")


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


def _lot_key(raw: str) -> str:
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


class ResultNoticeExtractor:
    id = "proc.result-notice"
    version = "0.2.26"
    fact_types = ("tendering.notice",)
    gold_notice_types = ("award", "candidate")
    # 与人工映射对照评测的关键字段（mq-corpus check --gold reviewed）；* 匹配数组下标。
    gold_fields = (
        "/notice_type", "/title/value", "/project_code/value", "/buyer/name_raw", "/method",
        "/award_amount/value", "/result_details_pending",
        "/lots/*/lot_key", "/lots/*/ending/ending_type", "/lots/*/conditions/contract_pricing/value",
        "/lots/*/bid_results/*/stage", "/lots/*/bid_results/*/result_kind", "/lots/*/bid_results/*/is_winner",
        "/lots/*/bid_results/*/rank", "/lots/*/bid_results/*/bidder/name_raw", "/lots/*/bid_results/*/bidder/uscc",
        "/lots/*/bid_results/*/price/value", "/lots/*/bid_results/*/price_kind",
        "/lots/*/bid_results/*/consortium_members/*/name_raw",
    )

    def applies(self, doc: Document, source: dict) -> bool:
        if primary := primary_title(doc):
            return primary.kind in RESULT_KINDS
        head = _head(doc)
        first_line = next((line for line in head.splitlines() if line.strip()), "")
        if first_line:
            classified = classify_title_text(first_line)
            if classified is not None:
                return classified in RESULT_KINDS
        if bool(RESULT_TITLE.search(head)) and not NOT_RESULT.search(head):
            return True
        if not NOT_RESULT.search(head) and "合同编号" not in head and self._has_body_result_section(doc):
            return True
        return False

    def _has_body_result_section(self, doc: Document) -> bool:
        """无一级标题的省级站点（如河南政采）按正文“二/三、中标(成交)情况”识别结果公告。"""
        non_tables = [b for b in doc.blocks if b["kind"] != "table"]
        prefix = "\n".join(b.get("text", "") for b in non_tables[:5])
        if any(tok in prefix for tok in ("合同编号", "废标", "流标", "更正内容", "终止公告")):
            return False
        return any(
            BODY_RESULT_SECTION.match(line.strip())
            for b in non_tables
            for line in b.get("text", "").splitlines()
        )

    def extract(self, doc: Document, ctx: ExtractionContext) -> ExtractionResult:
        res = ExtractionResult()
        primary = primary_title(doc)
        if primary is not None:
            candidate = primary.kind == "candidate"
            framework = primary.kind == "framework"
            title = primary.span if primary.kind in RESULT_KINDS else None
            if title is not None and (_GENERIC_RESULT_TITLE_RE.fullmatch(title.text.strip()) or UI_BANNER_LINE.match(title.text.strip())):
                title = self._project_name_title(doc) or title
        else:
            head = _head(doc)
            candidate = bool(CANDIDATE.search(head))
            framework = "入围" in head and not candidate
            title = self._title(doc)
        if title is None:
            res.warnings.append({"code": "MISSING_KEY_FIELD", "message": "未识别标题"})
            return res
        if not candidate and not BODY_RESULT_EXPLICIT.search(title.text) and self._body_declares_candidate(doc):
            candidate = True
            framework = False
        fact: dict = {"notice_type": "candidate" if candidate else "award", "title": ctx.text(title)}
        attach_title_subject_categories(ctx, fact, title)
        attach_procurement_category(doc, fact, title)
        code = extract_project_code(doc)
        if code is None or len(code.text) > 128:
            code = self._first(doc, CODE)
        if code is not None and len(code.text) <= 128:
            fact["project_code"] = ctx.text(code)
        if framework and self._first(doc, re.compile(r"框架协议采购")) is not None:
            fact["method"] = "framework"
        buyer_span = self._buyer(doc)
        if buyer_span is not None:
            fact["buyer"] = ctx.org(buyer_span)
            attach_org_uscc(doc, ctx, fact["buyer"], span=buyer_span)
        loc_span = find_region_span(doc, buyer_span=buyer_span)
        if loc_span is None:
            loc_span = find_title_region_span(doc, title)
        if loc_span is None:
            loc_span = find_buyer_region_span(doc, buyer_span)
        if loc_span is None:
            loc_span = find_source_area_region_span(doc)
        if (
            loc := resolve_fallback_location(
                doc,
                ctx,
                loc_span=loc_span,
                project_code_span=code,
                title_span=title,
            )
        ) is not None:
            fact["location"] = loc
        published = extract_published_at(doc, ctx)
        if published is not None:
            fact["published_at"] = published
        warnings: list[dict] = []
        if candidate:
            lots = self._candidates(doc, ctx)
        elif framework:
            lots = self._framework(doc, ctx)
            if not lots:
                lots = self._awards(doc, ctx, fact, warnings)
        else:
            lots = self._awards(doc, ctx, fact, warnings)
        if not any(lot.get("bid_results") for lot in lots) and not fact.get("result_details_pending"):
            if self._has_pending_attachment_body(doc):
                fact["result_details_pending"] = True
                warnings.append({"code": "RESULT_DETAILS_PENDING", "message": "结果明细仅在附件中，不伪造中标人或候选人"})
        fact["lots"] = lots or [{"lot_key": "1"}]
        if warnings:
            fact["quality"] = {"status": "warning", "warnings": warnings}
        if not any(lot.get("bid_results") for lot in fact["lots"]) and not fact.get("result_details_pending"):
            res.warnings.append({"code": "NO_RESULT", "message": "未识别任何结果"})
        res.facts.append(fact)
        used_refs = {ref for _, ref in evidence_links([fact])}
        for k in list(ctx.evidence):
            if k not in used_refs:
                del ctx.evidence[k]
        return res

    # ---------- 通用 ----------
    @staticmethod
    def _project_name_title(doc: Document) -> Span | None:
        for b in doc.blocks[:10]:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            offset = 0
            for raw_line in text.splitlines(keepends=True):
                line = raw_line.rstrip("\r\n")
                if (m := BODY_PROJECT_NAME.match(line)):
                    raw_val = m.group(1)
                    val = raw_val.strip()
                    if val:
                        s = m.start(1) + (len(raw_val) - len(raw_val.lstrip()))
                        e = s + len(val)
                        return TextUnit(text, b["index"]).span(offset + s, offset + e)
                offset += len(raw_line)
        labeled = doc.find_labeled(["采购项目名称", "项目名称", "标段名称"])
        if labeled is not None and labeled.text.strip() and not UI_BANNER_LINE.match(labeled.text.strip()):
            return labeled
        return None

    def _title(self, doc: Document) -> Span | None:
        """明确的采购结果公告标题优先；避开前端按钮横幅与纯类型标题时取“采购项目名称”；其他格式取首块首行。"""
        candidates = sorted(doc.blocks[:3], key=lambda b: not b.get("text", "").endswith("采购的结果公告"))
        first_span: Span | None = None
        saw_banner = False
        for b in candidates:
            text = b.get("text", "")
            if b["kind"] == "table" or not text.strip():
                continue
            line = text.split("\n", 1)[0]
            unit = TextUnit(text, b["index"])
            start = len(line) - len(line.lstrip())
            end = len(line.rstrip())
            if end <= start:
                continue
            cand = unit.span(start, end)
            if UI_BANNER_LINE.match(cand.text.strip()):
                saw_banner = True
                if first_span is None:
                    first_span = cand
                continue
            first_span = cand
            break
        if first_span is not None and (saw_banner or UI_BANNER_LINE.match(first_span.text.strip()) or _GENERIC_RESULT_TITLE_RE.fullmatch(first_span.text.strip())):
            if (proj := self._project_name_title(doc)) is not None:
                return proj
        return first_span

    def _first(self, doc: Document, pattern: re.Pattern, group: int = 1) -> Span | None:
        for u in doc.units():
            if (m := pattern.search(u.text)):
                g = group if pattern.groups >= group else 0
                return u.span(m.start(g), m.end(g))
        return None

    def _buyer(self, doc: Document) -> Span | None:
        """招标人/采购人：优先复用 _common.extract_buyer（覆盖采购人/招标人小节、表格KV与叙述正文），失败再走宽容正则。"""
        common_buyer = clean_org_span(extract_buyer(doc))
        if common_buyer is not None and not is_buyer_header_noise(common_buyer.text) and _within_org_bytes(common_buyer):
            return common_buyer
        label = re.compile(r"(?:^|[\s.．、\d])(?:招\s*标\s*人|招\s*标\s*单\s*位|采\s*购\s*人|采\s*购\s*单\s*位|建\s*设\s*单\s*位|发\s*包\s*人|项\s*目\s*业\s*主|业\s*主\s*单\s*位)[：:]\s*([^\n，,。；;]{4,80})", re.M)
        for u in doc.units():
            if (m := label.search(u.text)):
                bs, be = m.start(1), m.end(1)
                seg = u.text[bs:be]
                if cue := re.search(r"[\s　]+\S{2,12}[：:]|[（(]\s*(?:电话|联系电话|地址|联系地址|联系人|统一社会信用代码|信用代码)[：:]", seg):
                    be = bs + cue.start()
                while be > bs and u.text[be - 1] in " \t　:：":
                    be -= 1
                if be > bs:
                    cand = clean_org_span(u.span(bs, be))
                    if cand is not None and not is_buyer_header_noise(cand.text) and _within_org_bytes(cand):
                        return cand
        section = False
        for b in doc.blocks:
            text = b.get("text", "")
            if b["kind"] == "table":
                continue
            if re.search(r"采购人信息|招标人信息|建设单位信息|发包人信息|业主信息|采购单位信息|招标单位信息|集中采购(?:实施)?机构信息", text):
                section = True
                continue
            if section:
                if (m := re.match(r"^\s*(?:单位)?名\s*称[：:]\s*(\S.{2,60}?)\s*$", text)):
                    cand = clean_org_span(TextUnit(text, b["index"]).span(m.start(1), m.end(1)))
                    if cand is not None and not is_buyer_header_noise(cand.text) and _within_org_bytes(cand):
                        return cand
                if re.search(r"代理机构信息|项目联系方式", text):
                    break
        # 表格排版的采购人信息：文本单元保留换行，仍按小节边界读取。
        for u in doc.units():
            m = re.search(r"(?:采购人信息|招标人信息|建设单位信息|采购单位信息|招标单位信息|集中采购(?:实施)?机构信息)\s+(?:单位)?名\s*称[：:]\s*([^\n]+)", u.text)
            if m:
                cand = clean_org_span(u.span(m.start(1), m.end(1)))
                if cand is not None and not is_buyer_header_noise(cand.text) and _within_org_bytes(cand):
                    return cand
        for raw_cand in iter_labeled(doc, [
            "招标人", "招标人名称", "招标单位", "采购人", "采购人名称", "采购单位",
            "发包人", "发包人名称", "建设单位", "建设单位名称", "公示单位",
            "项目业主", "业主单位", "招标人（项目业主）", "招标人(项目业主)",
        ], skip_horizontal_table_headers=True, unwrap_org=True):
            found = clean_org_span(raw_cand)
            if found is not None and not is_buyer_header_noise(found.text) and _within_org_bytes(found):
                return found
        return None

    @staticmethod
    def _signature_date(doc: Document) -> Span | None:
        last = None
        for b in doc.blocks:
            text = b.get("text", "")
            if text.startswith("附件"):
                break
            if b["kind"] == "paragraph" and DATE_ONLY.match(text.strip()):
                last = doc.block_span(b["index"])
        return last

    @staticmethod
    def _body_declares_candidate(doc: Document) -> bool:
        """包装页标题只写“中标公示”但正文开头明确声明为候选人公示时，重分类为 candidate（忽略附件引用）。"""
        early = [
            b.get("text", "")
            for b in doc.blocks[1:12]
            if b["kind"] != "table" and not BODY_ATTACHMENT_LINE.match(b.get("text", ""))
        ]
        if any(BODY_RESULT_EXPLICIT.search(t) for t in early):
            return False
        return any(BODY_CANDIDATE_HEAD.match(t) or BODY_CANDIDATE_DECL.search(t) for t in early)

    @staticmethod
    def _has_pending_attachment_body(doc: Document) -> bool:
        return any(PENDING.search(u.text) for u in doc.units())

    def _money(self, ctx: ExtractionContext, span: Span, default_unit: str | None = None) -> dict | None:
        if UNIT_RATE_PREFIX_RE.search(span.text) and (tm := EXPLICIT_TOTAL_PRICE_LABEL_RE.search(span.text)):
            tot_txt = tm.group(1).strip()
            tot_span = Span(
                text=tot_txt,
                block=span.block,
                char_start=span.char_start + tm.start(1),
                char_end=span.char_start + tm.end(1),
                row=span.row,
                col=span.col,
            )
            if (m := self._money(ctx, tot_span, default_unit=default_unit)) is not None:
                m["raw"] = span.text
                return m
        if (m := ctx.money(span, default_unit=default_unit)) is not None:
            return m
        if (p := MONEY_PAREN.match(span.text)):     # “284.8630000（万元）”
            try:
                value = Decimal(re.sub(r"[,\s]+", "", p.group(1))) * UNITS[p.group(2)]
            except InvalidOperation:
                return None
            text = format(value.normalize(), "f")
            return {"value": text, "currency": "CNY", "raw": span.text, "prov": ctx.prov(span, 0.95)}
        return None

    def _result(self, ctx: ExtractionContext, lot_key: str, stage: str, bidder: Span, seq: int, *, attach_uscc: bool = True) -> dict:
        bidder_obj = ctx.org(bidder)
        if attach_uscc:
            attach_org_uscc(ctx.doc, ctx, bidder_obj, span=bidder, allow_next_blocks=True)
        return {"id": ctx.new_id("bdr", lot_key, stage, str(seq), bidder.text), "stage": stage, "bidder": bidder_obj}

    _PERCENT_OR_RATE_RE = re.compile(
        r"[%％]|费率|折扣|下浮|让利|折率|系数|比例|比率|优惠率|报价率|取费率|收费率|得分|评标得分"
    )
    _CONSORTIUM_CELL_CUE_RE = re.compile(
        r"联合体|牵头|成员|组成的|主办方|主标人|共同投标|[（(]\s*(?:主|成)\s*[）)]|联合(?:投标|中标|承包)"
    )

    def _fold_same_rank_candidate_consortiums(self, results: list[dict]) -> list[dict]:
        """Fold same-rank multi-row candidate entries sharing blank prices or consortium cues into lead + consortium_members."""
        if len(results) < 2:
            return results
        by_rank: dict[int, list[int]] = {}
        for idx, res in enumerate(results):
            r = res.get("rank")
            if isinstance(r, int) and r >= 1 and res.get("stage") == "candidate":
                by_rank.setdefault(r, []).append(idx)
        skip_idxs: set[int] = set()
        for idxs in by_rank.values():
            if len(idxs) < 2:
                continue
            group = [results[i] for i in idxs]
            if not (all("price" not in g for g in group) or any(g.get("consortium_members") for g in group)):
                continue
            prices = {
                (g.get("price") or {}).get("value")
                for g in group
                if isinstance(g.get("price"), dict) and (g.get("price") or {}).get("value") is not None
            }
            if len(prices) > 1:
                continue
            lead = results[idxs[0]]
            lead_name = ((lead.get("bidder") or {}).get("name_raw") or "").strip()
            seen = {(clean_org_name(lead_name) or lead_name).lower()} if lead_name else set()
            members = list(lead.get("consortium_members") or ())
            for m in members:
                if isinstance(m, dict):
                    mn = (m.get("name_raw") or "").strip()
                    if mn:
                        seen.add((clean_org_name(mn) or mn).lower())
            for extra_idx in idxs[1:]:
                skip_idxs.add(extra_idx)
                eb = results[extra_idx].get("bidder")
                if isinstance(eb, dict):
                    en = (eb.get("name_raw") or "").strip()
                    ek = (clean_org_name(en) or en).lower()
                    if en and ek not in seen:
                        seen.add(ek)
                        members.append(eb)
                for em in results[extra_idx].get("consortium_members") or ():
                    if isinstance(em, dict):
                        mn = (em.get("name_raw") or "").strip()
                        mk = (clean_org_name(mn) or mn).lower()
                        if mn and mk not in seen:
                            seen.add(mk)
                            members.append(em)
            if members:
                lead["consortium_members"] = members
        return [r for idx, r in enumerate(results) if idx not in skip_idxs]

    def _append_cell_org_results(
        self,
        ctx: ExtractionContext,
        lot_key: str,
        stage: str,
        results: list[dict],
        org_spans: list[Span],
        raw_cell_text: str,
        *,
        rank: int | None = None,
        result_kind: str | None = None,
        is_winner: bool | None = None,
        force_consortium: bool = False,
    ) -> list[dict]:
        """Emit either one consortium bid_result (lead + consortium_members) or separate bid_results."""
        if not org_spans:
            return []
        treat_as_consortium = len(org_spans) > 1 and (
            force_consortium or bool(self._CONSORTIUM_CELL_CUE_RE.search(raw_cell_text or ""))
        )
        if treat_as_consortium:
            lead = org_spans[0]
            res_entry = self._result(ctx, lot_key, stage, lead, len(results))
            if result_kind is not None:
                res_entry["result_kind"] = result_kind
            if is_winner is not None:
                res_entry["is_winner"] = is_winner
            if rank is not None:
                res_entry["rank"] = rank
            lead_key = (clean_org_name(lead.text) or lead.text.strip()).lower()
            seen_members: set[str] = {lead_key, lead.text.strip()}
            members: list[dict] = []
            for m_span in org_spans[1:]:
                m_raw = m_span.text.strip()
                m_key = (clean_org_name(m_raw) or m_raw).lower()
                if m_raw in seen_members or m_key in seen_members:
                    continue
                seen_members.add(m_raw)
                seen_members.add(m_key)
                members.append(ctx.org(m_span))
            if members:
                res_entry["consortium_members"] = members
            results.append(res_entry)
            return [res_entry]

        created: list[dict] = []
        for s in org_spans:
            res_entry = self._result(ctx, lot_key, stage, s, len(results))
            if result_kind is not None:
                res_entry["result_kind"] = result_kind
            if is_winner is not None:
                res_entry["is_winner"] = is_winner
            if rank is not None:
                res_entry["rank"] = rank
            results.append(res_entry)
            created.append(res_entry)
        return created

    def _attach_candidate_price(
        self,
        ctx: ExtractionContext,
        result: dict,
        price_span: Span,
        *,
        default_unit: str | None = None,
        header: str = "",
        force_unit: bool = False,
    ) -> None:
        val_text = price_span.text.strip()
        if self._PERCENT_OR_RATE_RE.search(val_text):
            return
        dual_rate_header = bool(self._PERCENT_OR_RATE_RE.search(header) and not any(u in val_text for u in ("元", "万元", "亿元")))
        if dual_rate_header and default_unit not in ("元", "万元", "亿元"):
            return
        if "/" in header and is_unit_rate_price(val_text):
            return
        clean_header = re.sub(r"[/／]\s*[%％]", "", header)
        is_unit = force_unit or is_unit_rate_price(val_text, header=clean_header)
        if (money := self._money(ctx, price_span, default_unit=default_unit)) is not None:
            if dual_rate_header and Decimal(money["value"]) < Decimal(1000):
                return
            result["price"] = money
            result["price_kind"] = "unit" if is_unit else "total"
            result["price_kind_prov"] = money["prov"]

    # ---------- 中标（成交）结果 ----------
    def _awards(self, doc: Document, ctx: ExtractionContext, fact: dict, warnings: list[dict]) -> list[dict]:
        lots: dict[str, dict] = {}
        self._award_paragraphs(doc, ctx, lots, fact, warnings)
        if not lots:
            self._award_tables(doc, ctx, lots, fact)
        if not lots:
            self._award_pdf_lines(doc, ctx, lots, warnings)
        if not lots:
            self._award_kv_tables(doc, ctx, lots, fact, warnings)
        if not lots:
            self._award_inline_labeled(doc, ctx, lots, fact, warnings)
        self._consortium(doc, ctx, lots)
        self._voided(doc, ctx, lots)
        self._attach_awarded_item_manufacturers(doc, ctx, lots)
        self._attach_awarded_items_by_lot(doc, ctx, lots)
        title_text = (
            fact["title"]["value"]
            if isinstance(fact.get("title"), dict) and isinstance(fact["title"].get("value"), str)
            else ""
        )
        if (
            len(lots) >= 2
            and title_text
            and not re.search(
                r"(?:[、,，至~～\-—及和与/／]\s*(?:(?:第\s*)?[一二三四五六七八九十0-9]+\s*(?:标段|标包|包件|分包|包)|(?:标段|标包|包件|分包|包)\s*[0-9]+)"
                r"|(?:第\s*)?[一二三四五六七八九十0-9]+\s*[、,，至~～\-—及和与/／]\s*[一二三四五六七八九十0-9]+\s*(?:标段|标包|包件|分包|包))",
                title_text,
            )
        ):
            alnum_matches = list(ALPHANUM_LOT_CODE_RE.finditer(title_text))
            if len(alnum_matches) == 1:
                alnum_lot = alnum_matches[0].group(1)
                if alnum_lot in lots and lots[alnum_lot].get("bid_results"):
                    lots = {alnum_lot: lots[alnum_lot]}
                    fact.pop("award_amount", None)
            matches = list(_SINGLE_AWARD_TITLE_LOT_RE.finditer(title_text))
            if len(matches) == 1 and len(lots) >= 2:
                tok = next((g for g in matches[0].groups() if g), None)
                title_lot = _lot_key(tok) if tok else None
                if title_lot and title_lot in lots and lots[title_lot].get("bid_results"):
                    lots = {title_lot: lots[title_lot]}
                    fact.pop("award_amount", None)
        if len(lots) == 1 and "1" in lots and title_text:
            alnum_matches = list(ALPHANUM_LOT_CODE_RE.finditer(title_text))
            if len(alnum_matches) == 1:
                alnum_lot = alnum_matches[0].group(1)
                only = lots.pop("1")
                only["lot_key"] = alnum_lot
                lots[alnum_lot] = only
        for lot in lots.values():
            brs = lot.get("bid_results")
            if isinstance(brs, list) and len(brs) > 1:
                lot["bid_results"] = self._dedupe_lot_bid_results(brs)
        if fact.get("result_details_pending"):
            lots.setdefault("1", {"lot_key": "1"})
        return list(lots.values())

    @staticmethod
    def _dedupe_lot_bid_results(results: list[dict]) -> list[dict]:
        """Merge duplicate same-lot bid_results entries with matching normalized bidder, stage, and winner flag."""
        deduped: list[dict] = []
        by_key: dict[tuple[str, str, object], dict] = {}
        for entry in results:
            if not isinstance(entry, dict):
                continue
            bidder = entry.get("bidder") or {}
            bname = bidder.get("name_raw") or ""
            bnorm = (clean_org_name(bname) or bname.strip()).lower()
            if not bnorm:
                deduped.append(entry)
                continue
            k = (bnorm, str(entry.get("stage") or ""), entry.get("is_winner"))
            prev = by_key.get(k)
            if prev is None:
                by_key[k] = entry
                deduped.append(entry)
                continue
            for opt_k in ("price", "price_kind", "price_kind_prov"):
                if opt_k not in prev and opt_k in entry:
                    prev[opt_k] = entry[opt_k]
            prev_b = prev.setdefault("bidder", {})
            for b_k in ("uscc", "uscc_prov", "address"):
                if b_k not in prev_b and b_k in bidder:
                    prev_b[b_k] = bidder[b_k]
            if isinstance(entry.get("awarded_items"), list):
                p_items = prev.setdefault("awarded_items", [])
                for ai in entry["awarded_items"]:
                    if isinstance(ai, dict) and not any((x.get("name") or {}).get("value") == (ai.get("name") or {}).get("value") for x in p_items):
                        p_items.append(ai)
        return deduped

    def _award_paragraphs(self, doc, ctx, lots, fact, warnings) -> None:
        """“第N包：/供应商名称：X/中标（成交）金额：Y”；无包头时为未分包。"""
        current = None
        pending_result = None
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            if (lh := _match_lot_heading(text)) is not None:
                current = lh[0]
                pending_result = None
                continue
            unit = TextUnit(text, b["index"])
            if (m := SUPPLIER.match(text)):
                if PENDING.search(m.group(1)):
                    fact["result_details_pending"] = True
                    warnings.append({"code": "RESULT_DETAILS_PENDING", "message": "中标人仅在附件中，不将“详见附件”当作组织"})
                    pending_result = None
                    continue
                raw_sup_span = unit.span(m.start(1), m.end(1))
                org_spans = [
                    s
                    for s in clean_org_spans_from_cell(raw_sup_span, max_bytes=MAX_ORG_NAME_BYTES)
                    if not PLACEHOLDER_ORG.fullmatch(s.text) and not _is_header_noise_org(s.text)
                ]
                if not org_spans:
                    pending_result = None
                    continue
                key = current or "1"
                lot = lots.setdefault(key, {"lot_key": key})
                results = lot.setdefault("bid_results", [])
                created = self._append_cell_org_results(
                    ctx, key, "award", results, org_spans, raw_sup_span.text,
                    result_kind="contract_award", is_winner=True, force_consortium=False,
                )
                pending_result = created[0] if len(created) == 1 else None
                continue
            if (m := AMOUNT.match(text)):
                span = unit.span(m.start(1), m.end(1))
                is_unit = is_unit_rate_price(span.text)
                if pending_result is not None and "price" not in pending_result:
                    if (money := self._money(ctx, span)) is not None:
                        pending_result["price"] = money
                        pending_result["price_kind"] = "unit" if is_unit else "total"
                        pending_result["price_kind_prov"] = money["prov"]
                elif not is_unit and "award_amount" not in fact and (
                    fact.get("result_details_pending")
                    or len((lots.get(current or "1") or {}).get("bid_results") or []) > 1
                ):
                    if (money := self._money(ctx, span)) is not None:
                        fact["award_amount"] = money

    def _award_tables(self, doc, ctx, lots, fact: dict | None = None) -> None:
        """结果表：支持首行或次行（跨列标题横幅后）表头、标准含金额列结果表、及无金额列（包号/标包+中标人/成交人）结果表。"""
        last_schema: tuple[int, int, int | None, int | None, int | None, int | None, int | None, tuple[str, ...]] | None = None
        for b in doc.blocks:
            if b["kind"] != "table":
                if _CONTINUATION_RESET_RE.search(b.get("text", "")):
                    last_schema = None
                continue
            grid = doc.table_grid(b["index"])
            if not grid:
                continue
            header_idx, header, from_winner_banner = _resolve_award_table_header(grid)
            name_col = next((i for i, h in enumerate(header) if _is_winner_name_header(h, allow_generic_org=from_winner_banner)), None)
            price_col = next((i for i, h in enumerate(header) if _is_award_price_header(h)), None)
            is_kv = (
                header_idx == 0
                and name_col is not None
                and price_col is not None
                and _looks_like_kv_row0(grid[0], name_col, price_col)
            )
            if is_kv:
                last_schema = None
                continue

            has_explicit_lot_col = any(
                _NO_PRICE_AWARD_ANCHOR_RE.fullmatch(re.sub(r"\s+", "", h)) for h in header
            )
            is_valid_no_price = (
                name_col is not None
                and price_col is None
                and has_explicit_lot_col
                and len(grid) >= header_idx + 2
                and _STRICT_AWARD_WINNER_COL_RE.fullmatch(re.sub(r"\s+", "", header[name_col])) is not None
            )

            continuation = False
            if name_col is not None and (price_col is not None or is_valid_no_price):
                lot_col, lot_name_col = _detect_lot_cols(header)
                uscc_col = next((i for i, h in enumerate(header) if "信用代码" in re.sub(r"\s+", "", h)), None)
                addr_col = next((i for i, h in enumerate(header) if "地址" in re.sub(r"\s+", "", h)), None)
                unit_col = next((i for i, h in enumerate(header) if re.sub(r"\s+", "", h) in _HENAN_UNIT_HEADERS), None)
                mfr_col, item_col, brand_col, model_col, qty_col, unit_price_col, item_unit_col = _detect_item_cols(header)
                if unit_col is not None and price_col is not None:
                    last_schema = (len(header), name_col, price_col, lot_col, uscc_col, addr_col, unit_col, tuple(header))
                else:
                    last_schema = None
                cur_header = tuple(header)
                data_rows = enumerate(grid[header_idx + 1 :], start=header_idx + 1)
            elif (
                last_schema is not None
                and last_schema[2] is not None
                and last_schema[6] is not None
                and len(grid[0]) == last_schema[0]
                and (uc := grid[0][last_schema[6]]) is not None
                and uc.text.strip() in _STRICT_CNY_UNITS
                and not any(any(w in re.sub(r"\s+", "", s.text) for w in _CONTINUATION_HEADER_WORDS) for s in grid[0] if s is not None)
            ):
                _, name_col, price_col, lot_col, uscc_col, addr_col, unit_col, cur_header = last_schema
                _, lot_name_col = _detect_lot_cols(list(cur_header))
                mfr_col, item_col, brand_col, model_col, qty_col, unit_price_col, item_unit_col = _detect_item_cols(list(cur_header))
                continuation = True
                data_rows = enumerate(grid, start=0)
            else:
                # HTML 嵌套结果表被规范化为外表单元格中的多行文本；只接收完整、明确的单中标人折扣率行。
                # 折扣率保留为合同定价原文，不能塞进 money 或 A02 的 amount。
                for u in doc.units():
                    if u.block != b["index"]:
                        continue
                    m = re.fullmatch(r"\s*中标供应商名称\s+采购内容\s+中标（成交）金额\s+([^\n]+)\s*\n[^\n]+\n\s*([0-9]+(?:\.[0-9]+)?%)\s*", u.text)
                    if m and not lots:
                        cand_span = clean_org_span(u.span(m.start(1), m.end(1)))
                        if not _within_org_bytes(cand_span) or _is_header_noise_org(cand_span.text):
                            continue
                        key = "1"
                        result = self._result(ctx, key, "award", cand_span, 0)
                        result.update(result_kind="contract_award", is_winner=True)
                        lots[key] = {"lot_key": key, "bid_results": [result],
                                     "conditions": {"contract_pricing": ctx.text(u.span(m.start(2), m.end(2)))}}
                continue

            rate_spans: dict[str, list[Span]] = {}
            non_rate_lots: set[str] = set()
            hdr_unit = None
            if price_col is not None:
                hdr_unit = "亿元" if "亿元" in cur_header[price_col] else ("万元" if "万元" in cur_header[price_col] else ("元" if "元" in cur_header[price_col] else None))
            rows_list = list(data_rows)
            valid_rows: list[tuple[list, CellSpan, list[Span], str]] = []
            price_cell_refs: dict[tuple[int, int], int] = {}
            for r, row in rows_list:
                raw_name_cell = row[name_col] if name_col < len(row) else None
                if raw_name_cell is None or raw_name_cell.col != name_col:
                    continue
                lot_cell = row[lot_col] if (lot_col is not None and lot_col < len(row)) else None
                if raw_name_cell.row != r:
                    allow_rowspan_winner = (
                        lot_col is not None
                        and lot_cell is not None
                        and lot_cell.row == r
                        and grid[raw_name_cell.row][lot_col] is not None
                        and _lot_key(lot_cell.text) != _lot_key(grid[raw_name_cell.row][lot_col].text)
                    )
                    if not allow_rowspan_winner:
                        continue
                org_spans = [
                    s
                    for s in clean_org_spans_from_cell(raw_name_cell, max_bytes=MAX_ORG_NAME_BYTES)
                    if not PENDING.search(s.text)
                    and not PLACEHOLDER_ORG.fullmatch(s.text)
                    and not _is_header_noise_org(s.text)
                ]
                if not org_spans:
                    continue
                key = _lot_key(lot_cell.text) if lot_cell is not None and lot_cell.text.strip() else "1"
                valid_rows.append((row, raw_name_cell, org_spans, key))
                if price_col is not None and price_col < len(row) and (p := row[price_col]) is not None and p.text.strip():
                    price_cell_refs[(p.row, p.col)] = price_cell_refs.get((p.row, p.col), 0) + 1

            name_col_idx = name_col
            for row, raw_name_cell, org_spans, key in valid_rows:
                lot = lots.setdefault(key, {"lot_key": key})
                name_source_cell = None
                if lot_name_col is not None and lot_name_col < len(row):
                    name_source_cell = row[lot_name_col]
                elif lot_col is not None and re.sub(r"\s+", "", cur_header[lot_col]).endswith("名称") and lot_col < len(row):
                    name_source_cell = row[lot_col]
                if name_source_cell is not None:
                    lt = sanitize_lot_name(name_source_cell.text)
                    if lt and len(lt) >= 2 and not lt.isdigit() and not PLACEHOLDER_ORG.fullmatch(lt):
                        lot.setdefault("name", ctx.text(name_source_cell))
                results = lot.setdefault("bid_results", [])
                reused_res: dict | None = None
                if len(org_spans) == 1:
                    cand_norm = (clean_org_name(org_spans[0].text) or org_spans[0].text).strip().lower()
                    for existing in results:
                        ex_raw = ((existing.get("bidder") or {}).get("name_raw")) or ""
                        ex_norm = (clean_org_name(ex_raw) or ex_raw).strip().lower()
                        if ex_norm and ex_norm == cand_norm and existing.get("stage") == "award" and existing.get("result_kind") == "contract_award":
                            reused_res = existing
                            break
                if reused_res is not None:
                    created = [reused_res]
                else:
                    created = self._append_cell_org_results(
                        ctx, key, "award", results, org_spans, raw_name_cell.text,
                        result_kind="contract_award", is_winner=True,
                    )
                first_res = created[0]
                if len(org_spans) == 1:
                    if "uscc" not in first_res["bidder"] and uscc_col is not None and (u := row[uscc_col]) and re.fullmatch(r"[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}", u.text):
                        first_res["bidder"]["uscc"] = u.text
                        first_res["bidder"]["uscc_prov"] = ctx.prov(u, 0.95)
                    if addr_col is not None and (a := row[addr_col]) and "address" not in first_res["bidder"]:
                        first_res["bidder"]["address"] = ctx.text(a)
                if item_col is not None and len(created) == 1 and name_col_idx != item_col:
                    if (aitem := self._extract_table_awarded_item(
                        ctx, row, cur_header, item_col, brand_col, model_col, mfr_col, qty_col, unit_price_col, item_unit_col,
                    )) is not None and any(k in aitem for k in ("brand", "model", "manufacturer", "quantity", "unit_price")):
                        aitems = first_res.setdefault("awarded_items", [])
                        if not any((ai.get("name") or {}).get("value") == (aitem.get("name") or {}).get("value") for ai in aitems):
                            aitems.append(aitem)

                if price_col is None or (reused_res is not None and "price" in reused_res):
                    continue

                uc_txt = row[unit_col].text.strip() if (unit_col is not None and unit_col < len(row) and row[unit_col] is not None) else ""
                is_pct_unit = bool(uc_txt and ("%" in uc_txt or "％" in uc_txt or uc_txt == "折"))
                strict_unit = uc_txt if uc_txt in _STRICT_CNY_UNITS else None
                if is_pct_unit or (uc_txt and strict_unit is None):
                    non_rate_lots.add(key)
                elif (p := row[price_col]):
                    is_unit = is_unit_rate_price(p.text, header=cur_header[price_col])
                    eff_unit = strict_unit if strict_unit is not None else (None if continuation else hdr_unit)
                    if price_cell_refs.get((p.row, p.col), 0) > 1:
                        if fact is not None and "award_amount" not in fact and not is_unit:
                            if (money := self._money(ctx, p, default_unit=eff_unit)):
                                fact["award_amount"] = money
                        non_rate_lots.add(key)
                    elif (money := self._money(ctx, p, default_unit=eff_unit)):
                        if len(created) == 1:
                            first_res["price"] = money
                            first_res["price_kind"] = "unit" if is_unit else "total"
                            first_res["price_kind_prov"] = money["prov"]
                        elif fact is not None and "award_amount" not in fact and not is_unit:
                            fact["award_amount"] = money
                        non_rate_lots.add(key)
                    elif re.fullmatch(r"[0-9]+(?:\.[0-9]+)?%", p.text.strip()):
                        rate_spans.setdefault(key, []).append(p)
                    else:
                        non_rate_lots.add(key)
                else:
                    non_rate_lots.add(key)
            for key, spans in rate_spans.items():
                if key in non_rate_lots or not spans:
                    continue
                if len({s.text.strip() for s in spans}) == 1 and "contract_pricing" not in lots[key].get("conditions", {}):
                    lots[key].setdefault("conditions", {})["contract_pricing"] = ctx.text(spans[0])

    def _award_pdf_lines(self, doc, ctx, lots, warnings) -> None:
        """文本层中的“中标人N：X，投标报价：[年单价合计]Y”（多名中标人共享同一采购、未分包）。"""
        found = []
        for u in doc.units():
            for m in PDF_WINNER.finditer(u.text):
                found.append((u, m))
        if not found:
            return
        key = "unpartitioned" if len(found) > 1 else "1"
        lot = lots.setdefault(key, {"lot_key": key})
        results = lot.setdefault("bid_results", [])
        unit_sum = False
        for u, m in found:
            bidder_span = clean_org_span(u.span(m.start(1), m.end(1)))
            if bidder_span is None or not _within_org_bytes(bidder_span):
                continue
            result = self._result(ctx, key, "award", bidder_span, len(results))
            result.update(result_kind="contract_award", is_winner=True)
            price_span = u.span(m.start(3), m.end(3))
            if (money := self._money(ctx, price_span)) is not None:
                result["price"] = money
                is_unit = is_unit_rate_price(u.text, end_pos=m.end(3))
                kind_span = u.span(m.start(2), m.end(2)) if m.group(2) else price_span
                if m.group(2):
                    result["price_kind"] = "annual_unit_sum"
                elif is_unit:
                    result["price_kind"] = "unit"
                else:
                    result["price_kind"] = "total"
                result["price_kind_prov"] = ctx.prov(kind_span, 0.95)
                unit_sum = unit_sum or bool(m.group(2))
            results.append(result)
        for u in doc.units():
            if (m := re.search(r"中标签约价[：:][^\n]*", u.text)):
                lot.setdefault("conditions", {})["contract_pricing"] = ctx.text(u.span(m.start(), m.end()), 0.9)
                break
        if unit_sum:
            warnings.append({"code": "UNIT_SUM_NOT_TOTAL", "message": "报价为年单价合计，不能当项目总额或累加为总成交额"})

    def _award_inline_labeled(
        self,
        doc: Document,
        ctx: ExtractionContext,
        lots: dict[str, dict],
        fact: dict,
        warnings: list[dict],
    ) -> None:
        """Fallback for inline prose/block-pair award labels (e.g. 上海公资 公示内容：...，中标人：X，中标价：Y)."""
        winner_labels = [
            "中标人名称", "中标供应商名称", "成交供应商名称", "中标单位名称",
            "中标人", "中标单位", "成交供应商", "成交人",
        ]
        price_labels = [
            "中标（成交）金额", "中标(成交)金额", "中标金额", "成交金额",
            "中标价", "中标价格", "成交价", "中标总价",
        ]
        for raw_span in iter_labeled(doc, winner_labels, skip_horizontal_table_headers=True):
            if PENDING.search(raw_span.text):
                fact["result_details_pending"] = True
                warnings.append({"code": "RESULT_DETAILS_PENDING", "message": "中标人仅在附件中，不将附件提示当作组织"})
                mp_span, mp_unit = find_labeled_money(doc, price_labels, allow_next_block=True)
                if mp_span is not None and not is_unit_rate_price(mp_span.text) and "award_amount" not in fact:
                    if (money := self._money(ctx, mp_span, default_unit=mp_unit)) is not None:
                        fact["award_amount"] = money
                return

            org_spans = [
                s
                for s in clean_org_spans_from_cell(raw_span, max_bytes=MAX_ORG_NAME_BYTES)
                if not PENDING.search(s.text)
                and not PLACEHOLDER_ORG.fullmatch(s.text)
                and not _is_header_noise_org(s.text)
            ]
            if len(org_spans) <= 1 and raw_span.block_end is None and any(sep in raw_span.text for sep in (",", "，", "、")):
                split_cands: list[Span] = []
                all_valid = True
                for m in re.finditer(r"[^,，、]+", raw_span.text):
                    s_off, e_off = m.span()
                    while s_off < e_off and raw_span.text[s_off] in " \t\u3000":
                        s_off += 1
                    while e_off > s_off and raw_span.text[e_off - 1] in " \t\u3000。；;":
                        e_off -= 1
                    if e_off <= s_off:
                        continue
                    part_span = Span(
                        text=raw_span.text[s_off:e_off],
                        block=raw_span.block,
                        char_start=raw_span.char_start + s_off,
                        char_end=raw_span.char_start + e_off,
                        row=raw_span.row,
                        col=raw_span.col,
                    )
                    cleaned = clean_org_span(part_span)
                    if (
                        cleaned is None
                        or not _within_org_bytes(cleaned)
                        or _is_header_noise_org(cleaned.text)
                        or not _is_valid_legal_manufacturer(cleaned.text)
                    ):
                        all_valid = False
                        break
                    split_cands.append(cleaned)
                if all_valid and len(split_cands) >= 2:
                    org_spans = split_cands

            if not org_spans:
                continue

            lot = lots.setdefault("1", {"lot_key": "1"})
            results = lot.setdefault("bid_results", [])
            title_str = (fact.get("title") or {}).get("value", "") if isinstance(fact.get("title"), dict) else ""
            is_framework_or_multi = bool(re.search(r"框架|入围|框采|多名|多家|份额", title_str))
            created = self._append_cell_org_results(
                ctx,
                "1",
                "award",
                results,
                org_spans,
                raw_span.text,
                result_kind="contract_award",
                is_winner=True,
                force_consortium=(len(org_spans) > 1 and not is_framework_or_multi and ";" not in raw_span.text and "；" not in raw_span.text),
            )
            first_res = created[0]
            p_span, p_unit = find_labeled_money(doc, price_labels, allow_next_block=True)
            if p_span is not None and not self._PERCENT_OR_RATE_RE.search(p_span.text):
                is_unit = is_unit_rate_price(p_span.text)
                if (money := self._money(ctx, p_span, default_unit=p_unit)) is not None:
                    if len(created) == 1:
                        first_res["price"] = money
                        first_res["price_kind"] = "unit" if is_unit else "total"
                        first_res["price_kind_prov"] = money["prov"]
                    elif not is_unit and "award_amount" not in fact:
                        fact["award_amount"] = money
            if len(org_spans) == 1 and "uscc" not in first_res["bidder"]:
                attached_uscc = False
                for u_span in iter_labeled(
                    doc,
                    ["中标人代码", "中标人统一社会信用代码", "中标供应商统一社会信用代码", "成交供应商统一社会信用代码"],
                ):
                    matches = list(USCC_EXACT.finditer(u_span.text))
                    if len(matches) == 1:
                        um = matches[0]
                        exact_span = Span(
                            text=um.group(0),
                            block=u_span.block,
                            char_start=u_span.char_start + um.start(),
                            char_end=u_span.char_start + um.end(),
                            row=u_span.row,
                            col=u_span.col,
                        )
                        try:
                            if doc.quote(exact_span.locator()) == exact_span.text:
                                first_res["bidder"]["uscc"] = exact_span.text
                                first_res["bidder"]["uscc_prov"] = ctx.prov(exact_span, 0.95)
                                attached_uscc = True
                                break
                        except (IndexError, KeyError, TypeError):
                            pass
                if not attached_uscc:
                    nl_uscc_re = re.compile(
                        r"(?:中标人代码|中标人统一社会信用代码|中标供应商统一社会信用代码|成交供应商统一社会信用代码)\s*[：:]\s*\n\s*([^\n]+)"
                    )
                    for u in doc.units():
                        if (nm := nl_uscc_re.search(u.text)):
                            matches = list(USCC_EXACT.finditer(nm.group(1)))
                            if len(matches) == 1:
                                um = matches[0]
                                exact_span = u.span(nm.start(1) + um.start(), nm.start(1) + um.end())
                                first_res["bidder"]["uscc"] = exact_span.text
                                first_res["bidder"]["uscc_prov"] = ctx.prov(exact_span, 0.95)
                                break
            return

    def _award_kv_tables(self, doc: Document, ctx: ExtractionContext, lots: dict[str, dict],
                         fact: dict, warnings: list[dict]) -> None:
        """键值对表单形态的中标结果表（2 列或 4 列）：如 中标人 | X / 中标价 | Y。"""
        current_lot = "1"
        for b in doc.blocks:
            if b["kind"] != "table":
                if (lh := _match_lot_heading(b.get("text", ""))) is not None:
                    current_lot = lh[0]
                continue
            grid = doc.table_grid(b["index"])
            if _looks_like_horizontal_award_table(grid):
                continue
            pending_result: dict | None = None
            for r, row in enumerate(grid):
                # Vertically-merged rowspan winner group header at col=0 (e.g. 中标单位 rowspan=2 + 名称/联合体成员 sub-labels at col=1).
                if (
                    len(row) >= 3
                    and row[0] is not None
                    and row[0].row < r
                    and row[0].col == 0
                    and KV_AWARD_WINNER.fullmatch(_clean_kv_label(row[0].text))
                ):
                    sub_cell = row[1]
                    if sub_cell is not None and sub_cell.row == r and sub_cell.col == 1:
                        sub_label = _clean_kv_label(sub_cell.text)
                        if sub_label in _CANDIDATE_SUB_LABELS:
                            val = _next_row_value(row, 1, sub_cell)
                            if val is not None and PENDING.search(val.text):
                                fact["result_details_pending"] = True
                                warnings.append({"code": "RESULT_DETAILS_PENDING", "message": "中标人仅在附件中，不将附件提示当作组织"})
                                pending_result = None
                                continue
                            if val is not None:
                                org_spans = [
                                    s
                                    for s in clean_org_spans_from_cell(val, max_bytes=MAX_ORG_NAME_BYTES)
                                    if not PLACEHOLDER_ORG.fullmatch(s.text) and not _is_header_noise_org(s.text)
                                ]
                                if org_spans:
                                    lot = lots.setdefault(current_lot, {"lot_key": current_lot})
                                    results = lot.setdefault("bid_results", [])
                                    if "成员" in sub_label and pending_result is not None:
                                        lead_n = ((pending_result.get("bidder") or {}).get("name_raw") or "").strip()
                                        seen_m = {(clean_org_name(lead_n) or lead_n).lower(), lead_n}
                                        m_list = pending_result.setdefault("consortium_members", [])
                                        for existing_m in m_list:
                                            emn = (existing_m.get("name_raw") or "").strip()
                                            seen_m.update(((clean_org_name(emn) or emn).lower(), emn))
                                        for sp in org_spans:
                                            sp_key = (clean_org_name(sp.text) or sp.text.strip()).lower()
                                            if sp_key not in seen_m and sp.text.strip() not in seen_m:
                                                seen_m.update((sp_key, sp.text.strip()))
                                                m_list.append(ctx.org(sp))
                                    else:
                                        created = self._append_cell_org_results(
                                            ctx, current_lot, "award", results, org_spans, f"{sub_cell.text}：{val.text}",
                                            result_kind="contract_award", is_winner=True,
                                        )
                                        pending_result = created[0] if len(created) == 1 else (None if created else pending_result)
                                continue
                for c, cell in enumerate(row):
                    if cell is None or cell.row != r or cell.col != c:
                        continue
                    label = _clean_kv_label(cell.text)
                    if not label:
                        continue
                    if _KV_LOT_LABEL_RE.fullmatch(label):
                        val = _next_row_value(row, c, cell)
                        if val is not None and val.text.strip():
                            current_lot = _lot_key(val.text)
                            pending_result = None
                        continue
                    if KV_AWARD_WINNER.fullmatch(label):
                        val = _next_row_value(row, c, cell)
                        raw_ctx_text = val.text if val is not None else ""
                        if val is not None and _clean_kv_label(val.text) in _CANDIDATE_SUB_LABELS:
                            sub_lbl_txt = val.text
                            val = _next_row_value(row, val.col, val)
                            raw_ctx_text = f"{sub_lbl_txt}：{val.text}" if val is not None else ""
                        if val is None:
                            continue
                        if PENDING.search(val.text):
                            fact["result_details_pending"] = True
                            warnings.append({"code": "RESULT_DETAILS_PENDING", "message": "中标人仅在附件中，不将附件提示当作组织"})
                            pending_result = None
                            continue
                        org_spans = [
                            s
                            for s in clean_org_spans_from_cell(val, max_bytes=MAX_ORG_NAME_BYTES)
                            if not PLACEHOLDER_ORG.fullmatch(s.text) and not _is_header_noise_org(s.text)
                        ]
                        if not org_spans:
                            pending_result = None
                            continue
                        lot = lots.setdefault(current_lot, {"lot_key": current_lot})
                        results = lot.setdefault("bid_results", [])
                        created = self._append_cell_org_results(
                            ctx, current_lot, "award", results, org_spans, raw_ctx_text,
                            result_kind="contract_award", is_winner=True,
                        )
                        pending_result = created[0] if len(created) == 1 else None
                    elif (pm := KV_AWARD_PRICE.fullmatch(label)):
                        needs_winner_price = pending_result is not None and "price" not in pending_result
                        needs_award_amount = "award_amount" not in fact and (
                            bool(fact.get("result_details_pending"))
                            or len((lots.get(current_lot) or {}).get("bid_results") or []) > 1
                        )
                        if not (needs_winner_price or needs_award_amount):
                            continue
                        val = _next_row_value(row, c, cell)
                        if val is None:
                            continue
                        sub_unit_unit = None
                        val_clean_lbl = _clean_kv_label(val.text)
                        if val_clean_lbl in ("元", "万元", "亿元", "人民币元", "人民币万元", "人民币(万元)", "人民币（万元）", "金额", "报价", "费率"):
                            sub_unit_unit = "万元" if "万元" in val_clean_lbl else ("亿元" if "亿元" in val_clean_lbl else ("元" if "元" in val_clean_lbl else None))
                            val = _next_row_value(row, val.col, val)
                            if val is None:
                                continue
                        val_text = val.text.strip()
                        if any(tok in val_text for tok in ("%", "％", "费率", "折扣", "下浮", "让利")):
                            continue
                        if "/" in label and is_unit_rate_price(val_text):
                            continue
                        unit = sub_unit_unit or pm.group(1) or ("万元" if "万元" in label else ("亿元" if "亿元" in label else ("元" if "元" in label else None)))
                        clean_header = re.sub(r"[/／]\s*[%％]", "", label)
                        is_unit = is_unit_rate_price(val_text, header=clean_header)
                        if (money := self._money(ctx, val, default_unit=unit)) is not None:
                            if needs_winner_price:
                                pending_result["price"] = money
                                pending_result["price_kind"] = "unit" if is_unit else "total"
                                pending_result["price_kind_prov"] = money["prov"]
                            elif needs_award_amount and not is_unit:
                                fact["award_amount"] = money

    def _consortium(self, doc, ctx, lots) -> None:
        for u in doc.units():
            if not (m := CONSORTIUM.search(u.text)):
                continue
            lead = m.group(1).strip()
            for lot in lots.values():
                for result in lot.get("bid_results", []):
                    if result["bidder"]["name_raw"] != lead:
                        continue
                    members, offset = [], m.start(2)
                    for part in re.split(r"[、，,]", m.group(2)):
                        start = u.text.index(part, offset)
                        offset = start + len(part)
                        if part.strip():
                            s = start + len(part) - len(part.lstrip())
                            member_span = u.span(s, s + len(part.strip()))
                            if _within_org_bytes(member_span):
                                members.append(ctx.org(member_span))
                    if members:
                        result["consortium_members"] = members

    def _attach_awarded_item_manufacturers(self, doc: Document, ctx: ExtractionContext, lots: dict[str, dict]) -> None:
        """Attach verbatim legal manufacturer OrgRefs from dedicated awarded-item tables to unambiguous winners."""
        if not lots:
            return
        for b in doc.blocks:
            if b["kind"] != "table":
                continue
            grid = doc.table_grid(b["index"])
            if len(grid) < 2:
                continue
            header = [s.text if s else "" for s in grid[0]]
            if any(_is_winner_name_header(h) or _is_candidate_name_header(h) for h in header):
                continue
            mfr_col = next((i for i, h in enumerate(header) if _is_manufacturer_header(h)), None)
            item_col = next((i for i, h in enumerate(header) if _is_item_name_header(h)), None)
            if mfr_col is None or item_col is None:
                continue
            lot_col = next((i for i, h in enumerate(header) if re.sub(r"\s+", "", h) in ("包号", "包件号", "标包号")), None)
            for r, row in enumerate(grid[1:], start=1):
                mfr_cell = row[mfr_col] if mfr_col < len(row) else None
                item_cell = row[item_col] if item_col < len(row) else None
                if (
                    mfr_cell is None or item_cell is None
                    or mfr_cell.row != r or mfr_cell.col != mfr_col
                    or _is_header_noise_org(item_cell.text)
                    or PLACEHOLDER_ORG.fullmatch(item_cell.text.strip())
                    or PENDING.search(mfr_cell.text)
                ):
                    continue
                mfr_span = clean_org_span(mfr_cell)
                if (
                    mfr_span is None
                    or not _within_org_bytes(mfr_span)
                    or _is_header_noise_org(mfr_span.text)
                    or not _is_valid_legal_manufacturer(mfr_span.text)
                ):
                    continue
                target_br: dict | None = None
                if lot_col is not None and lot_col < len(row) and row[lot_col] is not None:
                    lk = _lot_key(row[lot_col].text)
                    l_brs = (lots.get(lk) or {}).get("bid_results") or []
                    winners = [x for x in l_brs if x.get("is_winner") is True]
                    if len(winners) == 1:
                        target_br = winners[0]
                elif len(lots) == 1:
                    only_lot = next(iter(lots.values()))
                    winners = [x for x in (only_lot.get("bid_results") or []) if x.get("is_winner") is True]
                    if len(winners) == 1:
                        target_br = winners[0]
                if target_br is None:
                    continue
                aitems = target_br.setdefault("awarded_items", [])
                aitems.append({"name": ctx.text(item_cell), "manufacturer": ctx.org(mfr_span)})

    def _extract_table_awarded_item(
        self,
        ctx: ExtractionContext,
        row: list[Span | None],
        header: list[str] | tuple[str, ...],
        item_col: int | None,
        brand_col: int | None,
        model_col: int | None,
        mfr_col: int | None,
        qty_col: int | None,
        unit_price_col: int | None,
        item_unit_col: int | None,
    ) -> dict | None:
        if item_col is None or item_col >= len(row):
            return None
        item_cell = row[item_col]
        if (
            item_cell is None
            or _is_header_noise_org(item_cell.text)
            or PLACEHOLDER_ORG.fullmatch(item_cell.text.strip())
            or PENDING.search(item_cell.text)
        ):
            return None
        entry: dict = {"name": ctx.text(item_cell)}
        if brand_col is not None and brand_col < len(row) and (bcell := row[brand_col]) is not None:
            bt = bcell.text.strip()
            if (
                bt
                and not PLACEHOLDER_ORG.fullmatch(bt)
                and not re.fullmatch(r"(?:无|/|暂无|-+|不涉及)", bt)
                and not is_junk_brand(bt)
            ):
                entry["brand"] = ctx.text(bcell)
        if model_col is not None and model_col < len(row) and (mcell := row[model_col]) is not None:
            mt = mcell.text.strip()
            if (
                mt
                and not PLACEHOLDER_ORG.fullmatch(mt)
                and not re.fullmatch(r"(?:无|/|暂无|-+|不涉及)", mt)
                and not re.search(r"^(?:详见|见附件|报价明细|见报价)", mt)
            ):
                entry["model"] = ctx.text(mcell)
        if mfr_col is not None and mfr_col < len(row) and (mfr_cell := row[mfr_col]) is not None:
            if (
                not PENDING.search(mfr_cell.text)
                and (mfr_span := clean_org_span(mfr_cell)) is not None
                and _within_org_bytes(mfr_span)
                and not _is_header_noise_org(mfr_span.text)
                and _is_valid_legal_manufacturer(mfr_span.text)
            ):
                entry["manufacturer"] = ctx.org(mfr_span)
        qty_cell = row[qty_col] if (qty_col is not None and qty_col < len(row)) else None
        item_unit_cell = row[item_unit_col] if (item_unit_col is not None and item_unit_col < len(row)) else None
        if qty_cell is not None and qty_cell.text.strip():
            if (qty_obj := _build_item_quantity(ctx, qty_cell, item_unit_cell)) is not None:
                entry["quantity"] = qty_obj
        if unit_price_col is not None and unit_price_col < len(row) and (up_cell := row[unit_price_col]) is not None and up_cell.text.strip():
            up_hdr = header[unit_price_col] if unit_price_col < len(header) else ""
            up_unit_span = _resolve_unit_price_unit_span(up_cell, qty_cell, item_unit_cell, up_hdr)
            if up_unit_span is not None:
                up_money_span = up_cell
                if (slash_m := re.search(r"[/／]\s*[A-Za-z\u4e00-\u9fa5²³]{1,10}\s*$", up_cell.text)) is not None:
                    prefix = up_cell.text[:slash_m.start()].strip()
                    if prefix:
                        p_off = up_cell.text.find(prefix)
                        up_money_span = Span(
                            text=prefix,
                            block=up_cell.block,
                            char_start=up_cell.char_start + p_off,
                            char_end=up_cell.char_start + p_off + len(prefix),
                            row=up_cell.row,
                            col=up_cell.col,
                        )
                default_unit = "亿元" if "亿元" in up_hdr else ("万元" if "万元" in up_hdr else ("元" if "元" in up_hdr else None))
                if (up_money := self._money(ctx, up_money_span, default_unit=default_unit)) is not None:
                    entry["unit_price"] = up_money
                    entry["unit_price_unit"] = ctx.text(up_unit_span)
        return entry

    def _attach_awarded_items_by_lot(self, doc: Document, ctx: ExtractionContext, lots: dict[str, dict]) -> None:
        """Attach item name/brand/model from non-winner item breakdown tables keyed by lot or winner match."""
        if not lots:
            return

        def _row_decimal(raw_s: str, default_scale: Decimal) -> Decimal | None:
            cleaned = re.sub(r"[\s,，]", "", raw_s or "")
            if not cleaned:
                return None
            scale = Decimal("10000") if "万元" in cleaned else default_scale
            m_num = re.search(r"([0-9]+(?:\.[0-9]+)?)", cleaned)
            if not m_num:
                return None
            try:
                return Decimal(m_num.group(1)) * scale
            except InvalidOperation:
                return None

        def _winner_price_dec(winner: dict) -> Decimal | None:
            pval = (winner.get("price") or {}).get("value")
            if pval is None:
                return None
            try:
                return Decimal(str(pval))
            except InvalidOperation:
                return None

        only_winners: list[dict] = []
        if len(lots) == 1:
            only_lot = next(iter(lots.values()))
            only_winners = [x for x in (only_lot.get("bid_results") or []) if x.get("is_winner") is True]

        for b in doc.blocks:
            if b["kind"] != "table":
                continue
            grid = doc.table_grid(b["index"])
            if len(grid) < 2:
                continue
            header = [s.text if s else "" for s in grid[0]]
            if any(_is_winner_name_header(h) or _is_candidate_name_header(h) for h in header):
                continue
            norm_headers = [re.sub(r"\s+", "", h) for h in header]
            mfr_col, item_col, brand_col, model_col, qty_col, unit_price_col, item_unit_col = _detect_item_cols(header)
            if item_col is None or (brand_col is None and model_col is None and qty_col is None and unit_price_col is None):
                continue
            lot_col, _ = _detect_lot_cols(header)
            if lot_col is None and len(lots) > 1:
                continue
            seq_col = next((i for i, h in enumerate(norm_headers) if h == "序号"), None)
            price_col = next(
                (i for i, h in enumerate(norm_headers) if "数量" not in h and any(k in h for k in ("单价", "中标金额", "成交金额", "总价", "投标报价", "报价"))),
                None,
            )
            price_scale = Decimal("10000") if (price_col is not None and "万元" in norm_headers[price_col]) else Decimal("1")

            valid_rows: list[tuple[int, list, Span]] = []
            for r, row in enumerate(grid[1:], start=1):
                item_cell = row[item_col] if item_col < len(row) else None
                if (
                    item_cell is None
                    or item_cell.row != r
                    or item_cell.col != item_col
                    or _is_header_noise_org(item_cell.text)
                    or PLACEHOLDER_ORG.fullmatch(item_cell.text.strip())
                    or PENDING.search(item_cell.text)
                ):
                    continue
                valid_rows.append((r, row, item_cell))
            if not valid_rows:
                continue

            seq_is_1_to_n = False
            lot_is_1_to_n = False
            if len(lots) == 1 and len(only_winners) > 1 and len(valid_rows) == len(only_winners):
                expected_seq = [str(i) for i in range(1, len(only_winners) + 1)]
                if seq_col is not None:
                    seq_vals = [
                        re.sub(r"\s+", "", row[seq_col].text)
                        if seq_col < len(row) and row[seq_col] is not None else ""
                        for _, row, _ in valid_rows
                    ]
                    seq_is_1_to_n = seq_vals == expected_seq
                if lot_col is not None:
                    lot_vals = [
                        _lot_key(row[lot_col].text)
                        if lot_col < len(row) and row[lot_col] is not None else ""
                        for _, row, _ in valid_rows
                    ]
                    lot_is_1_to_n = lot_vals == expected_seq

            for idx, (r, row, item_cell) in enumerate(valid_rows):
                target_br: dict | None = None
                if lot_col is not None and lot_col < len(row) and row[lot_col] is not None:
                    lk = _lot_key(row[lot_col].text)
                    l_brs = (lots.get(lk) or {}).get("bid_results") or []
                    winners = [x for x in l_brs if x.get("is_winner") is True]
                    if len(winners) == 1:
                        target_br = winners[0]
                elif len(lots) == 1 and len(only_winners) == 1:
                    target_br = only_winners[0]

                if target_br is None and len(lots) == 1 and len(only_winners) > 1:
                    if price_col is not None and price_col < len(row) and row[price_col] is not None:
                        row_price = _row_decimal(row[price_col].text, price_scale)
                        if row_price is not None:
                            matched = [
                                w for w in only_winners
                                if (wp := _winner_price_dec(w)) is not None and abs(wp - row_price) <= Decimal("0.01")
                            ]
                            if len(matched) == 1:
                                target_br = matched[0]
                    if target_br is None and (seq_is_1_to_n or lot_is_1_to_n):
                        target_br = only_winners[idx]

                if target_br is None:
                    continue
                existing_items = target_br.get("awarded_items") or []
                if any((ai.get("name") or {}).get("value") == item_cell.text.strip() for ai in existing_items):
                    continue
                entry = self._extract_table_awarded_item(
                    ctx, row, header, item_col, brand_col, model_col, mfr_col, qty_col, unit_price_col, item_unit_col,
                )
                if entry is not None and any(k in entry for k in ("brand", "model", "manufacturer", "quantity", "unit_price")):
                    target_br.setdefault("awarded_items", []).append(entry)

    def _voided(self, doc, ctx, lots) -> None:
        """“第N包……废标”：仅该标包废标，不传播到其他标包。"""
        for u in doc.units():
            for m in VOIDED.finditer(u.text):
                key = _lot_key(m.group(1))
                lot = lots.get(key)
                if lot is None:
                    lot = lots.setdefault(key, {"lot_key": key})
                if lot.get("bid_results"):
                    continue
                sentence = re.search(r"[^：:。]*" + re.escape(m.group(0)) + r"[^。]*。?", u.text)
                s, e = (sentence.start(), sentence.end()) if sentence else (m.start(), m.end())
                lot["ending"] = {"ending_type": "voided", "lot_keys": [key], "reason": ctx.text(u.span(s, e), 0.9)}

    # ---------- 框架协议入围 ----------
    def _framework(self, doc: Document, ctx: ExtractionContext) -> list[dict]:
        lots: dict[str, dict] = {}
        current = None
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            unit = TextUnit(text, b["index"])
            if (m := FRAMEWORK_LOT.match(text.strip())):
                current = m.group(1)
                lots.setdefault(current, {"lot_key": current, "bid_results": []})
                continue
            if current is None:
                continue
            if (m := re.match(rf"^包{current}最高入围价格[：:].+$", text.strip())):
                lots[current].setdefault("conditions", {})["contract_pricing"] = ctx.text(unit.span(m.start(), m.end()), 0.9)
                current = None
                continue
            if (m := RANKED_LINE.match(text)):
                results = lots[current]["bid_results"]
                name = clean_org_span(unit.span(m.start(2), m.end(2)))
                if name is None or not _within_org_bytes(name):
                    continue
                result = self._result(ctx, current, "award", name, len(results))
                result.update(result_kind="framework_shortlist", is_winner=False, rank=int(m.group(1)))
                results.append(result)
            elif text.strip():
                current = None
        return [lot for lot in lots.values() if lot["bid_results"]]

    # ---------- 中标候选人 ----------
    @staticmethod
    def _scan_block_lot_heading(block: dict, current_lot: str) -> str:
        for _, line in _iter_lines_with_offsets(block.get("text", "")):
            if (lh := _match_lot_heading(line)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                current_lot = lh[0]
        return current_lot

    def _candidates(self, doc: Document, ctx: ExtractionContext) -> list[dict]:
        """候选人表：首列为“名次/中标候选人名称/投标报价”等行标签，其后各列为第一名、第二名……"""
        lots_map: dict[str, dict] = {}
        current_lot = "1"
        for b in doc.blocks:
            if b["kind"] != "table":
                current_lot = self._scan_block_lot_heading(b, current_lot)
                continue
            if _preceding_block_matches_skip_banner(doc, b["index"]):
                continue
            grid = doc.table_grid(b["index"])
            if not grid:
                continue
            unique_row0 = {s.text.strip() for s in grid[0] if s is not None and s.text.strip()}
            table_lot = current_lot
            if len(unique_row0) == 1:
                row0_txt = next(iter(unique_row0))
                if _CANDIDATE_SKIP_BANNER_RE.search(row0_txt):
                    continue
                if (lh := _match_lot_heading(row0_txt)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                    table_lot = lh[0]
            if is_footnote_or_junk_lot_key(table_lot):
                continue
            compact_row0 = [re.sub(r"\s+", "", s.text) if s else "" for s in grid[0]]
            if _is_non_candidate_table_header(compact_row0):
                continue
            col0_counts: dict[str, int] = {}
            for row in grid:
                k0 = re.sub(r"\s+", "", row[0].text) if row[0] else ""
                if k0:
                    col0_counts[k0] = col0_counts.get(k0, 0) + 1
            has_col1_sublabels = any(
                len(row) >= 3
                and row[0] is not None
                and col0_counts.get(re.sub(r"\s+", "", row[0].text), 0) >= 2
                and row[1] is not None
                and _clean_kv_label(row[1].text) in _CANDIDATE_SUB_LABELS
                for row in grid
            )
            start_col = 2 if has_col1_sublabels else 1
            if has_col1_sublabels:
                name_row = next(
                    (
                        r for r, row in enumerate(grid)
                        if len(row) >= 3
                        and row[0] is not None
                        and row[1] is not None
                        and "评分项" not in re.sub(r"\s+", "", row[0].text)
                        and "评审情况" not in re.sub(r"\s+", "", row[0].text)
                        and ("候选人" in re.sub(r"\s+", "", row[0].text) or "投标人" in re.sub(r"\s+", "", row[0].text))
                        and _clean_kv_label(row[1].text) in _CANDIDATE_SUB_LABELS
                    ),
                    None,
                )
                if name_row is not None and grid[name_row][0] is not None and KV_CANDIDATE_LABEL.fullmatch(_clean_kv_label(grid[name_row][0].text)):
                    continue
                if name_row is not None and any(
                    c is not None and KV_CANDIDATE_PRICE.fullmatch(_clean_kv_label(c.text))
                    for c in grid[name_row][start_col:]
                ):
                    continue
                rank_row = next(
                    (
                        r for r, row in enumerate(grid)
                        if (row[0] is not None and re.sub(r"\s+", "", row[0].text) in ("名次", "排名", "排序"))
                        or (len(row) >= 2 and row[1] is not None and _clean_kv_label(row[1].text) in ("名次", "排名", "排序"))
                    ),
                    None,
                )
                price_row = next(
                    (
                        r for r, row in enumerate(grid)
                        if (row[0] is not None and any(t in re.sub(r"\s+", "", row[0].text) for t in ("报价", "投标价", "响应价", "评标总价", "中标价")))
                        or (len(row) >= 2 and row[1] is not None and any(t in _clean_kv_label(row[1].text) for t in ("报价", "投标价", "响应价", "评标总价", "中标价")))
                    ),
                    None,
                )
            else:
                label = {(re.sub(r"\s+", "", row[0].text) if row[0] else ""): r for r, row in enumerate(grid)}
                name_row = next(
                    (
                        r for k, r in label.items()
                        if "评分项" not in k
                        and "评审情况" not in k
                        and ("候选人名称" in k or k in ("中标候选人", "成交候选人", "候选人", "投标人名称"))
                    ),
                    None,
                )
                rank_row = next((r for k, r in label.items() if k in ("名次", "排名", "排序")), None)
                price_row = next((r for k, r in label.items() if any(t in k for t in ("报价", "投标价", "响应价", "评标总价", "中标价"))), None)
                # Transposed candidate matrix: row 0 = ["中标候选人", "第一候选人", ...], row r = ["单位名称", org1, org2, ...]
                if name_row == 0 and len(grid) >= 2:
                    sub_name_row = next(
                        (
                            r for r, row in enumerate(grid[1:], start=1)
                            if row[0] is not None and _clean_kv_label(row[0].text) in _CANDIDATE_SUB_LABELS
                        ),
                        None,
                    )
                    hdr_cells = [c.text.strip() for c in grid[0][start_col:] if c is not None and c.text.strip()]
                    if sub_name_row is not None and hdr_cells and all(
                        KV_CANDIDATE_LABEL.fullmatch(_clean_kv_label(t)) or "候选人" in t or t.startswith("第")
                        for t in hdr_cells
                    ):
                        name_row = sub_name_row
                        if rank_row is None:
                            rank_row = 0
            if name_row is None:
                continue
            row_next_label = label_text(grid[name_row + 1][0]) if name_row + 1 < len(grid) and grid[name_row + 1] else ""
            if not _TRANSPOSED_CANDIDATE_ROW_RE.search(row_next_label) and any(
                c is not None and (
                    any(kw in re.sub(r"\s+", "", c.text) for kw in (
                        "代码", "报价", "名次", "排名", "工期", "质量", "项目负责人",
                        "得分", "评审", "标段", "信用", "备注", "否决", "理由", "条款", "专家", "评分",
                        "人员类别", "姓名", "职务", "职称", "专业", "资格", "证书", "注册", "业绩", "合同", "签订时间", "主要人员",
                        "资质", "技术标", "商务标", "综合标", "经济标", "资信标",
                    ))
                    or _is_rank_header(c.text)
                    or _is_candidate_price_header(c.text)
                )
                for c in grid[name_row][start_col:]
            ):
                continue
            price_hdr = ""
            if price_row is not None:
                if has_col1_sublabels and len(grid[price_row]) >= 2 and grid[price_row][1] is not None:
                    price_hdr = label_text(grid[price_row][1]) or label_text(grid[price_row][0])
                else:
                    price_hdr = label_text(grid[price_row][0])
            unit = "亿元" if "亿元" in price_hdr else ("万元" if "万元" in price_hdr else ("元" if "元" in price_hdr else None))
            results = []
            slot_rank = 0
            for c in range(start_col, len(grid[name_row])):
                raw_cell = grid[name_row][c]
                if raw_cell is None or raw_cell.col != c:
                    continue
                org_spans = [s for s in clean_org_spans_from_cell(raw_cell, max_bytes=MAX_ORG_NAME_BYTES) if not _is_header_noise_org(s.text)]
                if not org_spans:
                    continue
                slot_rank += 1
                rank = slot_rank
                if rank_row is not None and grid[rank_row][c] is not None:
                    raw = grid[rank_row][c].text.replace("第", "").replace("名", "").replace("中标", "").replace("成交", "").replace("候选人", "").strip()
                    rank = _parse_rank(raw, rank)
                created = self._append_cell_org_results(
                    ctx, table_lot, "candidate", results, org_spans, raw_cell.text,
                    rank=rank, force_consortium=True,
                )
                if price_row is not None and (p := grid[price_row][c]) is not None:
                    self._attach_candidate_price(ctx, created[0], p, default_unit=unit, header=price_hdr)
            if results:
                lot_obj = lots_map.setdefault(table_lot, {"lot_key": table_lot, "bid_results": []})
                lot_obj["bid_results"].extend(results)
        if lots_map:
            return [
                {**lot_obj, "bid_results": self._fold_same_rank_candidate_consortiums(lot_obj["bid_results"])}
                for lot_obj in lots_map.values()
                if lot_obj["bid_results"]
            ]
        if (row_lots := self._candidate_row_tables(doc, ctx)):
            return row_lots
        if (kv_lots := self._candidate_kv_tables(doc, ctx)):
            return kv_lots
        return self._candidate_paragraphs(doc, ctx)

    def _candidate_row_tables(self, doc: Document, ctx: ExtractionContext) -> list[dict]:
        """标准行表头候选人表：首行含“候选人名称/中标候选人/投标人名称”列，其后各行为候选人。"""
        lots_map: dict[str, dict] = {}
        rank_by_lot: dict[str, int] = {}
        current_lot = "1"
        for b in doc.blocks:
            if b["kind"] != "table":
                current_lot = self._scan_block_lot_heading(b, current_lot)
                continue
            if _preceding_block_matches_skip_banner(doc, b["index"]):
                continue
            grid = doc.table_grid(b["index"])
            if len(grid) < 2:
                continue
            unique_row0 = {s.text.strip() for s in grid[0] if s is not None and s.text.strip()}
            table_lot = current_lot
            header_idx = 0
            if len(unique_row0) == 1:
                row0_txt = next(iter(unique_row0))
                if _CANDIDATE_SKIP_BANNER_RE.search(row0_txt):
                    continue
                if (lh := _match_lot_heading(row0_txt)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                    table_lot = lh[0]
                if len(grid) >= 3:
                    row1_hdr = [s.text if s else "" for s in grid[1]]
                    if any(_is_candidate_name_header(h) for h in row1_hdr):
                        header_idx = 1
            header = [s.text if s else "" for s in grid[header_idx]]
            compact_header = [re.sub(r"\s+", "", h) for h in header]
            if _is_non_candidate_table_header(compact_header):
                continue
            name_col = next((i for i, h in enumerate(header) if _is_candidate_name_header(h)), None)
            if name_col is None:
                continue
            if name_col == 1 and header[0] and KV_CANDIDATE_LABEL.fullmatch(_clean_kv_label(header[0])):
                continue
            if name_col == 0 and len(grid) > header_idx + 1 and grid[header_idx + 1] and grid[header_idx + 1][0] is not None:
                lbl_r1 = _clean_kv_label(grid[header_idx + 1][0].text)
                if lbl_r1 in _CANDIDATE_SUB_LABELS:
                    continue
            if name_col == 0 and any(
                len(r_cells) > 0 and r_cells[0] is not None and _TRANSPOSED_CANDIDATE_ROW_RE.search(re.sub(r"\s+", "", r_cells[0].text))
                for r_cells in grid[header_idx + 1 : min(header_idx + 6, len(grid))]
            ):
                continue
            lot_col, lot_name_col = _detect_lot_cols(header)
            rank_col = next((i for i, h in enumerate(header) if _is_rank_header(h)), None)
            price_col = next((i for i, h in enumerate(header) if _is_candidate_price_header(h)), None)
            uscc_col = next(
                (
                    i
                    for i, h in enumerate(compact_header)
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
            row_current_lot = table_lot
            table_has_results = False
            for r, row in enumerate(grid[header_idx + 1 :], start=header_idx + 1):
                if len(row) >= 3 and _row_is_single_merged_banner(row):
                    banner_txt = next((s.text.strip() for s in row if s is not None and s.text.strip()), "")
                    if (lh := _match_lot_heading(banner_txt)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                        row_current_lot = lh[0]
                        continue
                    if table_has_results:
                        break
                    continue
                compact_row = [re.sub(r"\s+", "", c.text) if c else "" for c in row]
                if _is_non_candidate_table_header(compact_row):
                    if table_has_results:
                        break
                    continue
                if _is_candidate_stop_row(row, name_col) and (table_has_results or _row_is_single_merged_banner(row)):
                    break
                if rank_col is not None and rank_col < len(row) and (rcell := row[rank_col]) is not None and rcell.row == r:
                    raw_r_orig = re.sub(r"\s+", "", rcell.text)
                    raw_r_clean = rcell.text.replace("第", "").replace("名", "").strip()
                    if raw_r_orig and _parse_rank(raw_r_clean, -1) == -1:
                        if _CANDIDATE_TABLE_STOP_RE.match(raw_r_orig) and table_has_results:
                            break
                        if _CANDIDATE_TABLE_STOP_RE.match(raw_r_orig) or re.fullmatch(r"[\u4e00-\u9fa5]{2,12}", raw_r_orig):
                            continue
                raw_cell = row[name_col] if name_col < len(row) else None
                if raw_cell is None or raw_cell.row != r or raw_cell.col != name_col:
                    continue
                # Full-row or merged status text spanning name column and price column (e.g. failed lot notice inside table).
                if (
                    price_col is not None
                    and price_col != name_col
                    and price_col < len(row)
                    and row[price_col] is not None
                    and (row[price_col].row, row[price_col].col) == (raw_cell.row, raw_cell.col)
                ):
                    continue
                row_lkey = row_current_lot
                if lot_col is not None and lot_col < len(row) and (lcell := row[lot_col]) is not None and lcell.text.strip():
                    if is_footnote_or_junk_lot_key(lcell.text):
                        continue
                    row_lkey = _lot_key(lcell.text)
                if is_footnote_or_junk_lot_key(row_lkey):
                    continue
                org_spans = [
                    s
                    for s in clean_org_spans_from_cell(raw_cell, max_bytes=MAX_ORG_NAME_BYTES)
                    if not PENDING.search(s.text)
                    and not PLACEHOLDER_ORG.fullmatch(s.text)
                    and not _is_candidate_name_header(s.text)
                    and not _is_header_noise_org(s.text)
                ]
                if not org_spans:
                    continue
                lot_obj = lots_map.setdefault(row_lkey, {"lot_key": row_lkey, "bid_results": []})
                if (
                    "name" not in lot_obj
                    and lot_name_col is not None
                    and lot_name_col < len(row)
                    and (lncell := row[lot_name_col]) is not None
                ):
                    lt = sanitize_lot_name(lncell.text)
                    if lt and len(lt) >= 2 and not lt.isdigit() and not is_footnote_or_junk_lot_key(lt):
                        lot_obj["name"] = ctx.text(lncell)
                row_rank = rank_by_lot.get(row_lkey, 0) + 1
                rank_by_lot[row_lkey] = row_rank
                rank = row_rank
                if rank_col is not None and row[rank_col] is not None:
                    raw_r = row[rank_col].text.replace("第", "").replace("名", "").strip()
                    rank = _parse_rank(raw_r, rank)
                lot_results = lot_obj["bid_results"]
                created = self._append_cell_org_results(
                    ctx, row_lkey, "candidate", lot_results, org_spans, raw_cell.text,
                    rank=rank, force_consortium=True,
                )
                first_res = created[0]
                if (
                    len(org_spans) == 1
                    and "uscc" not in first_res["bidder"]
                    and uscc_col is not None
                    and (u := row[uscc_col])
                    and USCC_EXACT.fullmatch(u.text.strip())
                    and is_plausible_uscc(u.text.strip(), require_checksum=("信用代码" not in compact_header[uscc_col]))
                ):
                    u_clean = u.text.strip()
                    u_off = u.text.find(u_clean)
                    u_sp = Span(u_clean, u.block, u.char_start + u_off, u.char_start + u_off + len(u_clean), row=u.row, col=u.col)
                    first_res["bidder"]["uscc"] = u_clean
                    first_res["bidder"]["uscc_prov"] = ctx.prov(u_sp, 0.95)
                if price_col is not None and (p := row[price_col]) is not None:
                    self._attach_candidate_price(ctx, first_res, p, default_unit=unit, header=header[price_col])
                table_has_results = True
        return [
            {**lot_obj, "bid_results": self._fold_same_rank_candidate_consortiums(lot_obj["bid_results"])}
            for lot_obj in lots_map.values()
            if lot_obj["bid_results"]
        ]

    def _candidate_kv_tables(self, doc: Document, ctx: ExtractionContext) -> list[dict]:
        """键值对表单形态的候选人表：如 第一中标候选人 | X / 投标报价 | Y。"""
        lots_map: dict[str, dict] = {}
        current_lot = "1"
        for b in doc.blocks:
            if b["kind"] != "table":
                current_lot = self._scan_block_lot_heading(b, current_lot)
                continue
            if _preceding_block_matches_skip_banner(doc, b["index"]):
                continue
            grid = doc.table_grid(b["index"])
            if not grid:
                continue
            if _is_non_candidate_table_header([re.sub(r"\s+", "", c.text) if c else "" for c in grid[0]]):
                continue
            table_lot = current_lot
            unique_row0 = {s.text.strip() for s in grid[0] if s is not None and s.text.strip()}
            if len(unique_row0) == 1:
                if (lh := _match_lot_heading(next(iter(unique_row0)))) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                    table_lot = lh[0]
            pending_result: dict | None = None
            for r, row in enumerate(grid):
                for c, cell in enumerate(row):
                    if cell is None or cell.row != r or cell.col != c:
                        continue
                    label = _clean_kv_label(cell.text)
                    if not label:
                        continue
                    if _KV_LOT_LABEL_RE.fullmatch(label):
                        val = _next_row_value(row, c, cell)
                        if val is not None and val.text.strip() and not is_footnote_or_junk_lot_key(val.text):
                            table_lot = _lot_key(val.text)
                            pending_result = None
                        continue
                    if _CANDIDATE_TABLE_STOP_RE.match(label):
                        pending_result = None
                        continue
                    if (cm := KV_CANDIDATE_LABEL.fullmatch(label)):
                        if is_footnote_or_junk_lot_key(table_lot):
                            pending_result = None
                            continue
                        val = _next_row_value(row, c, cell)
                        if val is not None and _clean_kv_label(val.text) in _CANDIDATE_SUB_LABELS:
                            val = _next_row_value(row, val.col, val)
                        org_spans = [
                            s
                            for s in clean_org_spans_from_cell(val, max_bytes=MAX_ORG_NAME_BYTES)
                            if not PENDING.search(s.text)
                            and not PLACEHOLDER_ORG.fullmatch(s.text)
                            and not _is_header_noise_org(s.text)
                        ]
                        if not org_spans:
                            pending_result = None
                            continue
                        lot_results = lots_map.setdefault(table_lot, {"lot_key": table_lot, "bid_results": []})["bid_results"]
                        raw_r = cm.group(1) or cm.group(2) or ""
                        slot_rank = len({res_item["rank"] for res_item in lot_results}) + 1
                        rank = _parse_rank(raw_r, slot_rank)
                        created = self._append_cell_org_results(
                            ctx, table_lot, "candidate", lot_results, org_spans, val.text,
                            rank=rank, force_consortium=True,
                        )
                        pending_result = created[0] if created else None
                    elif pending_result is not None and "price" not in pending_result and (pm := KV_CANDIDATE_PRICE.fullmatch(label)):
                        val = _next_row_value(row, c, cell)
                        if val is None:
                            continue
                        unit = pm.group(1) or ("万元" if "万元" in label else ("亿元" if "亿元" in label else ("元" if "元" in label else None)))
                        self._attach_candidate_price(ctx, pending_result, val, default_unit=unit, header=label)
                    elif (
                        pending_result is not None
                        and "uscc" not in pending_result["bidder"]
                        and label in ("统一社会信用代码", "社会信用代码", "信用代码", "候选人代码", "中标候选人代码", "投标人代码", "供应商代码", "组织机构代码")
                    ):
                        val = _next_row_value(row, c, cell)
                        if val is not None and (um := USCC_EXACT.search(val.text)):
                            code = um.group(0)
                            if is_plausible_uscc(code, require_checksum=("信用代码" not in label)):
                                u_sp = Span(code, val.block, val.char_start + um.start(), val.char_start + um.end(), row=val.row, col=val.col)
                                pending_result["bidder"]["uscc"] = code
                                pending_result["bidder"]["uscc_prov"] = ctx.prov(u_sp, 0.95)
        return [
            {**lot_obj, "bid_results": self._fold_same_rank_candidate_consortiums(lot_obj["bid_results"])}
            for lot_obj in lots_map.values()
            if lot_obj["bid_results"]
        ]

    def _candidate_paragraphs(self, doc: Document, ctx: ExtractionContext) -> list[dict]:
        """段落形态的候选人公示：第一成交候选供应商：X / 分行编号块 / 内联候选人句子。"""
        lots_map: dict[str, dict] = {}
        current_lot = "1"
        pending_result: dict | None = None
        pending_rank: int | None = None

        def _add_candidate(
            lot_key: str,
            unit: TextUnit,
            rank: int,
            val_start: int,
            val_end: int,
            *,
            require_org_or_uscc: bool = False,
        ) -> dict | None:
            if is_footnote_or_junk_lot_key(lot_key):
                return None
            uscc_span: Span | None = None
            if (uscc_m := CANDIDATE_USCC.search(unit.text, val_start, val_end)):
                uscc_span = unit.span(uscc_m.start(1), uscc_m.end(1))
                name_end = uscc_m.start()
            else:
                name_end = val_end
            name_start = val_start
            while name_start < name_end and unit.text[name_start].isspace():
                name_start += 1
            while name_end > name_start and unit.text[name_end - 1] in " \t\u3000。；;，,.":
                name_end -= 1
            if name_end <= name_start:
                return None
            name_span = clean_org_span(unit.span(name_start, name_end))
            if (
                name_span is None
                or PENDING.search(name_span.text)
                or _is_header_noise_org(name_span.text)
                or not _within_org_bytes(name_span)
            ):
                return None
            valid_inline_uscc = uscc_span is not None and is_plausible_uscc(uscc_span.text)
            if require_org_or_uscc and not (has_real_org_suffix(name_span.text) or valid_inline_uscc):
                return None
            lot_results = lots_map.setdefault(lot_key, {"lot_key": lot_key, "bid_results": []})["bid_results"]
            result = self._result(ctx, lot_key, "candidate", name_span, len(lot_results), attach_uscc=(uscc_span is None))
            result["rank"] = rank
            if "uscc" not in result["bidder"] and valid_inline_uscc and uscc_span is not None:
                result["bidder"]["uscc"] = uscc_span.text
                result["bidder"]["uscc_prov"] = ctx.prov(uscc_span, 0.95)
            lot_results.append(result)
            return result

        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            unit = TextUnit(text, b["index"])
            offset = 0
            for raw_line in text.splitlines(keepends=True):
                line = raw_line.rstrip("\r\n")
                if (lh := _match_lot_heading(line)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                    if lh[0] != current_lot:
                        current_lot = lh[0]
                        pending_result = None
                        pending_rank = None
                    offset += len(raw_line)
                    continue
                lot_results = lots_map.get(current_lot, {}).get("bid_results", [])
                if (m := CANDIDATE_LINE.match(line)) and not re.search(
                    r"[，,；;]\s*(?:投标报价|响应报价|投标价格|报价|得分|评分|工期|质量|第\s*[一二三四五六七八九十\d]+\s*(?:名)?\s*(?:中标|成交)?(?:候选人|候选供应商))",
                    m.group(2),
                ):
                    rank = _parse_rank(m.group(1), len(lot_results) + 1)
                    pending_result = _add_candidate(current_lot, unit, rank, offset + m.start(2), offset + m.end(2))
                    pending_rank = None
                elif (hm := _CANDIDATE_BLOCK_HEAD_RE.match(line)):
                    pending_rank = _parse_rank(hm.group(1), len(lot_results) + 1)
                    pending_result = None
                elif pending_rank is not None and (om := _CANDIDATE_BLOCK_ORG_RE.match(line)):
                    pending_result = _add_candidate(current_lot, unit, pending_rank, offset + om.start(1), offset + om.end(1))
                    pending_rank = None
                elif pending_rank is not None and (nm := _CANDIDATE_BLOCK_NUMBERED_ORG_RE.match(line)):
                    # e.g. "（1）南京模幻天空航空科技有限公司（信用代码：91320192558870822J）"
                    built = _add_candidate(
                        current_lot,
                        unit,
                        pending_rank,
                        offset + nm.start(1),
                        offset + nm.end(1),
                        require_org_or_uscc=True,
                    )
                    if built is not None:
                        pending_result = built
                        pending_rank = None
                elif pending_result is not None and "price" not in pending_result and (pm := CANDIDATE_PRICE.match(line)):
                    p_start, p_end = offset + pm.start(1), offset + pm.end(1)
                    while p_end > p_start and text[p_end - 1] in " \t\u3000。；;，,":
                        p_end -= 1
                    if p_end > p_start:
                        price_span = unit.span(p_start, p_end)
                        raw_val = price_span.text
                        if (tm := _EXPLICIT_CNY_TAX_TAIL_RE.search(raw_val)) and not is_unit_rate_price(raw_val, end_pos=tm.end(1), header=line):
                            price_span = unit.span(p_start + tm.start(1), p_start + tm.end(1))
                        self._attach_candidate_price(ctx, pending_result, price_span, header=line)
                offset += len(raw_line)

        if not lots_map:
            current_lot = "1"
            for b in doc.blocks:
                if b["kind"] == "table":
                    continue
                text = b.get("text", "")
                unit = TextUnit(text, b["index"])
                last_pos = 0
                for offset_base, line in _iter_lines_with_offsets(text):
                    if (lh := _match_lot_heading(line)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                        for im in _CANDIDATE_INLINE_RE.finditer(text, last_pos, offset_base):
                            rank = _parse_rank(im.group(1), len(lots_map.get(current_lot, {}).get("bid_results", [])) + 1)
                            res = _add_candidate(current_lot, unit, rank, im.start(2), im.end(2))
                            if res is not None:
                                tail = text[im.end(2) : min(len(text), im.end(2) + 60)]
                                if (pm := _CANDIDATE_INLINE_PRICE_RE.match(tail)):
                                    ps = im.end(2) + pm.start(1)
                                    pe = im.end(2) + pm.end(1)
                                    is_unit = is_unit_rate_price(tail, end_pos=pm.end(1), header=pm.group(0))
                                    self._attach_candidate_price(
                                        ctx, res, unit.span(ps, pe), header=pm.group(0), force_unit=is_unit,
                                    )
                        current_lot = lh[0]
                        last_pos = offset_base + len(line)
                for im in _CANDIDATE_INLINE_RE.finditer(text, last_pos):
                    rank = _parse_rank(im.group(1), len(lots_map.get(current_lot, {}).get("bid_results", [])) + 1)
                    res = _add_candidate(current_lot, unit, rank, im.start(2), im.end(2))
                    if res is None:
                        continue
                    tail = text[im.end(2) : min(len(text), im.end(2) + 60)]
                    if (pm := _CANDIDATE_INLINE_PRICE_RE.match(tail)):
                        ps = im.end(2) + pm.start(1)
                        pe = im.end(2) + pm.end(1)
                        is_unit = is_unit_rate_price(tail, end_pos=pm.end(1), header=pm.group(0))
                        self._attach_candidate_price(
                            ctx,
                            res,
                            unit.span(ps, pe),
                            header=pm.group(0),
                            force_unit=is_unit,
                        )
        if not lots_map:
            # Explicit unranked single-candidate heading line (e.g. "七、中标候选人：福建玖大建设工程有限公司 ，资质为：...").
            current_lot = "1"
            for b in doc.blocks:
                if b["kind"] == "table":
                    continue
                text = b.get("text", "")
                unit = TextUnit(text, b["index"])
                for offset_base, line in _iter_lines_with_offsets(text):
                    if (lh := _match_lot_heading(line)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                        current_lot = lh[0]
                        continue
                    if (sm := re.match(r"^\s*(?:[一二三四五六七八九十\d]+[、.．]\s*)?(?:中标|成交)候选(?:人|供应商)(?:名称)?\s*[：:]\s*([^，,；;。\n]{3,80})", line)):
                        res = _add_candidate(
                            current_lot,
                            unit,
                            len(lots_map.get(current_lot, {}).get("bid_results", [])) + 1,
                            offset_base + sm.start(1),
                            offset_base + sm.end(1),
                            require_org_or_uscc=True,
                        )
                        if res is not None and (pm := re.search(r"(?:投标报价|响应报价|投标价格|报价)\s*[：:]\s*(?:人民币)?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                            p_sp = unit.span(offset_base + pm.start(1), offset_base + pm.end(1))
                            self._attach_candidate_price(ctx, res, p_sp, header=line)

        return [
            {**lot_obj, "bid_results": self._fold_same_rank_candidate_consortiums(lot_obj["bid_results"])}
            for lot_obj in lots_map.values()
            if lot_obj["bid_results"]
        ]


_CANDIDATE_SUB_LABELS = frozenset({
    "单位名称", "企业名称", "名称", "投标人名称", "候选人名称", "供应商名称", "中标人名称",
    "中标单位名称", "联合体名称", "联合体牵头人", "牵头人", "牵头人名称", "牵头单位",
    "联合体成员", "成员单位", "成员单位名称", "联合体成员名称",
})
_COLUMN_HEADER_WORDS = (
    "采购内容", "项目名称", "标段", "包号", "包件", "地址", "信用代码",
    "数量", "单价", "备注", "品牌", "规格", "型号", "名称", "金额", "价格", "报价",
    "项目经理", "项目负责人", "工期", "交货期", "质量",
    "人员类别", "姓名", "职务", "业绩名称", "合同签订时间",
)
_HENAN_UNIT_HEADERS = frozenset({"单位", "金额单位", "币种/单位"})
_STRICT_CNY_UNITS = frozenset({"元", "万元", "亿元"})
_CONTINUATION_RESET_RE = re.compile(
    r"评审专家|代理服务收费|公告期限|其他补充事宜|凡对本次公告内容提出询问|采购人信息|采购代理机构信息"
)
_CONTINUATION_HEADER_WORDS = ("供应商", "中标人", "中标金额", "成交金额", "包号", "采购内容")
_STRICT_AWARD_WINNER_COL_RE = re.compile(
    r"^(?:中标人|中标人名称|中标单位|中标单位名称|中标供应商|中标供应商名称|成交人|成交供应商|成交供应商名称|拟中标人)$"
)
_NO_PRICE_AWARD_ANCHOR_RE = re.compile(
    r"^(?:包号|包件号|标包号|包名称|标包|标包编号|标的|标段|标段编号|标段名称|标段（包）名称|标段[（(]包[)）]号|采购包|采购包号|采购包名称|分包|分包号|序号|排名)$"
)
_CANDIDATE_TABLE_STOP_RE = re.compile(
    r"^(?:异议|提出异议|异议与投诉|投诉|监督|行政监督|监管部门|公示时间|公示期|公示期限|公示开始|公示截止|公示结束"
    r"|联系方式|联系方法|招标人|采购人|建设单位|业主单位|代理机构|招标代理|采购代理|评标委员会|评标情况|评审情况"
    r"|被否决|否决投标|废标|无效标|其他投标人|未中标|附表|附件|备注|说明|发布媒介|信息发布"
    r"|不合格原因|否决原因|废标原因|无效原因|定标方法|定标方式)"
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
    r"|打分|评分情况|评标委员会对.*打分|被确定为废标|废标投标|不合格投标|无效投标|报价修正|定标投票|得票数"
)
_AWARD_WINNER_BANNER_RE = re.compile(r"^(?:中标|成交)(?:人|单位|供应商)(?:信息|情况|名单)?$")
_EXPERT_NOISE_ORG_RE = re.compile(r"^(?:(?:评标|评审)?专家\s*\d+|招标人代表\s*\d+)$")
_EVAL_TABLE_NOISE_ORG_RE = re.compile(
    r"综合评估得分|综合评标得分|经评审的投标价|否决投标|评分项|评审情况|除中标候选人之外"
)


_NON_CANDIDATE_HEADER_KEYWORDS = (
    "不合格原因", "否决原因", "废标原因", "无效原因", "修正原因",
    "得票数", "资审得分", "人员类别", "业绩名称", "合同签订时间",
)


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


def _is_non_candidate_table_header(compact_header: list[str]) -> bool:
    if any(kw in h for h in compact_header for kw in _NON_CANDIDATE_HEADER_KEYWORDS):
        return True
    if "评审结果" in compact_header and any("原因" in h for h in compact_header):
        return True
    if sum(1 for h in compact_header if "评委" in h or "专家" in h) >= 2:
        return True
    if any("姓名" in h for h in compact_header) and any("职务" in h or "岗位" in h for h in compact_header):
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


_ENTITY_END_FOR_MFR_RE = re.compile(load_bundle()["orgs"]["patterns"]["entity_end_pattern"])


def _row_is_single_merged_banner(row: list[Span | None]) -> bool:
    nonempty = [(c.row, c.col) for c in row if c is not None and c.text.strip()]
    return bool(nonempty) and len(set(nonempty)) == 1


def _is_candidate_stop_row(row: list[Span | None], name_col: int) -> bool:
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


def _detect_lot_cols(header: list[str]) -> tuple[int | None, int | None]:
    norm_headers = [re.sub(r"\s+", "", h or "") for h in header]
    num_col: int | None = None
    name_col: int | None = None
    for i, nh in enumerate(norm_headers):
        if not _is_lot_header(nh):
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
) -> tuple[int | None, int | None, int | None, int | None, int | None, int | None, int | None]:
    norm_headers = [re.sub(r"\s+", "", h or "") for h in header]
    mfr_col = next((i for i, h in enumerate(header) if _is_manufacturer_header(h)), None)
    item_col = next((i for i, h in enumerate(header) if _is_item_name_header(h)), None)
    brand_col = next((i for i, nh in enumerate(norm_headers) if "品牌" in nh), None)
    model_col = next(
        (i for i, nh in enumerate(norm_headers) if any(k in nh for k in ("规格型号", "型号", "规格")) and "名称" not in nh),
        None,
    )
    qty_col = next(
        (i for i, nh in enumerate(norm_headers) if "数量" in nh and "序号" not in nh),
        None,
    )
    unit_price_col = next(
        (i for i, nh in enumerate(norm_headers) if "单价" in nh and "数量" not in nh and "总" not in nh),
        None,
    )
    item_unit_col = next(
        (i for i, nh in enumerate(norm_headers) if nh in ("单位", "计量单位", "计价单位") and "中标" not in nh and "成交" not in nh and "采购" not in nh and "招标" not in nh),
        None,
    )
    return mfr_col, item_col, brand_col, model_col, qty_col, unit_price_col, item_unit_col


_QTY_VAL_UNIT_RE = re.compile(r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z\u4e00-\u9fa5²³/%／]{1,12})?\s*$")
_UNIT_PRICE_UNIT_RE = re.compile(r"(?:亿元|万元|元)\s*[/／]\s*([A-Za-z\u4e00-\u9fa5²³]{1,10})")


def _build_item_quantity(ctx: ExtractionContext, qcell: Span, default_unit_span: Span | None = None) -> dict | None:
    m = _QTY_VAL_UNIT_RE.match(qcell.text or "")
    if not m:
        return None
    raw_num = m.group(1).replace(",", "")
    try:
        if Decimal(raw_num) <= 0:
            return None
    except InvalidOperation:
        return None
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


def _resolve_unit_price_unit_span(
    up_cell: Span,
    qty_cell: Span | None,
    item_unit_cell: Span | None,
    header_text: str,
) -> Span | None:
    if (um := _UNIT_PRICE_UNIT_RE.search(up_cell.text or "")) is not None:
        u_txt = um.group(1).strip()
        if u_txt:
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
        if ut and not PLACEHOLDER_ORG.fullmatch(ut) and not re.fullmatch(r"(?:无|/|暂无|-+)", ut):
            return item_unit_cell
    if qty_cell is not None and (qm := _QTY_VAL_UNIT_RE.match(qty_cell.text or "")) is not None and qm.group(2):
        u_txt = qm.group(2).strip()
        if u_txt and u_txt not in _STRICT_CNY_UNITS:
            return Span(
                text=u_txt,
                block=qty_cell.block,
                char_start=qty_cell.char_start + qm.start(2),
                char_end=qty_cell.char_start + qm.end(2),
                row=qty_cell.row,
                col=qty_cell.col,
            )
    return None


def _is_manufacturer_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    if any(bad in cleaned for bad in ("地址", "电话", "联系", "国别", "国家", "品牌")):
        return False
    return bool(re.search(r"制造商|生产厂家|生产厂商", cleaned))


def _is_item_name_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    if any(bad in cleaned for bad in ("地址", "代码", "电话", "联系", "报价", "金额", "单价", "总价", "数量", "品牌", "型号", "规格")):
        return False
    return any(k in cleaned for k in ("货物名称", "设备名称", "产品名称", "标的名称", "采购内容", "品目名称", "服务名称"))


def _is_valid_legal_manufacturer(raw: str) -> bool:
    cleaned = clean_org_name(raw)
    return bool(cleaned and len(cleaned) >= 4 and _ENTITY_END_FOR_MFR_RE.search(cleaned))


def _resolve_award_table_header(grid: list[list[Span | None]]) -> tuple[int, list[str], bool]:
    """Detect optional single-cell banner row 0 (e.g. '中标单位信息') ahead of real column headers in row 1."""
    row0 = [s.text if s else "" for s in grid[0]]
    if len(grid) >= 3:
        unique_row0 = {
            (s.row, s.col): s.text.strip()
            for s in grid[0]
            if s is not None and s.text.strip()
        }
        if len(unique_row0) <= 1:
            banner = next(iter(unique_row0.values()), "")
            from_winner_banner = bool(_AWARD_WINNER_BANNER_RE.fullmatch(re.sub(r"\s+", "", banner)))
            row1 = [s.text if s else "" for s in grid[1]]
            if any(_is_winner_name_header(h, allow_generic_org=from_winner_banner) for h in row1):
                return 1, row1, from_winner_banner
    return 0, row0, False


def _looks_like_horizontal_award_table(grid: list[list[Span | None]]) -> bool:
    """Return True when grid represents a multi-column horizontal award table (with or without banner row 0)."""
    if len(grid) < 2:
        return False
    if len(grid[0]) >= 2 and grid[0][0] is not None and KV_AWARD_WINNER.fullmatch(_clean_kv_label(grid[0][0].text)):
        if grid[1][0] is not None and grid[1][0].row == 0 and grid[1][0].col == 0:
            return False
        if len(grid[0]) >= 3 and grid[0][1] is not None:
            sub0 = _clean_kv_label(grid[0][1].text)
            if sub0 in _CANDIDATE_SUB_LABELS or sub0 in ("地址", "统一社会信用代码", "信用代码", "报价", "中标价", "金额"):
                return False
    header_idx, header, from_winner_banner = _resolve_award_table_header(grid)
    if len(grid) < header_idx + 2:
        return False
    name_col = next((i for i, h in enumerate(header) if _is_winner_name_header(h, allow_generic_org=from_winner_banner)), None)
    if name_col is None:
        return False
    price_col = next((i for i, h in enumerate(header) if _is_award_price_header(h)), None)
    if header_idx == 0 and price_col is not None and _looks_like_kv_row0(grid[0], name_col, price_col):
        return False
    if price_col is not None:
        return True
    return any(_NO_PRICE_AWARD_ANCHOR_RE.fullmatch(re.sub(r"\s+", "", h)) for h in header)


def _looks_like_kv_row0(row0: list[Span | None], name_col: int, price_col: int) -> bool:
    """Detect a 4-column KV data row at row 0 (e.g. 中标人 | 甲公司 | 中标价 | 100万元) so _award_tables yields to _award_kv_tables."""
    if price_col + 1 < len(row0) and (pv := row0[price_col + 1]) is not None:
        ph = row0[price_col].text if row0[price_col] else ""
        unit = "亿元" if "亿元" in ph else ("万元" if "万元" in ph else ("元" if "元" in ph else None))
        if parse_money(pv.text, default_unit=unit) is not None or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?%", pv.text.strip()):
            return True
    if name_col + 1 < len(row0) and price_col == name_col + 2 and row0[name_col] is not None:
        if KV_AWARD_WINNER.fullmatch(_clean_kv_label(row0[name_col].text)):
            nv = row0[name_col + 1]
            if nv is not None and not _is_header_noise_org(nv.text) and not any(w in nv.text for w in _COLUMN_HEADER_WORDS):
                return True
    return False


def _clean_kv_label(text: str) -> str:
    return re.sub(r"\s+", "", text).rstrip("：:")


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


def _is_rank_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    return cleaned in ("名次", "排名", "排序", "候选人排序", "候选人名次", "序号")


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


def _is_winner_name_header(h: str, *, allow_generic_org: bool = False) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    if any(bad in cleaned for bad in ("地址", "信用代码", "代码", "电话", "联系", "邮箱", "备注", "报价", "金额", "价格")):
        return False
    if allow_generic_org and cleaned in ("单位名称", "企业名称", "名称"):
        return True
    return (
        "供应商名称" in cleaned
        or "中标人名称" in cleaned
        or "中标单位" in cleaned
        or cleaned in ("中标人", "成交人", "成交供应商", "中标供应商")
    )


def _is_award_price_header(h: str) -> bool:
    cleaned = re.sub(r"\s+", "", h)
    return (
        ("金额" in cleaned and ("中标" in cleaned or "成交" in cleaned))
        or "中标价" in cleaned
        or "成交价" in cleaned
    )


def label_text(span: Span | None) -> str:
    return span.text if span else ""


def _within_org_bytes(span: Span | None) -> bool:
    return span is not None and len(span.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES
