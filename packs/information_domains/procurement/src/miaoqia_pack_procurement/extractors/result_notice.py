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
    is_plausible_uscc,
    normalize_procurement_category,
)
from miaoqia.sdk.document import (
    _CROSS_BLOCK_LABEL_REJECT_RE,
    _OPT_LABEL_NUM_RE,
    Span,
    TextUnit,
    _first_nonempty_line_span,
)
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE, is_footnote_or_junk_lot_key
from miaoqia.sdk.validation import evidence_links
from miaoqia.sdk.zh import parse_money

from ._common import (
    EXPLICIT_TOTAL_PRICE_LABEL_RE,
    MAX_ORG_NAME_BYTES,
    UNIT_RATE_PREFIX_RE,
    _PERF_CUE_RE,
    _eligible_buyer_block_indices,
    _has_prior_perf_before,
    _is_center_self_procurement_title,
    _iter_lines_with_offsets,
    _table_cell_in_perf_column,
    block_clause_prefix_before_span,
    extract_buyer_and_agency,
    extract_emall_method,
    extract_objection_dept_corporate_buyer,
    is_reagent_sub_1k_unit_price,
    is_trading_center_or_gov_proc_center,
    sanitize_lot_name,
    attach_org_uscc,
    attach_procurement_category,
    attach_title_subject_categories,
    extract_buyer,
    extract_project_code,
    extract_published_at,
    find_approval_code_span,
    find_labeled_money,
    has_strong_body_termination,
    is_unit_rate_price,
    iter_labeled,
    resolve_fallback_location,
    section_org,
)
from .awarded_items import (
    attach_awarded_item_manufacturers as _attach_awarded_item_manufacturers_impl,
    attach_awarded_items_by_lot as _attach_awarded_items_by_lot_impl,
    extract_table_awarded_item as _extract_table_awarded_item_impl,
    item_dedup_key as _item_dedup_key,
)
from .notice_title import CANDIDATE, RESULT_MARK, RESULT_SUFFIX, classify_title_text, primary_title
from .termination_notice import TerminationNoticeExtractor
from .table_grid import (
    CN_NUM,
    KV_AWARD_PRICE,
    KV_AWARD_WINNER,
    KV_CANDIDATE_LABEL,
    KV_CANDIDATE_PRICE,
    PENDING,
    PLACEHOLDER_ORG,
    USCC_EXACT,
    AwardColumnBinding,
    AwardTableColumnStrategy,
    CandidateTableColumnStrategy,
    DOMTableGridParser,
    LotKeyCellSpec,
    OrgCellSpec,
    RowRole,
    UsccCellSpec,
    _CANDIDATE_SKIP_BANNER_RE,
    _CANDIDATE_SUB_LABELS,
    _CANDIDATE_TABLE_STOP_RE,
    _CONTINUATION_HEADER_WORDS,
    _CONTINUATION_RESET_RE,
    _HENAN_UNIT_HEADERS,
    _KV_CONSORTIUM_MEMBER_RE,
    _STRICT_CNY_UNITS,
    _TRANSPOSED_CANDIDATE_ROW_RE,
    _build_item_quantity,
    _clean_kv_label,
    _detect_item_cols,
    _detect_lot_cols,
    _is_candidate_name_header,
    _is_candidate_price_header,
    _is_header_noise_org,
    _is_item_name_header,
    _is_manufacturer_header,
    _is_non_candidate_table_header,
    _is_rank_header,
    _is_valid_legal_manufacturer,
    _is_winner_name_header,
    _next_row_value,
    _parse_rank,
    _preceding_block_matches_skip_banner,
    _resolve_unit_price_unit_span,
    _within_org_bytes,
    clean_org_span,
    clean_org_spans_from_cell,
    extract_standalone_lot_heading,
    is_major_section_reset,
    is_buyer_header_noise,
    looks_like_horizontal_award_table,
    normalize_lot_key as _lot_key,
)

RESULT_TITLE = re.compile(rf"(?:{RESULT_MARK})[^\n]{{0,12}}{RESULT_SUFFIX}|(?:中标|成交)信息|{CANDIDATE.pattern}|\S{{4,}}结果(?:公告|公示)|采购的结果公告")
RESULT_KINDS = ("award", "candidate", "framework")
NOT_RESULT = re.compile(
    r"(?:更正|澄清|变更|补充|补遗|答疑|延期|修改|终止|中止|废标|流标|失败|取消|验收|合同|资格(?:预审|后审|审查))(?:结果)?(?:公告|公示|通知|函)"
    r"|(?:中标|成交|结果|候选人|候选供应商|入围)(?:更正|澄清|变更|补充|补遗|答疑|延期|修改|终止|中止|废标|流标|取消)(?:公告|公示|通知|函)?"
    r"|入围(?:公开)?(?:招标|采购|遴选|比选|磋商|谈判|询价|询比)公告"
    r"|未(?:入围|中标|成交)|否决投标|被否决|无效(?:投标|标)|不合格投标|资格审查未通过|评审未通过"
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
CN_NUM = CN_NUM
LOT_HEAD = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.．]\s*|[（(][一二三四五六七八九十\d]+[）)]\s*)?"
    r"(?:"
    r"第\s*([一二三四五六七八九十\d]+|[A-Za-z]{1,6}[-_]?\d{1,3}[A-Za-z]?)\s*(?:采购包|包件|标段|标包|分包|包|标)"
    r"|(?:采购包|包件|标段|标包|分包|包)(?:名称[：:])?\s*([一二三四五六七八九十\dA-Za-z]+)"
    r"|([一二三四五六七八九十]+)\s*(?:采购包|包件|标段|标包|分包|包)"
    r")(?:\s*([：:（(].*))?$"
)
FRAMEWORK_LOT = re.compile(r"^包(\d+)（排序及入围供应商名称）[：:]$")
RANKED_LINE = re.compile(r"^(\d{1,3})\s+(\S.{1,60})$")
PDF_WINNER = re.compile(
    r"中标人\d+[：:]\s*([^，,\n]{2,60})[，,]\s*投标报价[：:]\s*"
    r"((?:年|综合|固定|控制)?单价(?:合计|汇总|总计|小计)?(?:报价)?)?\s*"
    r"(?<![0-9.])([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*(?:亿元|万元|元))"
)
SUPPLIER = re.compile(
    r"^(?:(?:中标|成交)?供应商(?:名称)?|中标人名称|中标单位名称|中标企业名称|中标人|中标单位|中标企业|中标方|成交方|"
    r"中标联合体|联合体牵头人(?:名称)?|牵头单位(?:名称)?)"
    r"(?:[（(]\s*(?:联合体)?(?:牵头人|牵头单位|主办方|牵头方)\s*[）)])?[：:]\s*(.+?)\s*$"
)
AMOUNT = re.compile(
    r"^(?:中标[（(]成交[）)]金额|中标[（(]成交金额[）)]|中标金额|成交金额|中标报价|成交报价|中标总价|成交总价|中标总金额|成交总金额|签约合同价|合同价|中标价|中标价格|成交价)[：:]\s*(?:人民币)?\s*(.+?)\s*$"
)
_SUPPLIER_MEMBER_LINE = re.compile(
    r"^(?:联合体)?成员(?:单位|方)?(?:[一二三四五六七八九十\d]+)?(?:名称)?[：:]\s*(.+?)\s*$"
)
_POSITIVE_CONSORTIUM_DOC_RE = re.compile(r"(?<!不接受)(?<!非)(?<!禁止)(?<!拒绝)(?<!不得)(?<!无)联合体")
_MULTI_WINNER_OR_FRAMEWORK_TITLE_RE = re.compile(
    r"框架|入围|框采|多名|多家|份额|备选|名录|供应商库|短名单|集采|集中采购|分包确定|按比例分配"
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
    r"^\s*[，,]?\s*(?:投标报价|响应报价|投标价格|报价)\s*[：:]\s*(?:人民币)?\s*(?<![0-9.])([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*(?:亿元|万元|元))"
)
_EXPLICIT_CNY_TAX_TAIL_RE = re.compile(
    r"(?<![0-9.])([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*(?:亿元|万元|元))(?=\s*(?:[，,;；]?\s*(?:增值税)?税率|$))"
)
_CONSORTIUM_LINE_RE = re.compile(r"")
VOIDED = re.compile(
    r"(?:第\s*([一二三四五六七八九十\d]+)\s*(?:包|标段|标包|分包|包件)"
    r"|(?:分包|标段|标包|包件|包)\s*([一二三四五六七八九十\d]+))"
    r"[^。；;\n]{0,40}?(?<![未不无])(?:废标|流标|终止采购|招标失败|采购失败)"
)
CONSORTIUM = re.compile(r"中标供应商([^，,。]{4,60})[，,]\s*联合体成员(?:单位)?为[：:]\s*([^。]{4,200})")
MONEY_PAREN = re.compile(r"^([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*[（(](亿元|万元|元)[）)]$")
UNITS = {"元": Decimal(1), "万元": Decimal(10000), "亿元": Decimal(100000000)}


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


_CN_LOT_REMOVED = _lot_key


def _dec_norm(raw_val: object) -> str | None:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    try:
        d = Decimal(str(raw_val).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not d.is_finite() or d <= 0:
        return None
    s = format(d.normalize(), "f")
    return s.rstrip("0").rstrip(".") or "0" if "." in s else s


def _has_positive_consortium_doc_cue(doc: Document) -> bool:
    neg_prefixes = ("不接受", "非", "禁止", "拒绝", "不得", "不允许", "无", "不采用", "不组成")
    for u in doc.units():
        pos = 0
        txt = u.text
        while (idx := txt.find("联合体", pos)) >= 0:
            before = re.sub(r"\s+", "", txt[max(0, idx - 10) : idx])
            if not any(before.endswith(neg) for neg in neg_prefixes):
                return True
            pos = idx + 3
    return False


class ResultNoticeExtractor:
    id = "proc.result-notice"
    version = "0.2.35"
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
        elif (emall_m := extract_emall_method(title.text)) is not None:
            fact["method"] = emall_m
        buyer_span, agency_span = self._buyer_and_agency(doc, title_text=title.text)
        if buyer_span is not None:
            fact["buyer"] = ctx.org(buyer_span)
            attach_org_uscc(doc, ctx, fact["buyer"], span=buyer_span)
        if agency_span is not None:
            fact["agency"] = ctx.org(agency_span)
            attach_org_uscc(doc, ctx, fact["agency"], span=agency_span)
        loc_span = find_region_span(doc, buyer_span=buyer_span)
        if loc_span is None:
            loc_span = find_title_region_span(doc, title)
        if loc_span is None:
            loc_span = find_buyer_region_span(doc, buyer_span)
        source_area_span = find_source_area_region_span(doc) if loc_span is None else None
        approval_code_span = find_approval_code_span(doc) if loc_span is None else None
        if (
            loc := resolve_fallback_location(
                doc,
                ctx,
                loc_span=loc_span,
                project_code_span=code,
                title_span=title,
                source_area_span=source_area_span,
                approval_code_span=approval_code_span,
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
            if not candidate and (body_term := has_strong_body_termination(doc)) is not None:
                reason_span = TerminationNoticeExtractor._reason(doc) or body_term[1]
                end_nt, end_type = TerminationNoticeExtractor._classify_ending(
                    title.text, reason_span.text if reason_span is not None else ""
                )
                if body_term[0] == "voided":
                    end_nt, end_type = "failure", "voided"
                elif end_type == "terminated" and body_term[0] == "failed_bid":
                    end_nt, end_type = "failure", "failed_bid"
                fact["notice_type"] = end_nt
                fact.pop("award_amount", None)
                ending_obj: dict = {"ending_type": end_type}
                if reason_span is not None:
                    ending_obj["reason"] = ctx.text(reason_span, confidence=0.9)
                fact["ending"] = ending_obj
            elif self._has_pending_attachment_body(doc):
                fact["result_details_pending"] = True
                warnings.append({"code": "RESULT_DETAILS_PENDING", "message": "结果明细仅在附件中，不伪造中标人或候选人"})
        fact["lots"] = lots or [{"lot_key": "1"}]
        if warnings:
            fact["quality"] = {"status": "warning", "warnings": warnings}
        if not any(lot.get("bid_results") for lot in fact["lots"]) and not fact.get("result_details_pending") and not fact.get("ending"):
            res.warnings.append({"code": "NO_RESULT", "message": "未识别任何结果"})
        res.facts.append(fact)
        used_refs = {ref for _, ref in evidence_links([fact])}
        for k in list(ctx.evidence):
            if k not in used_refs:
                del ctx.evidence[k]
        return res

    # ---------- 通用 ----------
    @staticmethod
    def _is_degenerate_title(text: str) -> bool:
        s = (text or "").strip()
        if len(s) < 4 or s.isdigit():
            return True
        return not any("\u4e00" <= ch <= "\u9fff" or ch.isalpha() for ch in s)

    @staticmethod
    def _project_name_title(doc: Document) -> Span | None:
        for b in doc.blocks[:20]:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            offset = 0
            for raw_line in text.splitlines(keepends=True):
                line = raw_line.rstrip("\r\n")
                if (m := BODY_PROJECT_NAME.match(line)):
                    raw_val = m.group(1)
                    val = raw_val.strip()
                    if val and not ResultNoticeExtractor._is_degenerate_title(val):
                        s = m.start(1) + (len(raw_val) - len(raw_val.lstrip()))
                        e = s + len(val)
                        return TextUnit(text, b["index"]).span(offset + s, offset + e)
                offset += len(raw_line)
        labeled = doc.find_labeled(["采购项目名称", "项目名称", "标段名称"], skip_horizontal_table_headers=True)
        if (
            labeled is not None
            and labeled.text.strip()
            and not UI_BANNER_LINE.match(labeled.text.strip())
            and not ResultNoticeExtractor._is_degenerate_title(labeled.text.strip())
        ):
            return labeled
        return None

    def _title(self, doc: Document) -> Span | None:
        """明确的采购结果公告标题优先；避开前端按钮横幅、纯数字序号伪标题与纯类型标题时取“采购项目名称”；其他格式取首块首行。"""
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
            if UI_BANNER_LINE.match(cand.text.strip()) or self._is_degenerate_title(cand.text.strip()):
                saw_banner = True
                if first_span is None:
                    first_span = cand
                continue
            first_span = cand
            break
        if first_span is not None and (
            saw_banner
            or UI_BANNER_LINE.match(first_span.text.strip())
            or _GENERIC_RESULT_TITLE_RE.fullmatch(first_span.text.strip())
            or self._is_degenerate_title(first_span.text.strip())
        ):
            if (proj := self._project_name_title(doc)) is not None:
                return proj
            if self._is_degenerate_title(first_span.text.strip()):
                return None
        return first_span

    def _first(self, doc: Document, pattern: re.Pattern, group: int = 1) -> Span | None:
        for u in doc.units():
            if (m := pattern.search(u.text)):
                g = group if pattern.groups >= group else 0
                return u.span(m.start(g), m.end(g))
        return None

    def _buyer_and_agency(self, doc: Document, *, title_text: str = "") -> tuple[Span | None, Span | None]:
        """提取采购人/招标人与代理机构：复用 _common.extract_buyer_and_agency，并拦截业绩段与非自采交易中心。"""
        common_buyer, common_agency = extract_buyer_and_agency(doc, title_text=title_text)
        if common_buyer is not None and not is_buyer_header_noise(common_buyer.text) and _within_org_bytes(common_buyer):
            return common_buyer, common_agency
        fallback_buyer = self._buyer_fallback(doc, title_text=title_text)
        if fallback_buyer is not None and is_trading_center_or_gov_proc_center(fallback_buyer.text) and not _is_center_self_procurement_title(title_text, fallback_buyer.text):
            return None, common_agency or fallback_buyer
        return fallback_buyer, common_agency

    def _buyer(self, doc: Document, *, title_text: str = "") -> Span | None:
        buyer, _ = self._buyer_and_agency(doc, title_text=title_text)
        return buyer

    def _buyer_fallback(self, doc: Document, *, title_text: str = "") -> Span | None:
        """宽容兜底：严格过滤过往业绩区块、集中采购机构信息与非自采交易中心。"""
        eligible = _eligible_buyer_block_indices(doc)

        def _usable(cand: Span | None) -> Span | None:
            if cand is None or is_buyer_header_noise(cand.text) or not _within_org_bytes(cand):
                return None
            if is_trading_center_or_gov_proc_center(cand.text) and not _is_center_self_procurement_title(title_text, cand.text):
                return None
            return cand

        label = re.compile(r"(?:^|[\s.．、\d])(?:招\s*标\s*人|招\s*标\s*单\s*位|采\s*购\s*人|采\s*购\s*单\s*位|建\s*设\s*单\s*位|发\s*包\s*人|项\s*目\s*业\s*主|业\s*主\s*单\s*位)[：:]\s*([^\n，,。；;]{4,80})", re.M)
        for u in doc.units():
            if u.block not in eligible:
                continue
            for m in label.finditer(u.text):
                if _has_prior_perf_before(u, m.start()) or _table_cell_in_perf_column(doc, u):
                    continue
                bs, be = m.start(1), m.end(1)
                seg = u.text[bs:be]
                if cue := re.search(r"[\s　]+\S{2,12}[：:]|[（(]\s*(?:电话|联系电话|地址|联系地址|联系人|统一社会信用代码|信用代码)[：:]", seg):
                    be = bs + cue.start()
                while be > bs and u.text[be - 1] in " \t　:：":
                    be -= 1
                if be > bs:
                    if (cand := _usable(clean_org_span(u.span(bs, be)))) is not None:
                        return cand
        name_colon_re = re.compile(rf"^{_OPT_LABEL_NUM_RE}(?:单位)?名\s*称[：:]$")
        stop_re = re.compile(r"代理机构信息|集中采购(?:实施)?机构信息|项目联系方式")
        section = False
        for idx, b in enumerate(doc.blocks):
            text = b.get("text", "")
            if b["kind"] == "table":
                continue
            if re.search(r"采购人信息|招标人信息|建设单位信息|发包人信息|业主信息|采购单位信息|招标单位信息", text):
                section = True
                continue
            if section:
                if (m := re.match(r"^\s*(?:单位)?名\s*称[：:]\s*(\S.{2,60}?)\s*$", text)):
                    if (cand := _usable(clean_org_span(TextUnit(text, b["index"]).span(m.start(1), m.end(1))))) is not None:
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
                        if (cand := _usable(clean_org_span(raw_cand))) is not None:
                            return cand
                        break
                if stop_re.search(text):
                    break
        # 表格排版的采购人信息：文本单元保留换行，仍按小节边界读取。
        for u in doc.units():
            if u.block not in eligible:
                continue
            m = re.search(r"(?:采购人信息|招标人信息|建设单位信息|采购单位信息|招标单位信息)\s+(?:单位)?名\s*称[：:]\s*([^\n]+)", u.text)
            if m:
                if (cand := _usable(clean_org_span(u.span(m.start(1), m.end(1))))) is not None:
                    return cand
        for raw_cand in iter_labeled(doc, [
            "招标人", "招标人名称", "招标单位", "采购人", "采购人名称", "采购单位",
            "发包人", "发包人名称", "建设单位", "建设单位名称", "公示单位",
            "项目业主", "业主单位", "招标人（项目业主）", "招标人(项目业主)",
        ], skip_horizontal_table_headers=True, unwrap_org=True, exclude_perf=True):
            if (found := _usable(clean_org_span(raw_cand))) is not None:
                return found
        agency_sp = doc.find_labeled(["招标代理机构", "采购代理机构", "代理机构"]) or section_org(
            doc, r"(?:采购|招标)?代理机构信息|集中采购(?:实施)?机构信息", r"项目联系方式|联系方法|采购人信息|招标人信息"
        )
        return _usable(extract_objection_dept_corporate_buyer(
            doc,
            agency_text=agency_sp.text if agency_sp is not None else None,
        ))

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
        """Delegate same-rank consortium folding to the shared SDK helper."""
        from miaoqia.sdk.canon.bidder_merge import fold_same_rank_candidate_consortiums

        return fold_same_rank_candidate_consortiums(
            results,
            fold_shared_same_price=True,
            price_norm_fn=_dec_norm,
        )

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
        title_text: str = "",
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
            is_unit = is_unit or is_reagent_sub_1k_unit_price(money, f"{title_text} {header}")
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
        title_text = (
            fact["title"]["value"]
            if isinstance(fact.get("title"), dict) and isinstance(fact["title"].get("value"), str)
            else ""
        )
        if (
            len(lots) >= 2
            and title_text
            and not re.search(
                r"(?:[、,，至~～\-—及和与/／]\s*(?:(?:第\s*)?[一二三四五六七八九十0-9]+\s*(?:标段|标包|包件|分包|包)|(?:采购包|合同包|标段|标包|包件|分包|标项|包)\s*[0-9]+)"
                r"|(?:第\s*)?[一二三四五六七八九十0-9]+\s*[、,，至~～\-—及和与/／]\s*[一二三四五六七八九十0-9]+\s*(?:标段|标包|包件|分包|包)"
                r"|(?:采购包|合同包|标段|标包|包件|分包|标项|包)\s*[一二三四五六七八九十0-9A-Za-z]+\s*[、,，至~～\-—及和与/／]\s*[一二三四五六七八九十0-9A-Za-z]+)",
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
        _attach_awarded_item_manufacturers_impl(doc, ctx, lots)
        _attach_awarded_items_by_lot_impl(doc, ctx, lots, money_fn=self._money)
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
        if len(lots) == 1:
            only_lot = next(iter(lots.values()))
            only_brs = only_lot.get("bid_results")
            has_cp = isinstance((only_lot.get("conditions") or {}).get("contract_pricing"), dict)
            if (
                "award_amount" not in fact
                and not has_cp
                and isinstance(only_brs, list)
                and only_brs
                and all(isinstance(b, dict) and "price" not in b for b in only_brs)
            ):
                aw_sp, aw_unit = find_labeled_money(
                    doc,
                    ["中标（成交）金额", "中标(成交)金额", "中标（成交金额）", "中标(成交金额)", "中标金额", "成交金额", "中标总金额", "成交总金额"],
                )
                if (
                    aw_sp is not None
                    and not is_unit_rate_price(aw_sp.text, block_prefix=block_clause_prefix_before_span(doc, aw_sp))
                    and (aw_m := self._money(ctx, aw_sp, default_unit=aw_unit)) is not None
                ):
                    fact["award_amount"] = aw_m
            if isinstance(only_brs, list) and 2 <= len(only_brs) <= 10 and only_lot.get("lot_key") != "unpartitioned":
                self._fold_single_lot_award_consortiums(
                    only_lot,
                    title_text=title_text,
                    procurement_category=fact.get("procurement_category"),
                    notice_award_amount=fact.get("award_amount"),
                    positive_doc_cue=_has_positive_consortium_doc_cue(doc),
                )
            only_brs_after = only_lot.get("bid_results")
            if (
                isinstance(only_brs_after, list)
                and len(only_brs_after) == 1
                and isinstance(only_brs_after[0], dict)
                and only_brs_after[0].get("consortium_members")
                and "price" not in only_brs_after[0]
                and not has_cp
                and isinstance(fact.get("award_amount"), dict)
                and fact["award_amount"].get("value")
            ):
                only_brs_after[0]["price"] = fact["award_amount"]
                only_brs_after[0]["price_kind"] = "total"
                if isinstance(fact["award_amount"].get("prov"), dict):
                    only_brs_after[0]["price_kind_prov"] = fact["award_amount"]["prov"]
        if fact.get("result_details_pending"):
            lots.setdefault("1", {"lot_key": "1"})
        return list(lots.values())

    @staticmethod
    def _fold_single_lot_award_consortiums(
        lot: dict,
        *,
        title_text: str,
        procurement_category: str | None,
        notice_award_amount: dict | None,
        positive_doc_cue: bool,
    ) -> None:
        """Fold unfolded single-lot works/consortium award winners into lead + consortium_members."""
        brs = lot.get("bid_results")
        if not isinstance(brs, list) or not (2 <= len(brs) <= 10):
            return
        if any(
            not isinstance(b, dict)
            or b.get("stage") != "award"
            or b.get("is_winner") is False
            or b.get("result_kind") == "framework_shortlist"
            or b.get("consortium_members")
            or b.get("awarded_items")
            for b in brs
        ):
            return
        if _MULTI_WINNER_OR_FRAMEWORK_TITLE_RE.search(title_text or ""):
            return
        if isinstance((lot.get("conditions") or {}).get("contract_pricing"), dict) and not positive_doc_cue:
            return
        prices: set[str] = set()
        for b in brs:
            pr = b.get("price")
            if isinstance(pr, dict) and (dn := _dec_norm(pr.get("value"))) is not None:
                prices.add(dn)
        if len(prices) > 1:
            return
        is_works = normalize_procurement_category(procurement_category, title_text or "") == "works"
        has_single_monetary_award = (len(prices) == 1) or (
            isinstance(notice_award_amount, dict) and _dec_norm(notice_award_amount.get("value")) is not None
        )
        if not ((is_works and has_single_monetary_award) or positive_doc_cue):
            return
        lead = brs[0]
        lead_bidder = lead.get("bidder") or {}
        lead_name = (lead_bidder.get("name_raw") or "").strip()
        seen = {(clean_org_name(lead_name) or lead_name).lower()} if lead_name else set()
        members: list[dict] = []
        for extra in brs[1:]:
            eb = extra.get("bidder")
            if isinstance(eb, dict):
                en = (eb.get("name_raw") or "").strip()
                ek = (clean_org_name(en) or en).lower()
                if en and ek not in seen:
                    seen.add(ek)
                    members.append(eb)
            if "price" not in lead and isinstance(extra.get("price"), dict):
                lead["price"] = extra["price"]
                for pk in ("price_kind", "price_kind_prov"):
                    if pk in extra:
                        lead[pk] = extra[pk]
        if not members:
            return
        lead["consortium_members"] = members
        if "price" not in lead and isinstance(notice_award_amount, dict) and notice_award_amount.get("value"):
            lead["price"] = notice_award_amount
            lead["price_kind"] = "total"
            if isinstance(notice_award_amount.get("prov"), dict):
                lead["price_kind_prov"] = notice_award_amount["prov"]
        lot["bid_results"] = [lead]

    @staticmethod
    def _dedupe_lot_bid_results(results: list[dict]) -> list[dict]:
        """Merge duplicate same-lot bid_results entries with matching normalized bidder, stage, and winner flag."""
        deduped: list[dict] = []
        by_key: dict[tuple[str, str, object], list[dict]] = {}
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
            inc_val = (entry.get("price") or {}).get("value") if isinstance(entry.get("price"), dict) else None
            matched_prev: dict | None = None
            for cand in by_key.get(k, ()):
                prev_val = (cand.get("price") or {}).get("value") if isinstance(cand.get("price"), dict) else None
                if prev_val is None or inc_val is None or str(prev_val).strip() == str(inc_val).strip():
                    matched_prev = cand
                    break
            if matched_prev is None:
                by_key.setdefault(k, []).append(entry)
                deduped.append(entry)
                continue
            if entry.get("stage") == "candidate":
                pr, ir = matched_prev.get("rank"), entry.get("rank")
                if isinstance(ir, int) and not isinstance(ir, bool) and ir >= 1:
                    if not isinstance(pr, int) or isinstance(pr, bool) or ir < pr:
                        matched_prev["rank"] = ir
            for opt_k in ("price", "price_kind", "price_kind_prov"):
                if opt_k not in matched_prev and opt_k in entry:
                    matched_prev[opt_k] = entry[opt_k]
            prev_b = matched_prev.setdefault("bidder", {})
            for b_k in ("uscc", "uscc_prov", "address"):
                if b_k not in prev_b and b_k in bidder:
                    prev_b[b_k] = bidder[b_k]
            if isinstance(entry.get("consortium_members"), list):
                p_members = matched_prev.setdefault("consortium_members", [])
                seen_m = {(clean_org_name((m.get("name_raw") or "")) or (m.get("name_raw") or "")).lower() for m in p_members if isinstance(m, dict)}
                seen_m.add(bnorm)
                for cm in entry["consortium_members"]:
                    if isinstance(cm, dict):
                        cn = (cm.get("name_raw") or "").strip()
                        ck = (clean_org_name(cn) or cn).lower()
                        if cn and ck not in seen_m:
                            seen_m.add(ck)
                            p_members.append(cm)
            if isinstance(entry.get("awarded_items"), list):
                p_items = matched_prev.setdefault("awarded_items", [])
                for ai in entry["awarded_items"]:
                    if isinstance(ai, dict) and not any(_item_dedup_key(x) == _item_dedup_key(ai) for x in p_items):
                        p_items.append(ai)
        return deduped

    @staticmethod
    def _append_consortium_members(ctx: ExtractionContext, target: dict, member_spans: list[Span]) -> None:
        lead_n = ((target.get("bidder") or {}).get("name_raw") or "").strip()
        seen_m = {(clean_org_name(lead_n) or lead_n).lower(), lead_n}
        m_list = target.setdefault("consortium_members", [])
        for existing_m in m_list:
            emn = (existing_m.get("name_raw") or "").strip()
            seen_m.update(((clean_org_name(emn) or emn).lower(), emn))
        for sp in member_spans:
            sp_key = (clean_org_name(sp.text) or sp.text.strip()).lower()
            if sp_key not in seen_m and sp.text.strip() not in seen_m:
                seen_m.update((sp_key, sp.text.strip()))
                m_list.append(ctx.org(sp))

    def _award_paragraphs(self, doc, ctx, lots, fact, warnings) -> None:
        """“第N包：/供应商名称：X/中标（成交）金额：Y”；无包头时为未分包。"""
        current = None
        pending_result = None
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            if (lh := _match_lot_heading(text)) is not None:
                if not is_footnote_or_junk_lot_key(lh[0]):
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
                org_spans = OrgCellSpec.extract_org_spans(raw_sup_span, max_bytes=MAX_ORG_NAME_BYTES, reject_header_fn=_is_header_noise_org)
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
            if (m := _SUPPLIER_MEMBER_LINE.match(text)) and pending_result is not None:
                m_span = unit.span(m.start(1), m.end(1))
                m_orgs = OrgCellSpec.extract_org_spans(m_span, max_bytes=MAX_ORG_NAME_BYTES, reject_header_fn=_is_header_noise_org)
                if m_orgs:
                    self._append_consortium_members(ctx, pending_result, m_orgs)
                continue
            if (m := AMOUNT.match(text)):
                span = unit.span(m.start(1), m.end(1))
                is_unit = is_unit_rate_price(span.text, block_prefix=block_clause_prefix_before_span(doc, span))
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
        """结果表：通过 DOMTableGridParser + AwardTableColumnStrategy 统一展开 rowspan/colspan 与多级表头并过滤合计/脚注/重复表头。"""
        last_binding: AwardColumnBinding | None = None
        current_heading_lot: str | None = None
        for b in doc.blocks:
            if b["kind"] != "table":
                btxt = b.get("text", "")
                if _CONTINUATION_RESET_RE.search(btxt):
                    last_binding = None
                if is_major_section_reset(btxt):
                    current_heading_lot = None
                elif hl := extract_standalone_lot_heading(btxt):
                    current_heading_lot = hl
                continue
            pgrid = DOMTableGridParser.parse_block(doc, b["index"])
            if not pgrid.rows:
                continue
            binding = AwardTableColumnStrategy.bind(pgrid)
            continuation = False
            if binding is not None and not binding.is_kv:
                if binding.unit_col is not None and binding.price_col is not None:
                    last_binding = binding
                else:
                    last_binding = None
                start_row = binding.data_start_row
            elif (
                last_binding is not None
                and last_binding.price_col is not None
                and last_binding.unit_col is not None
                and len(pgrid.rows[0]) == len(last_binding.header)
                and (uc := pgrid.rows[0][last_binding.unit_col]) is not None
                and uc.text.strip() in _STRICT_CNY_UNITS
                and not any(any(w in c.compact for w in _CONTINUATION_HEADER_WORDS) for c in pgrid.rows[0] if c is not None)
            ):
                binding = last_binding
                continuation = True
                start_row = 0
            else:
                # HTML 嵌套结果表被规范化为外表单元格中的多行文本；只接收完整、明确的单中标人折扣率行。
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

            name_col = binding.name_col
            price_col = binding.price_col
            lot_col, lot_name_col = binding.lot_col, binding.lot_name_col
            uscc_col, addr_col, unit_col, role_col = binding.uscc_col, binding.addr_col, binding.unit_col, binding.role_col
            mfr_col, item_col, brand_col, model_col, qty_col, unit_price_col, item_unit_col, total_price_col = binding.item_cols
            # Promote item_col -> lot_col when lot_col is absent and >=2 rows carry pure atomic lot labels (e.g. 包1/包2/包3).
            if lot_col is None and item_col is not None and item_col != name_col:
                from .table_grid import _LOT_KEY_STRIP_RE as _TG_LOT_KEY_STRIP_RE
                _lot_label_hits = 0
                for _r_chk in range(start_row, len(pgrid.rows)):
                    _sr = pgrid.raw_spans[_r_chk]
                    _ic = _sr[item_col] if item_col < len(_sr) else None
                    if _ic is not None and _ic.text.strip():
                        _compact = "".join(_ic.text.split())
                        if _TG_LOT_KEY_STRIP_RE.fullmatch(_compact):
                            _lot_label_hits += 1
                if _lot_label_hits >= 2:
                    lot_col = item_col
                    item_col = None
            cur_header = binding.header
            cur_header_spans = pgrid.raw_spans[binding.header_rows[-1]] if not continuation else None
            cur_all_header_spans = (
                [sp for hr in binding.header_rows for sp in pgrid.raw_spans[hr]]
                if not continuation else None
            )
            hdr_unit = binding.hdr_unit
            rate_spans: dict[str, list[Span]] = {}
            non_rate_lots: set[str] = set()
            valid_rows: list[tuple[list[Span | None], Span, list[Span], str, str | None, bool]] = []
            price_cell_refs: dict[tuple[int, int], int] = {}
            title_text = (
                ((fact or {}).get("title") or {}).get("value")
                or (doc.blocks[0].get("text", "") if doc.blocks else "")
            )
            for r in range(start_row, len(pgrid.rows)):
                grid_row = pgrid.rows[r]
                span_row = pgrid.raw_spans[r]
                role_kind = DOMTableGridParser.classify_row(
                    grid_row,
                    name_col=name_col,
                    expected_compact_headers=binding.compact_header,
                )
                if role_kind in (RowRole.SUBTOTAL, RowRole.FOOTNOTE, RowRole.HEADER):
                    continue
                if role_kind in (RowRole.STOP, RowRole.BANNER):
                    if valid_rows:
                        break
                    continue
                raw_name_cell = span_row[name_col] if name_col < len(span_row) else None
                if raw_name_cell is None or raw_name_cell.col != name_col:
                    continue
                # Full-row or merged status text spanning name column and price column must never become a bidder.
                if (
                    price_col is not None
                    and price_col != name_col
                    and price_col < len(span_row)
                    and span_row[price_col] is not None
                    and (span_row[price_col].row, span_row[price_col].col) == (raw_name_cell.row, raw_name_cell.col)
                ):
                    continue
                lot_cell = span_row[lot_col] if (lot_col is not None and lot_col < len(span_row)) else None
                row_role = None
                if role_col is not None and role_col < len(span_row) and (rc := span_row[role_col]) is not None:
                    rt = rc.text.strip()
                    if any(k in rt for k in ("牵头", "主办", "主标")):
                        row_role = "lead"
                    elif "成员" in rt:
                        row_role = "member"
                if raw_name_cell.row != r:
                    allow_rowspan_winner = (
                        lot_col is not None
                        and lot_cell is not None
                        and lot_cell.row == r
                        and pgrid.raw_spans[raw_name_cell.row][lot_col] is not None
                        and _lot_key(lot_cell.text) != _lot_key(pgrid.raw_spans[raw_name_cell.row][lot_col].text)
                    )
                    if not allow_rowspan_winner:
                        continue
                org_spans = OrgCellSpec.extract_org_spans(raw_name_cell, max_bytes=MAX_ORG_NAME_BYTES)
                if not org_spans:
                    continue
                keys = LotKeyCellSpec.extract_lot_keys(lot_cell, fallback=(current_heading_lot or "1"))
                if not keys:
                    continue
                is_combined_lot_price = len(keys) > 1
                if is_combined_lot_price:
                    # Compound lot cells (e.g. "采购包1、2") cannot be bound unambiguously to each atomic lot;
                    # emit once under "all" rather than cloning every winner row onto every lot.
                    valid_rows.append((span_row, raw_name_cell, org_spans, "all", row_role, True))
                else:
                    valid_rows.append((span_row, raw_name_cell, org_spans, keys[0], row_role, False))
                if price_col is not None and price_col < len(span_row) and (p := span_row[price_col]) is not None and p.text.strip():
                    price_cell_refs[(p.row, p.col)] = price_cell_refs.get((p.row, p.col), 0) + 1

            explicit_consortium_lots: set[str] = {k for _, _, _, k, rr, _ in valid_rows if rr == "member"}
            lot_lead_result: dict[str, dict] = {}
            for row, raw_name_cell, org_spans, key, row_role, is_combined_lot_price in valid_rows:
                lot = lots.setdefault(key, {"lot_key": key})
                name_source_cell = None
                if lot_name_col is not None and lot_name_col < len(row):
                    name_source_cell = row[lot_name_col]
                elif lot_col is not None and re.sub(r"\s+", "", cur_header[lot_col]).endswith("名称") and lot_col < len(row):
                    name_source_cell = row[lot_col]
                if name_source_cell is not None:
                    lt = sanitize_lot_name(name_source_cell.text)
                    if lt and len(lt) >= 2 and not lt.isdigit() and not PLACEHOLDER_ORG.fullmatch(lt) and not is_footnote_or_junk_lot_key(lt):
                        lot.setdefault("name", ctx.text(name_source_cell))
                results = lot.setdefault("bid_results", [])
                if row_role == "member" and key in lot_lead_result:
                    self._append_consortium_members(ctx, lot_lead_result[key], org_spans)
                    continue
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
                if key in explicit_consortium_lots and row_role == "lead" and key not in lot_lead_result:
                    lot_lead_result[key] = first_res
                elif key in explicit_consortium_lots and row_role is None and key not in lot_lead_result:
                    lot_lead_result[key] = first_res
                if uscc_col is not None and uscc_col < len(row):
                    UsccCellSpec.attach_to_results(
                        ctx, row[uscc_col], created, header_compact=binding.compact_header[uscc_col]
                    )
                if len(org_spans) == 1:
                    if addr_col is not None and addr_col < len(row) and (a := row[addr_col]) and "address" not in first_res["bidder"]:
                        first_res["bidder"]["address"] = ctx.text(a)
                if item_col is not None and len(created) == 1 and name_col != item_col:
                    if (aitem := _extract_table_awarded_item_impl(
                        ctx, row, cur_header, item_col, brand_col, model_col, mfr_col, qty_col, unit_price_col, item_unit_col,
                        money_fn=self._money, total_price_col=total_price_col, header_spans=cur_header_spans,
                        extra_header_spans=cur_all_header_spans,
                        doc_for_tax=doc, table_block_idx=b["index"],
                    )) is not None:
                        if (
                            "total_price" not in aitem
                            and total_price_col is None
                            and price_col is not None
                            and price_col < len(row)
                            and (p_ai := row[price_col]) is not None
                            and p_ai.text.strip()
                            and price_cell_refs.get((p_ai.row, p_ai.col), 0) == 1
                            and not is_unit_rate_price(p_ai.text, header=cur_header[price_col])
                            and not is_combined_lot_price
                        ):
                            _eff_u_ai = (
                                row[unit_col].text.strip()
                                if (unit_col is not None and unit_col < len(row) and row[unit_col] is not None and row[unit_col].text.strip() in _STRICT_CNY_UNITS)
                                else (None if continuation else hdr_unit)
                            )
                            if (ai_money := self._money(ctx, p_ai, default_unit=_eff_u_ai)) is not None:
                                aitem["total_price"] = ai_money
                        if any(k in aitem for k in ("brand", "model", "spec", "manufacturer", "quantity", "unit_price", "total_price")):
                            aitems = first_res.setdefault("awarded_items", [])
                            if not any(_item_dedup_key(ai) == _item_dedup_key(aitem) for ai in aitems):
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
                    lot_name_str = (lot.get("name") or {}).get("value") or ""
                    item_cell_txt = row[item_col].text.strip() if (item_col is not None and item_col < len(row) and row[item_col] is not None) else ""
                    if price_cell_refs.get((p.row, p.col), 0) > 1 or is_combined_lot_price:
                        if (money := self._money(ctx, p, default_unit=eff_unit)) is not None:
                            is_unit = is_unit or is_reagent_sub_1k_unit_price(money, f"{title_text} {lot_name_str} {item_cell_txt}")
                            if fact is not None and "award_amount" not in fact and not is_unit:
                                fact["award_amount"] = money
                        non_rate_lots.add(key)
                    elif (money := self._money(ctx, p, default_unit=eff_unit)):
                        is_unit = is_unit or is_reagent_sub_1k_unit_price(money, f"{title_text} {lot_name_str} {item_cell_txt}")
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
        title_hint = (doc.blocks[0].get("text", "") if doc.blocks else "")
        for u, m in found:
            bidder_span = clean_org_span(u.span(m.start(1), m.end(1)))
            if bidder_span is None or not _within_org_bytes(bidder_span):
                continue
            result = self._result(ctx, key, "award", bidder_span, len(results))
            result.update(result_kind="contract_award", is_winner=True)
            price_span = u.span(m.start(3), m.end(3))
            if (money := self._money(ctx, price_span)) is not None:
                result["price"] = money
                is_unit = is_unit_rate_price(u.text, end_pos=m.end(3)) or is_reagent_sub_1k_unit_price(money, f"{title_hint} {u.text}")
                is_annual = bool(m.group(2)) or any(cue in u.text[max(0, m.start(3) - 8) : m.end(3) + 6] for cue in ("/年", "每年", "年度报价", "年费", "年度服务费"))
                kind_span = u.span(m.start(2), m.end(2)) if m.group(2) else price_span
                if is_annual:
                    result["price_kind"] = "annual_unit_sum"
                elif is_unit:
                    result["price_kind"] = "unit"
                else:
                    result["price_kind"] = "total"
                result["price_kind_prov"] = ctx.prov(kind_span, 0.95)
                unit_sum = unit_sum or is_annual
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
            "中标人名称", "中标供应商名称", "成交供应商名称", "中标单位名称", "中标企业名称",
            "中标人", "中标单位", "中标企业", "中标方", "成交方",
            "成交供应商", "成交人", "中标联合体", "联合体牵头人", "牵头单位",
        ]
        price_labels = [
            "中标（成交）金额", "中标(成交)金额", "中标（成交金额）", "中标(成交金额)", "中标金额", "成交金额",
            "中标报价", "成交报价", "中标总价", "成交总价", "中标总金额", "成交总金额",
            "签约合同价", "合同价", "中标价", "中标价格", "成交价",
        ]
        for raw_span in iter_labeled(doc, winner_labels, skip_horizontal_table_headers=True):
            if PENDING.search(raw_span.text):
                fact["result_details_pending"] = True
                warnings.append({"code": "RESULT_DETAILS_PENDING", "message": "中标人仅在附件中，不将附件提示当作组织"})
                mp_span, mp_unit = find_labeled_money(doc, price_labels, allow_next_block=True)
                if mp_span is not None and not is_unit_rate_price(mp_span.text, block_prefix=block_clause_prefix_before_span(doc, mp_span)) and "award_amount" not in fact:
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
                is_unit = is_unit_rate_price(p_span.text, block_prefix=block_clause_prefix_before_span(doc, p_span))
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
            pgrid = DOMTableGridParser.parse_block(doc, b["index"])
            if looks_like_horizontal_award_table(pgrid):
                continue
            grid = pgrid.raw_spans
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
                                org_spans = OrgCellSpec.extract_org_spans(val, max_bytes=MAX_ORG_NAME_BYTES)
                                if org_spans:
                                    lot = lots.setdefault(current_lot, {"lot_key": current_lot})
                                    results = lot.setdefault("bid_results", [])
                                    if "成员" in sub_label and pending_result is not None:
                                        self._append_consortium_members(ctx, pending_result, org_spans)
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
                        if val is not None and val.text.strip() and not is_footnote_or_junk_lot_key(val.text):
                            current_lot = _lot_key(val.text)
                            pending_result = None
                        continue
                    if _KV_CONSORTIUM_MEMBER_RE.fullmatch(label) and pending_result is not None:
                        val = _next_row_value(row, c, cell)
                        if val is not None:
                            mem_spans = OrgCellSpec.extract_org_spans(val, max_bytes=MAX_ORG_NAME_BYTES)
                            if mem_spans:
                                self._append_consortium_members(ctx, pending_result, mem_spans)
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
                        title_hint = ((fact or {}).get("title") or {}).get("value") or (doc.blocks[0].get("text", "") if doc.blocks else "")
                        is_unit = is_unit_rate_price(val_text, header=clean_header)
                        if (money := self._money(ctx, val, default_unit=unit)) is not None:
                            is_unit = is_unit or is_reagent_sub_1k_unit_price(money, f"{title_hint} {label} {val_text}")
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




    def _voided(self, doc, ctx, lots) -> None:
        """“第N包/分包N/标段N……废标/流标”：仅该标包标记为 voided，不传播到其他标包。"""
        for u in doc.units():
            for m in VOIDED.finditer(u.text):
                raw_tok = m.group(1) or m.group(2)
                if not raw_tok:
                    continue
                key = _lot_key(raw_tok)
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
                {
                    **lot_obj,
                    "bid_results": self._fold_same_rank_candidate_consortiums(
                        self._dedupe_lot_bid_results(lot_obj["bid_results"])
                    ),
                }
                for lot_obj in lots_map.values()
                if lot_obj["bid_results"]
            ]
        if (row_lots := self._candidate_row_tables(doc, ctx)):
            return row_lots
        if (kv_lots := self._candidate_kv_tables(doc, ctx)):
            return kv_lots
        return self._candidate_paragraphs(doc, ctx)

    def _candidate_row_tables(self, doc: Document, ctx: ExtractionContext) -> list[dict]:
        """标准行表头候选人表：通过 DOMTableGridParser + CandidateTableColumnStrategy 解析并过滤合计/脚注/重复表头。"""
        lots_map: dict[str, dict] = {}
        completed_table_lots: set[str] = set()
        rank_by_lot: dict[str, int] = {}
        current_lot = "1"
        for b in doc.blocks:
            if b["kind"] != "table":
                current_lot = self._scan_block_lot_heading(b, current_lot)
                continue
            if _preceding_block_matches_skip_banner(doc, b["index"]):
                continue
            pgrid = DOMTableGridParser.parse_block(doc, b["index"])
            if len(pgrid.rows) < 2:
                continue
            table_lot = current_lot
            unique_row0 = {c.text.strip() for c in pgrid.rows[0] if c is not None and c.text.strip()}
            if len(unique_row0) == 1:
                row0_txt = next(iter(unique_row0))
                if (lh := _match_lot_heading(row0_txt)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                    table_lot = lh[0]
            binding = CandidateTableColumnStrategy.bind(pgrid, default_lot=table_lot)
            if binding is None:
                continue
            name_col = binding.name_col
            lot_col, lot_name_col = binding.lot_col, binding.lot_name_col
            rank_col, price_col, uscc_col = binding.rank_col, binding.price_col, binding.uscc_col
            unit = binding.unit
            row_current_lot = binding.table_lot
            table_has_results = False
            skip_lots_in_table: set[str] = set()
            if completed_table_lots:
                prescan_names: dict[str, set[str]] = {}
                prescan_ranks: dict[str, list[int]] = {}
                pre_lot = row_current_lot
                for r in range(binding.data_start_row, len(pgrid.rows)):
                    grid_row = pgrid.rows[r]
                    row = pgrid.raw_spans[r]
                    role_kind = DOMTableGridParser.classify_row(
                        grid_row,
                        name_col=name_col,
                        expected_compact_headers=binding.compact_header,
                    )
                    if role_kind == RowRole.BANNER:
                        banner_txt = next((c.text.strip() for c in grid_row if c is not None and c.text.strip()), "")
                        if (lh := _match_lot_heading(banner_txt)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                            pre_lot = lh[0]
                            continue
                        if prescan_names:
                            break
                        continue
                    if role_kind in (RowRole.SUBTOTAL, RowRole.FOOTNOTE, RowRole.HEADER):
                        continue
                    if role_kind == RowRole.STOP:
                        if prescan_names or DOMTableGridParser.is_single_merged_banner(grid_row):
                            break
                        continue
                    if _is_non_candidate_table_header([c.compact if c else "" for c in grid_row]):
                        if prescan_names:
                            break
                        continue
                    raw_cell = row[name_col] if name_col < len(row) else None
                    if raw_cell is None or raw_cell.row != r or raw_cell.col != name_col:
                        continue
                    lot_cell = row[lot_col] if (lot_col is not None and lot_col < len(row)) else None
                    pre_lk = LotKeyCellSpec.extract_lot_key(lot_cell, fallback=pre_lot)
                    if pre_lk is None or is_footnote_or_junk_lot_key(pre_lk) or pre_lk not in completed_table_lots:
                        continue
                    org_spans = OrgCellSpec.extract_org_spans(
                        raw_cell,
                        max_bytes=MAX_ORG_NAME_BYTES,
                        reject_header_fn=_is_candidate_name_header,
                    )
                    if not org_spans:
                        continue
                    for sp in org_spans:
                        nm = re.sub(r"[\s()（）]+", "", (clean_org_name(sp.text) or sp.text))
                        if nm:
                            prescan_names.setdefault(pre_lk, set()).add(nm)
                    rk = len(prescan_ranks.get(pre_lk, ())) + 1
                    if rank_col is not None and rank_col < len(row) and row[rank_col] is not None and row[rank_col].row == r:
                        raw_pr = (
                            row[rank_col].text.replace("第", "")
                            .replace("名", "")
                            .replace("中标", "")
                            .replace("成交", "")
                            .replace("候选人", "")
                            .strip()
                        )
                        rk = _parse_rank(raw_pr, rk)
                    prescan_ranks.setdefault(pre_lk, []).append(rk)
                for pre_lk, new_names in prescan_names.items():
                    if pre_lk in lots_map and new_names:
                        existing_brs = lots_map[pre_lk]["bid_results"]
                        prev_names = {
                            re.sub(
                                r"[\s()（）]+",
                                "",
                                (clean_org_name((br.get("bidder") or {}).get("name_raw")) or (br.get("bidder") or {}).get("name_raw") or ""),
                            )
                            for br in existing_brs
                            if isinstance(br, dict)
                        } - {""}
                        max_prev_rank = max((int(br.get("rank") or 0) for br in existing_brs if isinstance(br, dict)), default=0)
                        min_new_rank = min(prescan_ranks.get(pre_lk) or [999999])
                        if not (prev_names & new_names) and min_new_rank <= max_prev_rank:
                            skip_lots_in_table.add(pre_lk)

            table_touched_lots: set[str] = set()
            for r in range(binding.data_start_row, len(pgrid.rows)):
                grid_row = pgrid.rows[r]
                row = pgrid.raw_spans[r]
                role_kind = DOMTableGridParser.classify_row(
                    grid_row,
                    name_col=name_col,
                    expected_compact_headers=binding.compact_header,
                )
                if role_kind == RowRole.BANNER:
                    banner_txt = next((c.text.strip() for c in grid_row if c is not None and c.text.strip()), "")
                    if (lh := _match_lot_heading(banner_txt)) is not None and not is_footnote_or_junk_lot_key(lh[0]):
                        row_current_lot = lh[0]
                        continue
                    if table_has_results:
                        break
                    continue
                if role_kind in (RowRole.SUBTOTAL, RowRole.FOOTNOTE, RowRole.HEADER):
                    continue
                if role_kind == RowRole.STOP:
                    if table_has_results or DOMTableGridParser.is_single_merged_banner(grid_row):
                        break
                    continue
                if _is_non_candidate_table_header([c.compact if c else "" for c in grid_row]):
                    if table_has_results:
                        break
                    continue
                if rank_col is not None and rank_col < len(row) and (rcell := row[rank_col]) is not None and rcell.row == r:
                    raw_r_orig = re.sub(r"\s+", "", rcell.text)
                    raw_r_clean = (
                        rcell.text.replace("第", "")
                        .replace("名", "")
                        .replace("中标", "")
                        .replace("成交", "")
                        .replace("候选人", "")
                        .strip()
                    )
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
                lot_cell = row[lot_col] if (lot_col is not None and lot_col < len(row)) else None
                row_lkey = LotKeyCellSpec.extract_lot_key(lot_cell, fallback=row_current_lot)
                if row_lkey is None or is_footnote_or_junk_lot_key(row_lkey) or row_lkey in skip_lots_in_table:
                    continue
                org_spans = OrgCellSpec.extract_org_spans(
                    raw_cell,
                    max_bytes=MAX_ORG_NAME_BYTES,
                    reject_header_fn=_is_candidate_name_header,
                )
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
                if rank_col is not None and row[rank_col] is not None and row[rank_col].row == r:
                    raw_r = (
                        row[rank_col].text.replace("第", "")
                        .replace("名", "")
                        .replace("中标", "")
                        .replace("成交", "")
                        .replace("候选人", "")
                        .strip()
                    )
                    rank = _parse_rank(raw_r, rank)
                lot_results = lot_obj["bid_results"]
                created = self._append_cell_org_results(
                    ctx, row_lkey, "candidate", lot_results, org_spans, raw_cell.text,
                    rank=rank, force_consortium=True,
                )
                first_res = created[0]
                if uscc_col is not None and uscc_col < len(row):
                    UsccCellSpec.attach_to_results(
                        ctx, row[uscc_col], created, header_compact=binding.compact_header[uscc_col]
                    )
                if price_col is not None and (p := row[price_col]) is not None:
                    self._attach_candidate_price(ctx, first_res, p, default_unit=unit, header=binding.header[price_col])
                table_has_results = True
                table_touched_lots.add(row_lkey)
            completed_table_lots.update(table_touched_lots)
        return [
            {
                **lot_obj,
                "bid_results": self._fold_same_rank_candidate_consortiums(
                    self._dedupe_lot_bid_results(lot_obj["bid_results"])
                ),
            }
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
                        if res is not None and (pm := re.search(r"(?:投标报价|响应报价|投标价格|报价)\s*[：:]\s*(?:人民币)?\s*(?<![0-9.])([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                            p_sp = unit.span(offset_base + pm.start(1), offset_base + pm.end(1))
                            self._attach_candidate_price(ctx, res, p_sp, header=line)

        return [
            {**lot_obj, "bid_results": self._fold_same_rank_candidate_consortiums(lot_obj["bid_results"])}
            for lot_obj in lots_map.values()
            if lot_obj["bid_results"]
        ]


def label_text(span: Span | None) -> str:
    return span.text if span else ""
