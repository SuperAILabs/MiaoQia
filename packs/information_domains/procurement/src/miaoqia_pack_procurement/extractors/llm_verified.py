"""采购公告混合提取（Extract-then-Verify）：模型提出原文引用候选，确定性规则逐字核验并登记证据。

本模块不包含任何网络或模型客户端依赖，只接收结构化候选字典（或可插拔 proposer 回调），
严格遵守“先提取、后逐字核验、核验失败即省略并告警”的证据不变式：
  - 所有字段必须经 miaoqia.sdk.verify_quote_span 精确命中规范化文档原文；
  - 无法逐字定位的候选字段一律省略并产出 UNVERIFIED_MODEL_QUOTE 告警，绝不写入 ctx.evidence；
  - 仅在事实满足 notice.schema.json 必填约束时才产出事实并合入 ctx.evidence，杜绝孤儿证据；
  - 所有金额经 ctx.money(..., method="model") 确定性解析，拒绝百分比/费率与不可解析文本（UNVERIFIED_MODEL_MONEY）；
  - 组织名自动剥离模型偶发携带的标签前缀（如“采购人：”“招标人：”）后再做原文逐字定位；
  - USCC 须同时通过逐字定位与 18 位格式校验，附带 method="model" 的 uscc_prov；
  - “详见附件”绝不在任何组织槽位生成组织实体，结果槽位转为 result_details_pending + RESULT_DETAILS_PENDING；
  - candidate 阶段永不标记 is_winner=True，framework_shortlist 永不标记 is_winner=True；
  - subject_categories 必须命中 18 类白名单编码，且证据定位必须严格落于已核验标题（/title/value）区间内。
"""
from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from miaoqia.sdk import (
    Document,
    ExtractionContext,
    ExtractionResult,
    find_buyer_region_span,
    find_region_span,
    find_source_area_region_span,
    find_title_region_span,
    verify_quote_span,
    verify_quote_span_lenient,
)
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE, is_footnote_or_junk_lot_key
from miaoqia.sdk.validation import evidence_links
from miaoqia.sdk.zh import UNITS as MONEY_UNITS, parse_money

from miaoqia.sdk import canon as _canon

from ._common import (
    MAX_ORG_NAME_BYTES,
    SUBJECT_CATEGORY_SCHEME,
    SUBJECT_CATEGORY_SCHEME_VERSION,
    UNIT_RATE_INLINE_RE,
    UNIT_RATE_SUFFIX_RE,
    UNIT_RATE_PREFIX_RE,
    _HEADER_CODE_NOISE_RE,
    has_strong_body_termination,
    is_bare_generic_org_suffix,
    is_blocked_medical_title,
    is_blocked_security_or_it_title,
    is_junk_org_name,
    normalize_procurement_category,
    resolve_fallback_location,
    sanitize_lot_name,
)
from miaoqia.sdk.canon import (
    classify_title_subject_categories as _classify_title_subject_categories,
    is_blocked_it_software_title as _is_blocked_it_software_title,
    is_blocked_medical_consumables_title as _is_blocked_medical_consumables_title,
    is_blocked_office_supplies_title as _is_blocked_office_supplies_title,
    is_blocked_security_weak_current_title as _is_blocked_security_weak_current_title,
    is_disqualification_reason_text as _is_disqualification_reason_text,
)

SUPPORTED_NOTICE_TYPES = (
    "tender",
    "award",
    "candidate",
    "contract",
    "intent",
    "plan",
    "amendment",
    "clarification",
    "termination",
    "failure",
    "acceptance",
    "price_limit",
    "supplier_enrollment",
    "inquiry",
    "consultation",
    "negotiation",
    "single_source",
    "framework",
    "prequalification",
)
VALID_RESULT_KINDS = ("contract_award", "framework_shortlist")
VALID_PRICE_KINDS = ("total", "unit", "annual_unit_sum", "estimated_total")
VALID_PROCUREMENT_CATEGORIES = ("goods", "works", "services")
VALID_TRADING_SYSTEMS = ("government_procurement", "construction_bidding", "soe_procurement")
VALID_METHODS = (
    "open_tender",
    "invited_tender",
    "negotiation",
    "consultation",
    "inquiry",
    "single_source",
    "framework",
    "comparison",
    "direct",
    "e_mall",
    "selection",
    "other",
)
VALID_EVALUATION_METHODS = ("lowest_price", "comprehensive_scoring", "other")
VALID_REQUIREMENT_KINDS = (
    "qualification",
    "performance",
    "personnel",
    "financial",
    "quality",
    "credit",
    "authorization",
    "consortium",
    "technical",
    "other",
)
VALID_CONTACT_ROLES = ("buyer", "agency", "other", "project_owner", "technical_support", "supervisor")
VALID_DEADLINE_TYPES = (
    "registration_end",
    "doc_obtain_end",
    "clarification_end",
    "bid_submission",
    "bid_opening",
    "publicity_end",
    "registration_start",
    "doc_obtain_start",
    "bid_bond_end",
    "site_visit",
    "clarification_meeting",
)
VALID_CONDITION_FIELDS = (
    "scope",
    "delivery_period",
    "delivery_location",
    "payment_terms",
    "document_access",
    "submission_place",
    "opening_place",
    "consortium_terms",
    "sme_policy",
    "imported_products",
    "agent_participation",
    "contract_pricing",
    "planned_publication",
)

SUBJECT_CATEGORY_CODES = tuple(
    spec["code"] for spec in _canon.load_bundle()["taxonomy"]["subject_categories"]["specs"]
)
USCC_RE = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$")
POSITIVE_DECIMAL_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
PENDING_RE = re.compile(r"详见(?:PDF|pdf)?附件|见(?:PDF|pdf)?附件")
ORG_LABEL_PREFIX_RE = re.compile(
    r"^(?:采购人|采购单位|招标人|招标单位|发包人|招标代理机构|采购代理机构|代理机构|中标人|中标供应商|成交供应商|供应商|建设单位|项目业主|需求单位)\s*[：:]\s*"
)

_MERGEABLE_SCALAR_FIELDS = (
    "project_code",
    "notice_code",
    "approval_code",
    "funding_source",
    "budget",
    "max_price",
    "published_at",
    "location",
    "procurement_category",
    "trading_system",
    "method",
)
_MERGEABLE_ORG_FIELDS = ("buyer", "agency", "project_owner", "single_source_supplier")
_MERGEABLE_LOT_FIELDS = (
    "name",
    "procurement_category",
    "budget",
    "max_price",
    "bid_bond",
    "document_fee",
    "evaluation_method",
    "consortium_allowed",
    "authorization_required",
    "deadlines",
    "items",
    "requirements",
    "conditions",
)


def _validate_confidence(value: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or math.isnan(value)
        or not (0.0 <= value <= 1.0)
    ):
        raise ValueError(f"default_confidence must be a finite number in [0, 1], got {value!r}")
    return float(value)


def _scratch_ctx(ctx: ExtractionContext) -> ExtractionContext:
    return ExtractionContext(
        doc=ctx.doc,
        extractor=ctx.extractor,
        region_resolver=ctx.region_resolver,
    )


def _hint_block(mapping: dict, key: str) -> int | None:
    for candidate_key in (f"{key}_hint_block", f"{key}_block", "hint_block"):
        val = mapping.get(candidate_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _unwrap_quote(raw: object, fallback_hint: int | None = None) -> tuple[str | None, int | None]:
    if raw is None:
        return None, fallback_hint
    if isinstance(raw, str):
        return (raw if raw.strip() else None), fallback_hint
    if isinstance(raw, dict):
        q = raw.get("quote")
        hb = raw.get("hint_block")
        hint = hb if isinstance(hb, int) and not isinstance(hb, bool) and hb >= 0 else fallback_hint
        return (q if isinstance(q, str) and q.strip() else ""), hint
    return "", fallback_hint


def _warn(warnings: list[dict], code: str, field_path: str, message: str) -> None:
    warnings.append({"code": code, "field_path": field_path, "message": message})


def _verify_text(
    doc: Document,
    ctx: ExtractionContext,
    raw: object,
    hint_block: int | None,
    field_path: str,
    confidence: float,
    warnings: list[dict],
) -> dict | None:
    quote, hb = _unwrap_quote(raw, hint_block)
    if quote is None:
        return None
    span = verify_quote_span(doc, quote, hint_block=hb)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选文本未在原文逐字命中：{quote!r}")
        return None
    return ctx.text(span, confidence=confidence, method="model")


def _span_followed_by_unit_price(doc: Document, span) -> bool:
    if getattr(span, "block_end", None) is not None:
        return False
    stripped = span.text.strip()
    if UNIT_RATE_INLINE_RE.search(stripped) or UNIT_RATE_SUFFIX_RE.search(stripped):
        return True
    block = doc.blocks[span.block] if 0 <= span.block < len(doc.blocks) else None
    if not isinstance(block, dict):
        return False
    text = block.get("text")
    if not isinstance(text, str) and block.get("kind") == "table":
        row, col = getattr(span, "row", None), getattr(span, "col", None)
        rows = block.get("rows") or []
        if row is not None and col is not None and 0 <= row < len(rows) and 0 <= col < len(rows[row]):
            text = rows[row][col].get("text")
    if not isinstance(text, str):
        return False
    tail = text[span.char_end : span.char_end + 16]
    return bool(UNIT_RATE_SUFFIX_RE.match(tail))


_BARE_NUMBER_RE = re.compile(r"^\s*[0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*$")
_FORWARD_DEADLINE_TYPES = frozenset({
    "registration_end",
    "doc_obtain_end",
    "clarification_end",
    "bid_submission",
    "bid_opening",
    "bid_bond_end",
    "site_visit",
    "clarification_meeting",
})


def _is_junk_org_placeholder(name: object) -> bool:
    return is_junk_org_name(name)


def _parse_iso_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


_FOREIGN_CURRENCY_RE = re.compile(
    r"美元|欧元|日元|英镑|港元|港币|澳元|加元|韩元|新台币|瑞郎|卢布"
    r"|\b(?:USD|EUR|JPY|GBP|HKD|AUD|CAD|KRW|CHF|SGD)\b",
    re.I,
)
_HEADER_UNIT_RE = re.compile(
    r"[（(]\s*(?:人民币\s*)?(亿元|万元|(?<![万亿])元)\s*[)）]"
    r"|(?:单位|计价|货币|币种)\s*[：:]\s*(?:人民币\s*)?(亿元|万元|(?<![万亿])元)"
    r"|(?:金额|总价|预算|限价|单价|报价|保证金|工本费)\s*(?:[（(]\s*人民币\s*[)）])?\s*(亿元|万元|(?<![万亿])元)(?:\s*$|[)）\s：:])"
)
_NON_MONEY_COL_HEADER_RE = re.compile(
    r"^(?:序号|编号|数量|单位|品目|品目名称|品目编码|规格|型号|品牌|名称|备注|比例|占比|税率|折扣|费率|工期|交货期)$"
)


def _extract_header_money_unit(text: str) -> str | None:
    if _FOREIGN_CURRENCY_RE.search(text):
        return None
    m = _HEADER_UNIT_RE.search(text)
    if not m:
        return None
    return m.group(1) or m.group(2) or m.group(3)


def _infer_table_money_unit(doc: Document, span) -> str | None:
    """When a cell quotes a bare decimal in a table, infer CNY currency unit strictly from unambiguous headers."""
    stripped = (span.text or "").strip()
    if not _BARE_NUMBER_RE.fullmatch(stripped):
        return None
    block_idx = getattr(span, "block", None)
    row_idx = getattr(span, "row", None)
    col_idx = getattr(span, "col", None)
    if block_idx is None or row_idx is None or col_idx is None:
        return None
    if not (0 <= block_idx < len(doc.blocks)):
        return None
    block = doc.blocks[block_idx]
    if not isinstance(block, dict) or block.get("kind") != "table":
        return None
    rows = block.get("rows") or []
    if not (0 <= row_idx < len(rows)):
        return None

    def _unit_at(r_i: int, c_i: int) -> str | None:
        has_non_money_col_header = False
        for r in range(r_i - 1, max(-1, r_i - 5), -1):
            row_cells = rows[r]
            if 0 <= c_i < len(row_cells):
                t = row_cells[c_i].get("text")
                if isinstance(t, str) and t.strip():
                    clean_h = t.strip()
                    if _FOREIGN_CURRENCY_RE.search(clean_h):
                        return None
                    if (u := _extract_header_money_unit(clean_h)) is not None:
                        return u
                    if _NON_MONEY_COL_HEADER_RE.search(re.sub(r"\s+", "", clean_h)):
                        has_non_money_col_header = True
        if has_non_money_col_header:
            return None
        for c in range(c_i - 1, max(-1, c_i - 3), -1):
            if 0 <= c < len(rows[r_i]):
                t = rows[r_i][c].get("text")
                if not isinstance(t, str):
                    continue
                clean_l = t.strip()
                if not clean_l or len(clean_l) > 32 or re.search(r"\d", clean_l):
                    continue
                if _FOREIGN_CURRENCY_RE.search(clean_l):
                    return None
                if (u := _extract_header_money_unit(clean_l)) is not None:
                    return u
        return None

    direct = _unit_at(row_idx, col_idx)
    if direct is not None:
        return direct

    # When identical bare numbers appear in adjacent table columns (e.g., 最高限价 | 合计预算总价（元）),
    # verify_quote_span selects the first cell; accept an unambiguous header unit from matching cells.
    matched_units: set[str] = set()
    for r_i, row_cells in enumerate(rows):
        for c_i, cell in enumerate(row_cells):
            if isinstance(cell, dict) and (cell.get("text") or "").strip() == stripped:
                u = _unit_at(r_i, c_i)
                if u is not None:
                    matched_units.add(u)
    return next(iter(matched_units)) if len(matched_units) == 1 else None


_TOTAL_INVESTMENT_CONTEXT_RE = re.compile(
    r"(?:项目总投资|工程总投资|计划总投资|批复总投资|估算总投资|概算总投资|投资总额|总投资)"
)
_SELF_BUDGET_CONTEXT_RE = re.compile(
    r"(?:本次招标|本标段|本项目采购|合同估算价|最高限价|招标控制价|预算金额|采购预算|招标预算)"
)
_AGENCY_FEE_CONTEXT_RE = re.compile(
    r"(?:代理服务收费|代理服务费|招标代理费|采购代理费|服务收费|收费金额|保证金|工本费|标书费|文件售价)"
)
_AWARD_MONEY_CONTEXT_RE = re.compile(
    r"(?:中标金额|成交金额|中标价|成交价|中标（成交）金额|中标\(成交\)金额|合同金额|中标总价)"
)
_SUB_SERVICE_BUDGET_TITLE_RE = re.compile(r"监理|设计|勘察|造价|咨询|检测|代理|跟踪审计|技术服务|环境保护|环评|评估|审查|图审|可研|测绘")


def _span_prefix_text(doc: Document, span) -> str:
    block = doc.blocks[span.block] if 0 <= span.block < len(doc.blocks) else None
    if not isinstance(block, dict):
        return ""
    if block.get("kind") == "table":
        row, col = getattr(span, "row", None), getattr(span, "col", None)
        rows = block.get("rows") or []
        parts: list[str] = []
        if row is not None and col is not None and 0 <= row < len(rows):
            for c in range(max(0, col - 2), col):
                t = rows[row][c].get("text")
                if isinstance(t, str):
                    parts.append(t.strip())
            if 0 <= col < len(rows[row]):
                cell_t = rows[row][col].get("text")
                if isinstance(cell_t, str):
                    parts.append(cell_t[max(0, span.char_start - 32) : span.char_start])
        return " ".join(parts)
    text = block.get("text")
    if not isinstance(text, str):
        return ""
    return text[max(0, span.char_start - 32) : span.char_start]


def _span_is_parent_total_investment(doc: Document, span) -> bool:
    prefix = _span_prefix_text(doc, span)
    return bool(_TOTAL_INVESTMENT_CONTEXT_RE.search(prefix) and not _SELF_BUDGET_CONTEXT_RE.search(prefix))


def _locator_is_agency_fee_context(doc: Document, locator: object, quote_text: str) -> bool:
    if not isinstance(locator, dict):
        return False
    block_idx = locator.get("block")
    if not isinstance(block_idx, int) or not 0 <= block_idx < len(doc.blocks):
        return False
    block = doc.blocks[block_idx]
    if not isinstance(block, dict):
        return False
    prefix = ""
    if block.get("kind") == "table":
        row, col, cstart = locator.get("row"), locator.get("col"), locator.get("char_start")
        rows = block.get("rows") or []
        if isinstance(row, int) and isinstance(col, int) and 0 <= row < len(rows) and isinstance(cstart, int):
            parts = []
            for prev_c in range(col):
                cell = rows[row][prev_c] if prev_c < len(rows[row]) else None
                if isinstance(cell, dict) and isinstance(cell.get("text"), str):
                    parts.append(cell["text"])
            if 0 <= col < len(rows[row]) and isinstance(rows[row][col], dict):
                ct = rows[row][col].get("text")
                if isinstance(ct, str):
                    parts.append(ct[max(0, cstart - 32) : cstart])
            prefix = " ".join(parts)
    else:
        cstart = locator.get("char_start")
        text = block.get("text")
        if isinstance(text, str) and isinstance(cstart, int):
            prefix = text[max(0, cstart - 32) : cstart]
    try:
        span_text = doc.quote(locator) or ""
    except Exception:
        span_text = ""
    combined = f"{prefix} {span_text} {quote_text}".strip()
    if _AGENCY_FEE_CONTEXT_RE.search(combined) and not _AWARD_MONEY_CONTEXT_RE.search(combined):
        return True
    if block_idx > 0 and not _AWARD_MONEY_CONTEXT_RE.search(combined):
        prev_block = doc.blocks[block_idx - 1]
        if isinstance(prev_block, dict) and prev_block.get("kind") != "table":
            prev_text = str(prev_block.get("text") or "")
            if _AGENCY_FEE_CONTEXT_RE.search(prev_text) and not _AWARD_MONEY_CONTEXT_RE.search(prev_text):
                return True
    return False


def _span_is_agency_fee_context(doc: Document, span) -> bool:
    locator = {"block": getattr(span, "block", None), "char_start": getattr(span, "char_start", None)}
    if (row := getattr(span, "row", None)) is not None:
        locator["row"] = row
    if (col := getattr(span, "col", None)) is not None:
        locator["col"] = col
    return _locator_is_agency_fee_context(doc, locator, span.text)


def _span_followed_by_rate_marker(doc: Document, span) -> bool:
    if getattr(span, "block_end", None) is not None:
        return False
    block = doc.blocks[span.block] if 0 <= span.block < len(doc.blocks) else None
    if not isinstance(block, dict):
        return False
    text = block.get("text")
    if not isinstance(text, str) and block.get("kind") == "table":
        row, col = getattr(span, "row", None), getattr(span, "col", None)
        rows = block.get("rows") or []
        if row is not None and col is not None and 0 <= row < len(rows) and 0 <= col < len(rows[row]):
            text = rows[row][col].get("text")
    if not isinstance(text, str):
        return False
    tail = text[span.char_end : span.char_end + 4].lstrip()
    if tail and tail[0] in ("%", "％", "‰", "折"):
        return True
    if not any(u in span.text for u in ("元", "万元", "亿元", "￥", "¥")):
        prefix = _span_prefix_text(doc, span)
        if _RATE_SCORE_CONTEXT_RE.search(prefix):
            return True
        if block.get("kind") == "table":
            row, col = getattr(span, "row", None), getattr(span, "col", None)
            rows = block.get("rows") or []
            if row is not None and col is not None and 0 <= row < len(rows):
                for r in range(row - 1, max(-1, row - 4), -1):
                    if 0 <= col < len(rows[r]):
                        ht = (rows[r][col].get("text") or "").strip()
                        if ht and _RATE_SCORE_CONTEXT_RE.search(ht) and not any(u in ht for u in ("元", "万元", "亿元")):
                            return True
    return False


_RATE_SCORE_CONTEXT_RE = re.compile(
    r"费率|下浮|折扣|优惠率|让利率|报价率|取费率|收费率|得分|评标得分|评审得分|系数|比率"
)
_NON_IT_PRIMARY_TITLE_CATS = frozenset({
    "medical_equipment",
    "medical_consumables",
    "consulting_design",
    "financial_legal_admin",
    "industrial_equipment",
    "education_research",
    "electrical_power",
    "transport_logistics",
    "construction_engineering",
    "municipal_infrastructure",
    "water_conservancy_agriculture",
    "environmental_protection",
    "office_supplies",
    "food_catering",
    "vehicles_fuel",
    "building_materials",
    "property_service",
})
_NON_ELIGIBILITY_NOTICE_TYPES = frozenset({
    "award", "candidate", "contract", "acceptance", "termination", "failure",
})
_STRICT_NON_ELIGIBILITY_NOTICE_TYPES = frozenset({
    "candidate", "contract", "acceptance", "termination", "failure",
})
_LLM_LOT_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_LLM_LOT_KEY_STRIP_RE = re.compile(
    r"^(?:第\s*)?([一二三四五六七八九十]+|[0-9]+|[A-Za-z])(?:\s*(?:标段|标包|分包|包件|标项|包))?$"
    r"|^(?:标段|标包|分包|包件|标项|包)\s*(?:[（(]([一二三四五六七八九十]+|[0-9]+|[A-Za-z])[）)]|([一二三四五六七八九十]+|[0-9]+|[A-Za-z]))$"
)


def _canonicalize_llm_lot_key(raw: object, default: str) -> str:
    if raw is None:
        return default
    s = re.sub(r"\s+", "", str(raw)).rstrip("：:")
    if not s:
        return default
    stripped_unit = re.sub(r"(?:标段|标包|分包|包件|标项|包)+$", "", s)
    if stripped_unit and (am := ALPHANUM_LOT_CODE_RE.fullmatch(stripped_unit.upper() if stripped_unit.isascii() else stripped_unit)):
        return am.group(1)
    if (m := _LLM_LOT_KEY_STRIP_RE.fullmatch(s)):
        tok = next((g for g in m.groups() if g), s)
        if tok.isdigit():
            return str(int(tok))
        if tok in _LLM_LOT_CN_NUM:
            return str(_LLM_LOT_CN_NUM[tok])
        return tok.upper() if tok.isascii() else tok
    if s in _LLM_LOT_CN_NUM:
        return str(_LLM_LOT_CN_NUM[s])
    return s


_is_disqualification_reason = _is_disqualification_reason_text
_ELIG_CONSORTIUM_RULE_CUE_RE = re.compile(
    r"不得|须|应当|要求|不超过|协议|具备|资质|接受联合体|不接受|联合体投标"
)
_ELIG_ORG_ROSTER_RE = re.compile(
    r"(?:牵头人|联合体成员|成员单位|中标人|中标单位|中标供应商)[：:]"
    r"|(?:有限公司|有限责任公司|股份有限公司|研究院|设计院|研究所|事务所)"
)


def _is_winning_consortium_roster(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    return bool(_ELIG_ORG_ROSTER_RE.search(value) and not _ELIG_CONSORTIUM_RULE_CUE_RE.search(value))


def _body_cat_blocked_by_primary_title(code: str, source_field: str, title_text: str, quoted: str = "") -> bool:
    if source_field != "/body":
        return False
    if code not in ("it_software", "security_weak_current", "medical_equipment", "medical_consumables"):
        return False
    title_cats = set(_classify_title_subject_categories(title_text))
    if (
        ("配套采购" in title_text or "设备采购" in title_text)
        and (
            not (title_cats & _NON_IT_PRIMARY_TITLE_CATS)
            or (code == "medical_equipment" and not is_blocked_medical_title(title_text, quoted))
            or (code == "medical_consumables" and not _is_blocked_medical_consumables_title(title_text, quoted))
        )
    ):
        return False
    if not (title_cats & _NON_IT_PRIMARY_TITLE_CATS):
        return False
    return code not in title_cats


def _clean_awarded_items_brands(raw_items: object, *, is_medical: bool = False) -> list[dict]:
    if not isinstance(raw_items, list):
        return []
    out: list[dict] = []
    for ai in raw_items:
        if not isinstance(ai, dict):
            continue
        item_copy = copy.deepcopy(ai)
        b_obj = item_copy.get("brand")
        b_val = b_obj.get("value") if isinstance(b_obj, dict) else (b_obj if isinstance(b_obj, str) else "")
        if b_obj is not None and _canon.is_junk_brand(b_val, is_medical=is_medical):
            item_copy.pop("brand", None)
        out.append(item_copy)
    return out


def _fold_same_rank_candidate_consortiums_facts(bid_results: list[dict]) -> list[dict]:
    if len(bid_results) < 2:
        return bid_results
    by_rank: dict[int, list[int]] = {}
    for idx, br in enumerate(bid_results):
        r = br.get("rank")
        if isinstance(r, int) and not isinstance(r, bool) and r >= 1 and br.get("stage") == "candidate":
            by_rank.setdefault(r, []).append(idx)
    skip_indices: set[int] = set()
    for idxs in by_rank.values():
        if len(idxs) < 2:
            continue
        group = [bid_results[i] for i in idxs]
        if not (all("price" not in g for g in group) or any(g.get("consortium_members") for g in group)):
            continue
        prices = {
            (g.get("price") or {}).get("value")
            for g in group
            if isinstance(g.get("price"), dict) and (g.get("price") or {}).get("value") is not None
        }
        if len(prices) > 1:
            continue
        lead = bid_results[idxs[0]]
        lead_name = ((lead.get("bidder") or {}).get("name_raw") or "").strip()
        seen = {(_canon.clean_org_name(lead_name) or lead_name).lower()} if lead_name else set()
        members = list(lead.get("consortium_members") or ())
        for m in members:
            if isinstance(m, dict):
                mn = (m.get("name_raw") or "").strip()
                if mn:
                    seen.add((_canon.clean_org_name(mn) or mn).lower())
        for extra_idx in idxs[1:]:
            skip_indices.add(extra_idx)
            eb = bid_results[extra_idx].get("bidder")
            if isinstance(eb, dict):
                en = (eb.get("name_raw") or "").strip()
                ek = (_canon.clean_org_name(en) or en).lower()
                if en and ek not in seen:
                    seen.add(ek)
                    members.append(eb)
            for em in bid_results[extra_idx].get("consortium_members") or ():
                if isinstance(em, dict):
                    mn = (em.get("name_raw") or "").strip()
                    mk = (_canon.clean_org_name(mn) or mn).lower()
                    if mn and mk not in seen:
                        seen.add(mk)
                        members.append(em)
        if members:
            lead["consortium_members"] = members
    if not skip_indices:
        return bid_results
    return [br for idx, br in enumerate(bid_results) if idx not in skip_indices]


def _verify_money(
    doc: Document,
    ctx: ExtractionContext,
    raw: object,
    hint_block: int | None,
    field_path: str,
    confidence: float,
    warnings: list[dict],
    *,
    allow_unit_price: bool = True,
    unit_rate_flag: list[bool] | None = None,
    reject_total_investment: bool = False,
    reject_agency_fee: bool = False,
) -> dict | None:
    quote, hb = _unwrap_quote(raw, hint_block)
    if quote is None:
        return None
    span = verify_quote_span(doc, quote, hint_block=hb)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选金额未在原文逐字命中：{quote!r}")
        return None
    if "%" in span.text or "％" in span.text or _span_followed_by_rate_marker(doc, span):
        _warn(warnings, "UNVERIFIED_MODEL_MONEY", field_path, f"百分比或费率不可写入金额字段：{span.text!r}")
        return None
    is_unit = _span_followed_by_unit_price(doc, span)
    if unit_rate_flag is not None:
        unit_rate_flag.clear()
        unit_rate_flag.append(is_unit)
    if not allow_unit_price and is_unit:
        _warn(warnings, "UNVERIFIED_MODEL_UNIT_PRICE", field_path, f"单价不可写入总价字段：{span.text!r}")
        return None
    if reject_total_investment and _span_is_parent_total_investment(doc, span):
        _warn(warnings, "UNVERIFIED_MODEL_TOTAL_INVESTMENT", field_path, f"母项目总投资不可写入本次招标预算：{span.text!r}")
        return None
    if reject_agency_fee and _span_is_agency_fee_context(doc, span):
        _warn(warnings, "UNVERIFIED_MODEL_MONEY", field_path, f"代理服务费/收费金额不可写入中标成交金额：{span.text!r}")
        return None
    money_obj = ctx.money(span, confidence=confidence, method="model")
    if money_obj is None:
        table_unit = _infer_table_money_unit(doc, span)
        if table_unit is not None:
            money_obj = ctx.money(span, confidence=confidence, default_unit=table_unit, method="model")
    if money_obj is None:
        _warn(warnings, "UNVERIFIED_MODEL_MONEY", field_path, f"模型候选金额无法确定性解析：{span.text!r}")
        return None
    return money_obj


def _is_implausible_unit_max_price(max_price: dict, budget: dict | None) -> bool:
    if max_price.get("currency") != "CNY":
        return False
    try:
        mp_val = Decimal(str(max_price["value"]))
        if mp_val < Decimal("1000"):
            return True
        if isinstance(budget, dict) and budget.get("currency") == "CNY":
            b_val = Decimal(str(budget["value"]))
            if mp_val < Decimal("10000") and b_val >= Decimal("1000000"):
                return True
        return False
    except (InvalidOperation, KeyError, TypeError):
        return False


def _is_inflated_total_investment_budget(budget: dict | None, max_price: dict | None, title_val: str) -> bool:
    if not isinstance(budget, dict) or not isinstance(max_price, dict):
        return False
    if budget.get("currency") != "CNY" or max_price.get("currency") != "CNY":
        return False
    if not _SUB_SERVICE_BUDGET_TITLE_RE.search(title_val or ""):
        return False
    try:
        return Decimal(str(max_price["value"])) > 0 and Decimal(str(budget["value"])) > Decimal(str(max_price["value"])) * Decimal("20")
    except (InvalidOperation, KeyError, TypeError):
        return False


def _verify_instant(
    doc: Document,
    ctx: ExtractionContext,
    raw: object,
    hint_block: int | None,
    field_path: str,
    confidence: float,
    warnings: list[dict],
    *,
    pick_last: bool = False,
) -> dict | None:
    quote, hb = _unwrap_quote(raw, hint_block)
    if quote is None:
        return None
    span = verify_quote_span(doc, quote, hint_block=hb)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选时间未在原文逐字命中：{quote!r}")
        return None
    parsed = ctx.instant(span, confidence=confidence, method="model", pick_last=pick_last)
    if parsed is None:
        _warn(warnings, "UNVERIFIED_MODEL_DATE", field_path, f"模型候选时间无法确定性解析：{span.text!r}")
        return None
    return parsed


def _verify_org(
    doc: Document,
    ctx: ExtractionContext,
    raw_name: object,
    name_hint: int | None,
    raw_uscc: object,
    uscc_hint: int | None,
    field_path: str,
    confidence: float,
    warnings: list[dict],
) -> dict | None:
    quote, hb = _unwrap_quote(raw_name, name_hint)
    if quote is None:
        return None
    if PENDING_RE.search(quote):
        _warn(warnings, "RESULT_DETAILS_PENDING", field_path,
              f"组织字段标注为详见附件，未伪造组织实体：{quote!r}")
        return None
    # Strip accidental label prefix (e.g. "招标人：某公司") while still verifying verbatim in doc.
    stripped = ORG_LABEL_PREFIX_RE.sub("", quote).strip()
    span = verify_quote_span(doc, stripped, hint_block=hb) if stripped else None
    if span is None and stripped != quote:
        span = verify_quote_span(doc, quote, hint_block=hb)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选组织名未在原文逐字命中：{quote!r}")
        return None
    if len(span.text.strip().encode("utf-8")) > MAX_ORG_NAME_BYTES:
        _warn(
            warnings,
            "UNVERIFIED_MODEL_QUOTE",
            field_path,
            f"模型候选组织名超过最大字节长度（{MAX_ORG_NAME_BYTES}B），已忽略",
        )
        return None
    if _is_junk_org_placeholder(span.text):
        _warn(warnings, "UNVERIFIED_MODEL_ORG", field_path, f"模型候选组织名为表头或无效占位，已忽略：{span.text!r}")
        return None
    org_obj = ctx.org(span, confidence=confidence, method="model")
    if raw_uscc is not None:
        uscc_quote, u_hb = _unwrap_quote(raw_uscc, uscc_hint)
        if uscc_quote is not None:
            uscc_span = verify_quote_span(doc, uscc_quote, hint_block=u_hb)
            if uscc_span is None:
                _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"{field_path}/uscc",
                      f"模型候选统一社会信用代码未在原文逐字命中：{uscc_quote!r}")
            elif not USCC_RE.fullmatch(uscc_span.text):
                _warn(warnings, "UNVERIFIED_MODEL_USCC", f"{field_path}/uscc",
                      f"模型候选统一社会信用代码格式不合法：{uscc_span.text!r}")
            else:
                org_obj["uscc"] = uscc_span.text
                org_obj["uscc_prov"] = ctx.prov(uscc_span, confidence=confidence, method="model")
    return org_obj


def _locate_quote_in_title(
    doc: Document,
    quote: str,
    title_text: str,
    title_locator: dict | None,
):
    """在标题所在定位范围内严格定位子串，禁止外部 hint_block 越界指向正文块。"""
    rel = title_text.find(quote)
    if rel < 0:
        return None
    if isinstance(title_locator, dict) and isinstance(title_locator.get("block"), int):
        t_block = title_locator["block"]
        t_start = title_locator.get("char_start")
        t_end = title_locator.get("char_end")
        t_row = title_locator.get("row")
        t_col = title_locator.get("col")
        if isinstance(t_start, int) and isinstance(t_end, int):
            for unit in doc.units():
                if unit.block != t_block:
                    continue
                if t_row is not None and unit.row != t_row:
                    continue
                if t_col is not None and unit.col != t_col:
                    continue
                abs_start = t_start + rel
                abs_end = abs_start + len(quote)
                if abs_start >= t_start and abs_end <= t_end and abs_end <= len(unit.text):
                    span = unit.span(abs_start, abs_end)
                    if doc.quote(span.locator()) == quote:
                        return span
            return None
        span = verify_quote_span(doc, quote, hint_block=t_block)
        if span is not None and span.locator().get("block") == t_block:
            return span
        return None
    return verify_quote_span(doc, quote)


def _locator_within_title(locator: dict, title_locator: dict | None) -> bool:
    if not isinstance(title_locator, dict):
        return True
    if locator.get("block") != title_locator.get("block"):
        return False
    for key in ("row", "col"):
        if key in title_locator and locator.get(key) != title_locator.get(key):
            return False
    t_start = title_locator.get("char_start")
    t_end = title_locator.get("char_end")
    c_start = locator.get("char_start")
    c_end = locator.get("char_end")
    if isinstance(t_start, int) and isinstance(t_end, int):
        if not (isinstance(c_start, int) and isinstance(c_end, int)):
            return False
        if c_start < t_start or c_end > t_end:
            return False
    return True


def _verify_subject_categories(
    doc: Document,
    ctx: ExtractionContext,
    raw_categories: object,
    title_text: str | None,
    title_locator: dict | None,
    confidence: float,
    warnings: list[dict],
) -> list[dict]:
    """核验公告主题品类：优先定位在标题原文区间内，标题泛化时允许在正文采购标的/范围处逐字核验。"""
    if not isinstance(raw_categories, list):
        return []
    safe_title = title_text if isinstance(title_text, str) else ""
    verified: list[dict] = []
    seen_codes: set[str] = set()
    for idx, item in enumerate(raw_categories):
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        if not isinstance(code, str) or code not in SUBJECT_CATEGORY_CODES:
            _warn(warnings, "UNVERIFIED_MODEL_CATEGORY", f"/subject_categories/{idx}",
                  f"模型候选主题品类编码不在白名单内：{code!r}")
            continue
        if code in seen_codes:
            continue
        quote, hint_block = _unwrap_quote(item.get("evidence_quote"), _hint_block(item, "evidence"))
        if not quote or not quote.strip():
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"/subject_categories/{idx}",
                  "模型候选主题品类缺少原文依据")
            continue
        if code == "medical_equipment" and is_blocked_medical_title(safe_title, quote):
            _warn(warnings, "UNVERIFIED_MODEL_CATEGORY", f"/subject_categories/{idx}",
                  "纯药品/疫苗/动物防疫、工业科研非医用设备或医院基建后勤类公告不归类为 medical_equipment")
            continue
        if code == "medical_consumables" and _is_blocked_medical_consumables_title(safe_title, quote):
            _warn(warnings, "UNVERIFIED_MODEL_CATEGORY", f"/subject_categories/{idx}",
                  "SPD服务、工业水处理药剂、办公耗材或主设备配套耗材类公告不归类为 medical_consumables")
            continue
        if code == "it_software" and _is_blocked_it_software_title(safe_title, quote):
            _warn(warnings, "UNVERIFIED_MODEL_CATEGORY", f"/subject_categories/{idx}",
                  "纯保安/秩序维护/后勤/消防维保/5G信号覆盖或非IT主标类公告不归类为 it_software")
            continue
        if code == "security_weak_current" and _is_blocked_security_weak_current_title(safe_title, quote):
            _warn(warnings, "UNVERIFIED_MODEL_CATEGORY", f"/subject_categories/{idx}",
                  "网络安全/纯软件云平台/消防灭火/警用枪弹装备或纯保安类公告不归类为物理安防弱电 security_weak_current")
            continue
        if code == "office_supplies" and _is_blocked_office_supplies_title(safe_title, quote):
            _warn(warnings, "UNVERIFIED_MODEL_CATEGORY", f"/subject_categories/{idx}",
                  "制服服装或基建改造工程类公告不归类为 office_supplies")
            continue
        source_field = "/title/value"
        span = None
        if safe_title and quote in safe_title:
            span = _locate_quote_in_title(doc, quote, safe_title, title_locator)
        if span is None:
            span = verify_quote_span(doc, quote, hint_block=hint_block)
            if span is not None:
                source_field = "/body"
        if span is None:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"/subject_categories/{idx}",
                  f"模型候选主题品类依据未在标题或正文逐字命中：{quote!r}")
            continue
        if _body_cat_blocked_by_primary_title(code, source_field, safe_title, quote):
            _warn(warnings, "UNVERIFIED_MODEL_CATEGORY", f"/subject_categories/{idx}",
                  f"标题已明确为其他实体主类，禁止仅凭正文提及追加 {code}")
            continue
        seen_codes.add(code)
        verified.append({
            "category": {
                "scheme": SUBJECT_CATEGORY_SCHEME,
                "scheme_version": SUBJECT_CATEGORY_SCHEME_VERSION,
                "code": code,
                "confidence": round(confidence, 3),
            },
            "prov": ctx.prov(span, confidence=confidence, method="model"),
            "scope": "notice_subject",
            "source_field": source_field,
        })
    return verified


def _verify_contacts(
    doc: Document,
    ctx: ExtractionContext,
    raw_contacts: object,
    confidence: float,
    warnings: list[dict],
) -> list[dict]:
    if not isinstance(raw_contacts, list):
        return []
    out: list[dict] = []
    seen: set[tuple[str, str | None, str | None, str | None]] = set()
    for idx, item in enumerate(raw_contacts):
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in VALID_CONTACT_ROLES:
            continue
        entry: dict = {"role": role}
        for field_name, quote_key in (("name", "name_quote"), ("phone", "phone_quote"), ("email", "email_quote")):
            q, hb = _unwrap_quote(item.get(quote_key), _hint_block(item, field_name))
            if q is None:
                continue
            span = verify_quote_span(doc, q, hint_block=hb)
            if span is None:
                _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"/contacts/{idx}/{field_name}",
                      f"模型候选联系人字段未在原文逐字命中：{q!r}")
                continue
            entry[field_name] = span.text
            entry[f"{field_name}_prov"] = ctx.prov(span, confidence=confidence, method="model")
        if len(entry) == 1:
            continue
        dedup_key = (role, entry.get("name"), entry.get("phone"), entry.get("email"))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        out.append(entry)
    return out


def _verify_lot_deadlines(
    doc: Document,
    ctx: ExtractionContext,
    lot_key: str,
    raw_deadlines: object,
    lot_path: str,
    confidence: float,
    warnings: list[dict],
    *,
    published_at_dt: datetime | None = None,
) -> list[dict]:
    if not isinstance(raw_deadlines, list):
        return []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for idx, item in enumerate(raw_deadlines):
        if not isinstance(item, dict):
            continue
        dtype = item.get("type")
        if dtype not in VALID_DEADLINE_TYPES:
            continue
        at = _verify_instant(
            doc, ctx, item.get("at_quote"), _hint_block(item, "at"),
            f"{lot_path}/deadlines/{idx}/at", confidence, warnings,
            pick_last=(dtype == "doc_obtain_end"),
        )
        if at is None:
            continue
        if published_at_dt is not None and published_at_dt.tzinfo is not None and dtype in _FORWARD_DEADLINE_TYPES:
            at_dt = _parse_iso_dt(at.get("value"))
            if at_dt is not None and at_dt.tzinfo is not None and at_dt < published_at_dt - timedelta(days=1):
                _warn(
                    warnings, "UNVERIFIED_MODEL_DATE", f"{lot_path}/deadlines/{idx}/at",
                    f"模型候选截止时间 {at.get('value')} 早于正文发布时间 {published_at_dt.isoformat()}，疑似历史或倒挂日期已忽略",
                )
                continue
        key = (dtype, at["value"])
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "id": ctx.new_id("ddl", lot_key, dtype, at["value"]),
            "type": dtype,
            "at": at,
        })
    return out


_SME_PREFIX_STRIP_CHARS = "￡£R■□☑√✓●◆▪·þ¨▇ \t　"
_SME_HAS_UNCHECKED_ONLY_RE = re.compile(r"[□]")
_SME_HAS_CHECKED_BOX_RE = re.compile(r"[■☑✓√þ￡]|(?:^|[\s：:，,])R(?=(?:专门)?(?:中小|小微|中型|小型|微型|监狱|福利))")
_SME_NEG_WINDOW_RE = re.compile(r"(?:非|不|未|不是|不属于|不适宜|不宜)$")
_SME_TITLE_SUFFIX_RE = re.compile(r"(?:项目|公告|公示)[。；，,！!]*$")
_SME_POLICY_CUE_RE = re.compile(r"专门面向|预留|价格扣除|价格评审|评审优惠|监狱企业|残疾人福利|政策|扶持|中小企业声明函")
_UNIT_PRICE_TRAILING_RE = UNIT_RATE_SUFFIX_RE
_SEMANTIC_TAG_CANONICAL = {
    "允许联合体": "接受联合体",
    "联合体": "接受联合体",
    "拒绝进口产品": "不接受进口产品",
    "禁止进口产品": "不接受进口产品",
    "不接受进口": "不接受进口产品",
    "不接受进口设备": "不接受进口产品",
    "允许进口": "允许进口产品",
    "接受进口": "允许进口产品",
    "接受进口产品": "允许进口产品",
    "综合评估法": "综合评分法",
    "原厂授权书": "原厂授权",
}


def _is_junk_brand(value: str | None) -> bool:
    return _canon.is_junk_brand(value)


def _is_title_leak_sme(value: str) -> bool:
    compact = "".join(value.split())
    return bool(_SME_TITLE_SUFFIX_RE.search(compact) and not _SME_POLICY_CUE_RE.search(compact))


def _verify_lot_items(
    doc: Document,
    ctx: ExtractionContext,
    lot_key: str,
    raw_items: object,
    lot_path: str,
    confidence: float,
    warnings: list[dict],
) -> list[dict]:
    if not isinstance(raw_items, list):
        return []
    out: list[dict] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        item_path = f"{lot_path}/items/{idx}"
        name = _verify_text(
            doc, ctx, item.get("name_quote"), _hint_block(item, "name"),
            f"{item_path}/name", confidence, warnings,
        )
        if name is None or name["value"] in seen_names:
            continue
        seen_names.add(name["value"])
        entry: dict = {
            "id": ctx.new_id("itm", lot_key, str(len(out)), name["value"]),
            "name": name,
        }
        for field_name, quote_key in (
            ("spec", "spec_quote"),
            ("brand_required", "brand_required_quote"),
            ("model_required", "model_required_quote"),
            ("unit_price_unit", "unit_price_unit_quote"),
        ):
            raw_val = item.get(quote_key)
            if field_name == "brand_required":
                brand_q, _ = _unwrap_quote(raw_val)
                if brand_q is not None and _is_junk_brand(brand_q):
                    _warn(warnings, "UNVERIFIED_MODEL_BRAND", f"{item_path}/{field_name}",
                          f"模型候选品牌为占位词或无效描述：{brand_q!r}")
                    continue
            if (val := _verify_text(
                doc, ctx, raw_val, _hint_block(item, field_name),
                f"{item_path}/{field_name}", confidence, warnings,
            )) is not None:
                if field_name == "brand_required" and _is_junk_brand(val["value"]):
                    _warn(warnings, "UNVERIFIED_MODEL_BRAND", f"{item_path}/{field_name}",
                          f"模型候选品牌为占位词或无效描述：{val['value']!r}")
                    continue
                entry[field_name] = val

        qty_q, qty_hb = _unwrap_quote(item.get("quantity_quote"), _hint_block(item, "quantity"))
        if qty_q is not None:
            qty_span = verify_quote_span(doc, qty_q, hint_block=qty_hb)
            if qty_span is None:
                _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"{item_path}/quantity",
                      f"模型候选数量未在原文逐字命中：{qty_q!r}")
            else:
                unit_span = None
                unit_q, unit_hb = _unwrap_quote(item.get("unit_quote"), _hint_block(item, "unit"))
                if unit_q is not None:
                    unit_span = verify_quote_span(doc, unit_q, hint_block=unit_hb)
                if (qty_obj := ctx.quantity(qty_span, unit_span=unit_span, confidence=confidence, method="model")) is not None:
                    entry["quantity"] = qty_obj
                else:
                    _warn(warnings, "UNVERIFIED_MODEL_QUANTITY", f"{item_path}/quantity",
                          f"模型候选数量不是合法非负十进制数字：{qty_span.text!r}")

        if (unit_price := _verify_money(
            doc, ctx, item.get("unit_price_quote"), _hint_block(item, "unit_price"),
            f"{item_path}/unit_price", confidence, warnings,
        )) is not None:
            entry["unit_price"] = unit_price

        out.append(entry)
    return out


_EMPTY_REQ_STUB_RE = re.compile(
    r"^[（(]?\s*\d+\s*[）)]?\s*[^：:\n]{1,20}[：:]\s*[/／;；。、,，\-—_无暂无略详见附件\s]*$"
)


def _verify_lot_requirements(
    doc: Document,
    ctx: ExtractionContext,
    lot_key: str,
    raw_reqs: object,
    lot_path: str,
    confidence: float,
    warnings: list[dict],
    *,
    notice_type: str | None = None,
) -> list[dict]:
    if not isinstance(raw_reqs, list):
        return []
    if notice_type in _STRICT_NON_ELIGIBILITY_NOTICE_TYPES:
        _warn(warnings, "UNVERIFIED_NON_ELIGIBILITY_REQUIREMENTS", f"{lot_path}/requirements",
              "终局/中标候选/合同公告不允许写入投标资格要求 requirements")
        return []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for idx, item in enumerate(raw_reqs):
        if not isinstance(item, dict):
            continue
        req_path = f"{lot_path}/requirements/{idx}"
        kind = item.get("kind")
        if kind not in VALID_REQUIREMENT_KINDS:
            continue
        raw_rq = item.get("text_quote")
        rq_text_peek, _ = _unwrap_quote(raw_rq, _hint_block(item, "text"))
        if _is_disqualification_reason(rq_text_peek):
            _warn(warnings, "UNVERIFIED_DISQUALIFICATION_REQUIREMENT", f"{req_path}/text",
                  f"跳过废标/否决原因误入资格要求：{rq_text_peek!r}")
            continue
        if isinstance(raw_rq, str) and _EMPTY_REQ_STUB_RE.fullmatch(raw_rq.strip()):
            _warn(warnings, "UNVERIFIED_EMPTY_REQUIREMENT_STUB", f"{req_path}/text",
                  f"跳过空资格要求小节标题：{raw_rq!r}")
            continue
        req_text = _verify_text(
            doc, ctx, raw_rq, _hint_block(item, "text"),
            f"{req_path}/text", confidence, warnings,
        )
        if req_text is None:
            continue
        if _is_disqualification_reason(req_text.get("value")):
            ctx.evidence.pop((req_text.get("prov") or {}).get("evidence_ref"), None)
            _warn(warnings, "UNVERIFIED_DISQUALIFICATION_REQUIREMENT", f"{req_path}/text",
                  f"跳过废标/否决原因误入资格要求：{req_text['value']!r}")
            continue
        if _EMPTY_REQ_STUB_RE.fullmatch(req_text["value"].strip()):
            ctx.evidence.pop((req_text.get("prov") or {}).get("evidence_ref"), None)
            _warn(warnings, "UNVERIFIED_EMPTY_REQUIREMENT_STUB", f"{req_path}/text",
                  f"跳过空资格要求小节标题：{req_text['value']!r}")
            continue
        key = (kind, req_text["value"])
        if key in seen:
            continue
        seen.add(key)
        entry: dict = {
            "id": ctx.new_id("req", lot_key, kind, req_text["value"]),
            "kind": kind,
            "text": req_text,
        }
        if (grade := _verify_text(
            doc, ctx, item.get("grade_required_quote"), _hint_block(item, "grade_required"),
            f"{req_path}/grade_required", confidence, warnings,
        )) is not None:
            entry["grade_required"] = grade
        out.append(entry)
    return out


def _verify_awarded_items(
    doc: Document,
    ctx: ExtractionContext,
    raw_items: object,
    br_path: str,
    confidence: float,
    warnings: list[dict],
) -> list[dict]:
    if not isinstance(raw_items, list):
        return []
    out: list[dict] = []
    seen: set[tuple[str, str | None, str | None, str | None]] = set()
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        item_path = f"{br_path}/awarded_items/{idx}"
        item_staged = _scratch_ctx(ctx)
        name = _verify_text(
            doc, item_staged, item.get("name_quote"), _hint_block(item, "name"),
            f"{item_path}/name", confidence, warnings,
        )
        if name is None:
            continue
        entry: dict = {"name": name}
        for field_name, quote_key in (
            ("spec", "spec_quote"),
            ("brand", "brand_quote"),
            ("model", "model_quote"),
        ):
            raw_val = item.get(quote_key)
            if field_name == "brand":
                brand_q, _ = _unwrap_quote(raw_val)
                if brand_q is not None and _is_junk_brand(brand_q):
                    _warn(warnings, "UNVERIFIED_MODEL_BRAND", f"{item_path}/{field_name}",
                          f"模型候选品牌为占位词或无效描述：{brand_q!r}")
                    continue
            if (val := _verify_text(
                doc, item_staged, raw_val, _hint_block(item, field_name),
                f"{item_path}/{field_name}", confidence, warnings,
            )) is not None:
                if field_name == "brand" and _is_junk_brand(val["value"]):
                    _warn(warnings, "UNVERIFIED_MODEL_BRAND", f"{item_path}/{field_name}",
                          f"模型候选品牌为占位词或无效描述：{val['value']!r}")
                    continue
                entry[field_name] = val

        dedup_key = (
            name["value"],
            entry["brand"]["value"] if "brand" in entry else None,
            entry["model"]["value"] if "model" in entry else None,
            entry["spec"]["value"] if "spec" in entry else None,
        )
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        qty_q, qty_hb = _unwrap_quote(item.get("quantity_quote"), _hint_block(item, "quantity"))
        if qty_q is not None:
            qty_span = verify_quote_span(doc, qty_q, hint_block=qty_hb)
            if qty_span is None:
                _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"{item_path}/quantity",
                      f"模型候选成交数量未在原文逐字命中：{qty_q!r}")
            else:
                unit_span = None
                unit_q, unit_hb = _unwrap_quote(item.get("unit_quote"), _hint_block(item, "unit"))
                if unit_q is not None:
                    unit_span = verify_quote_span(doc, unit_q, hint_block=unit_hb)
                if (qty_obj := item_staged.quantity(qty_span, unit_span=unit_span, confidence=confidence, method="model")) is not None:
                    entry["quantity"] = qty_obj
                else:
                    _warn(warnings, "UNVERIFIED_MODEL_QUANTITY", f"{item_path}/quantity",
                          f"模型候选成交数量不是合法非负十进制数字：{qty_span.text!r}")

        # defs.schema.json#/$defs/awarded_item dependentRequired: unit_price requires unit_price_unit.
        unit_price_unit = _verify_text(
            doc, item_staged, item.get("unit_price_unit_quote"), _hint_block(item, "unit_price_unit"),
            f"{item_path}/unit_price_unit", confidence, warnings,
        )
        if unit_price_unit is not None:
            entry["unit_price_unit"] = unit_price_unit
            if (unit_price := _verify_money(
                doc, item_staged, item.get("unit_price_quote"), _hint_block(item, "unit_price"),
                f"{item_path}/unit_price", confidence, warnings,
            )) is not None:
                entry["unit_price"] = unit_price

        used_here = {ref for _, ref in evidence_links([entry])}
        ctx.evidence.update({k: v for k, v in item_staged.evidence.items() if k in used_here})
        out.append(entry)
    return out


def _verify_lot_conditions(
    doc: Document,
    ctx: ExtractionContext,
    raw_cond: object,
    lot_path: str,
    confidence: float,
    warnings: list[dict],
    *,
    notice_type: str | None = None,
) -> dict | None:
    if not isinstance(raw_cond, dict):
        return None
    cond: dict = {}
    for field_name in VALID_CONDITION_FIELDS:
        raw_val = raw_cond.get(f"{field_name}_quote")
        if raw_val is None:
            continue
        if field_name == "consortium_terms":
            if notice_type in _NON_ELIGIBILITY_NOTICE_TYPES:
                _warn(warnings, "UNVERIFIED_MODEL_CONSORTIUM_TERMS", f"{lot_path}/conditions/{field_name}",
                      f"终局/中标候选阶段公告不允许写入招标资格类 consortium_terms")
                continue
            ct_q, _ = _unwrap_quote(raw_val, _hint_block(raw_cond, field_name))
            if ct_q is not None and _is_winning_consortium_roster(ct_q):
                _warn(warnings, "UNVERIFIED_MODEL_CONSORTIUM_TERMS", f"{lot_path}/conditions/{field_name}",
                      f"模型候选 consortium_terms 疑似中标联合体名单，已忽略：{ct_q!r}")
                continue
        if field_name == "sme_policy":
            sme_q, sme_hb = _unwrap_quote(raw_val, _hint_block(raw_cond, field_name))
            if sme_q is None:
                continue
            raw_s = sme_q.strip()
            if _SME_HAS_UNCHECKED_ONLY_RE.search(raw_s) and not _SME_HAS_CHECKED_BOX_RE.search(raw_s):
                continue
            cleaned_sme = raw_s.lstrip(_SME_PREFIX_STRIP_CHARS)
            if not cleaned_sme or _is_title_leak_sme(cleaned_sme):
                if cleaned_sme:
                    _warn(warnings, "UNVERIFIED_MODEL_SME_POLICY", f"{lot_path}/conditions/{field_name}",
                          f"模型候选 sme_policy 疑似误抓项目标题：{cleaned_sme!r}")
                continue
            raw_val = {"quote": cleaned_sme, "hint_block": sme_hb} if sme_hb is not None else cleaned_sme
        if (val := _verify_text(
            doc, ctx, raw_val, _hint_block(raw_cond, field_name),
            f"{lot_path}/conditions/{field_name}", confidence, warnings,
        )) is not None:
            if field_name == "sme_policy" and _is_title_leak_sme(val["value"]):
                _warn(warnings, "UNVERIFIED_MODEL_SME_POLICY", f"{lot_path}/conditions/{field_name}",
                      f"模型候选 sme_policy 疑似误抓项目标题：{val['value']!r}")
                continue
            if field_name == "consortium_terms" and _is_winning_consortium_roster(val["value"]):
                _warn(warnings, "UNVERIFIED_MODEL_CONSORTIUM_TERMS", f"{lot_path}/conditions/{field_name}",
                      f"模型候选 consortium_terms 疑似中标联合体名单，已忽略：{val['value']!r}")
                continue
            cond[field_name] = val
    return cond or None


_MONEY_MENTION_RE = re.compile(
    r"([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*(亿元|万元|元|(?:亿|万)(?![人次平立吨千克米公里条份台套辆户家亩]))"
)
_BRIEF_MONEY_UNITS = {**MONEY_UNITS, "亿": Decimal("100000000"), "万": Decimal("10000")}
_LEVEL2_WARN_CODES = frozenset({"UNVERIFIED_MODEL_FLEX_ATTR"})
_LEVEL3_WARN_CODES = frozenset({
    "UNVERIFIED_MODEL_SEMANTIC_TAG",
    "UNVERIFIED_MODEL_SEARCH_KEYWORD",
    "UNVERIFIED_MODEL_DECISION_BRIEF",
})
_BRIEF_NUMERIC_TOLERANCE = Decimal("1")
_MAX_DECISION_BRIEF_BYTES = 1536
_SEARCH_KEYWORD_STOPWORDS = frozenset({
    "招标公告", "采购公告", "中标公告", "成交公告", "中标结果公示", "结果公示",
    "采购项目", "招标项目", "本项目", "项目", "采购", "招标", "投标",
    "供应商", "投标人", "采购人", "招标人", "代理机构", "有限公司",
    "政府采购", "公开招标", "竞争性磋商", "竞争性谈判", "询价", "单一来源",
    "服务", "货物", "工程",
})


_AMENDMENT_TITLE_RE = re.compile(r"(?:更正|变更|延期|补充|修正)公告")
_CLARIFICATION_TITLE_RE = re.compile(r"(?:澄清|答疑)公告")
_TERMINATION_OR_FAILURE_TITLE_RE = re.compile(r"(?:终止|废标|流标)")
_OEM_AUTH_POSITIVE_RE = re.compile(
    r"(?:原厂|制造商|生产厂家|生产厂商|生产企业|生产商|厂商|品牌|产品|代理商|经销|总代理)(?:[^。；\n]{0,18})(?:授权书?|授权函|质保承诺|售后服务承诺|保修承诺)"
    r"|品牌授权|产品授权|经销授权|代理授权"
)
_SOE_ORG_TITLE_RE = re.compile(
    r"(?:中国铁塔|铁塔能源|中国电信|中国移动|中国联通|南方电网|国家电网|中国石油|中国石化|中海油|中国邮政|光大环保|中国中铁|中国铁建|中国建筑|中国交建)"
)
_GOV_PROC_CUE_RE = re.compile(r"政府采购|采购意向|政采")


def _doc_full_text(doc: Document) -> str:
    return "\n".join(u.text for u in doc.units() if getattr(u, "text", None))


def _clean_single_line(value: object, *, min_len: int, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).strip()
    if len(cleaned) < min_len or len(cleaned) > max_len:
        return None
    return cleaned


def _to_halfwidth_ascii(s: str) -> str:
    return _canon.to_halfwidth_ascii(s)


def _verify_flexible_attributes(
    doc: Document,
    ctx: ExtractionContext,
    raw_items: object,
    confidence: float,
    warnings: list[dict],
) -> list[dict]:
    """Level 2 灵活属性键值对：键值规范化 + 原文宽松锚定（含逐字 EvidenceRef）。"""
    if not isinstance(raw_items, list):
        return []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for idx, item in enumerate(raw_items):
        if len(out) >= 12:
            break
        path = f"/flexible_attributes/{idx}"
        if not isinstance(item, dict):
            _warn(warnings, "UNVERIFIED_MODEL_FLEX_ATTR", path, "灵活属性条目格式无效")
            continue
        key = _clean_single_line(item.get("key"), min_len=2, max_len=32)
        val = _clean_single_line(item.get("value"), min_len=1, max_len=128)
        ev_quote, hint_block = _unwrap_quote(item.get("evidence_quote"), _hint_block(item, "evidence"))
        if key is None or val is None or ev_quote is None:
            _warn(warnings, "UNVERIFIED_MODEL_FLEX_ATTR", path, "灵活属性缺少有效键值或原文依据")
            continue
        if (key, val) in seen:
            continue
        span = verify_quote_span_lenient(doc, ev_quote, hint_block=hint_block)
        if span is None:
            _warn(warnings, "UNVERIFIED_MODEL_FLEX_ATTR", path, f"灵活属性 {key!r} 无法在原文锚定证据：{ev_quote!r}")
            continue
        seen.add((key, val))
        out.append({"key": key, "value": val, "prov": ctx.prov(span, confidence, method="model")})
    return out


def _verify_semantic_tags(
    doc: Document,
    ctx: ExtractionContext,
    raw_items: object,
    confidence: float,
    warnings: list[dict],
) -> list[dict]:
    """Level 3 业务语义标签：标签去重清洗 + 宽松原文依据锚定。"""
    if not isinstance(raw_items, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_items):
        if len(out) >= 10:
            break
        path = f"/semantic_tags/{idx}"
        if not isinstance(item, dict):
            _warn(warnings, "UNVERIFIED_MODEL_SEMANTIC_TAG", path, "语义标签条目格式无效")
            continue
        tag = _clean_single_line(item.get("tag"), min_len=2, max_len=24)
        if tag is not None:
            tag = _SEMANTIC_TAG_CANONICAL.get(tag, tag)
        ev_quote, hint_block = _unwrap_quote(item.get("evidence_quote"), _hint_block(item, "evidence"))
        if tag is None or ev_quote is None:
            _warn(warnings, "UNVERIFIED_MODEL_SEMANTIC_TAG", path, "语义标签为空、超长或缺少依据")
            continue
        if tag in seen:
            continue
        span = verify_quote_span_lenient(doc, ev_quote, hint_block=hint_block)
        if span is None:
            _warn(warnings, "UNVERIFIED_MODEL_SEMANTIC_TAG", path, f"语义标签 {tag!r} 无法在原文锚定：{ev_quote!r}")
            continue
        if tag == "专门面向中小企业":
            unit_txt = doc.blocks[span.block].get("text", "") if 0 <= span.block < len(doc.blocks) else ""
            pre_ctx = unit_txt[max(0, span.char_start - 10) : span.char_start]
            if _SME_NEG_WINDOW_RE.search(pre_ctx) or any(m in (span.text or "") for m in ("非专门", "不专门", "未专门", "不是专门", "不属于专门")):
                _warn(warnings, "UNVERIFIED_MODEL_SEMANTIC_TAG", path, f"语义标签 {tag!r} 位于否定语境中，已跳过")
                continue
        seen.add(tag)
        out.append({"tag": tag, "prov": ctx.prov(span, confidence, method="model")})
    return out


def _verify_search_keywords(
    doc: Document,
    ctx: ExtractionContext,
    raw_items: object,
    confidence: float,
    warnings: list[dict],
) -> list[dict]:
    """Level 3 业务检索词表：半角/空白归一、去噪停用词过滤、大小写不敏感去重与原文依据宽松锚定。"""
    if not isinstance(raw_items, list):
        return []
    out: list[dict] = []
    seen_lower: set[str] = set()
    for idx, item in enumerate(raw_items):
        if len(out) >= 32:
            break
        path = f"/search_keywords/{idx}"
        if not isinstance(item, dict):
            _warn(warnings, "UNVERIFIED_MODEL_SEARCH_KEYWORD", path, "检索词条目格式无效")
            continue
        raw_kw = item.get("keyword")
        kw = _clean_single_line(_to_halfwidth_ascii(raw_kw) if isinstance(raw_kw, str) else None, min_len=2, max_len=64)
        ev_quote, hint_block = _unwrap_quote(item.get("evidence_quote"), _hint_block(item, "evidence"))
        if kw is None or len(kw.encode("utf-8")) > 128 or ev_quote is None:
            _warn(warnings, "UNVERIFIED_MODEL_SEARCH_KEYWORD", path, "检索词为空、超长或缺少依据")
            continue
        if kw in _SEARCH_KEYWORD_STOPWORDS:
            continue
        dedup_key = kw.lower()
        if dedup_key in seen_lower:
            continue
        span = verify_quote_span_lenient(doc, ev_quote, hint_block=hint_block)
        if span is None:
            _warn(warnings, "UNVERIFIED_MODEL_SEARCH_KEYWORD", path, f"检索词 {kw!r} 无法在原文锚定：{ev_quote!r}")
            continue
        seen_lower.add(dedup_key)
        out.append({"keyword": kw, "prov": ctx.prov(span, confidence, method="model")})
    return out


def _collect_doc_and_fact_amounts(doc: Document, facts: list[dict | None]) -> list[Decimal]:
    amounts: list[Decimal] = []

    def _add_cny(m: object) -> None:
        if isinstance(m, dict) and m.get("currency") == "CNY" and isinstance(m.get("value"), str):
            try:
                amounts.append(Decimal(m["value"]))
            except InvalidOperation:
                pass

    for fact in facts:
        if not isinstance(fact, dict):
            continue
        for k in ("budget", "max_price", "award_amount"):
            _add_cny(fact.get(k))
        contract = fact.get("contract")
        if isinstance(contract, dict):
            _add_cny(contract.get("amount"))
        for lot in fact.get("lots") or []:
            if isinstance(lot, dict):
                for k in ("budget", "max_price"):
                    _add_cny(lot.get(k))
                for br in lot.get("bid_results") or []:
                    if isinstance(br, dict):
                        _add_cny(br.get("price"))
    for unit in doc.units():
        for m in _MONEY_MENTION_RE.finditer(unit.text):
            try:
                amounts.append(Decimal(m.group(1).replace(",", "")) * _BRIEF_MONEY_UNITS[m.group(2)])
            except (InvalidOperation, KeyError):
                pass
    return amounts


def _verify_decision_brief(
    doc: Document,
    ctx: ExtractionContext,
    raw_brief: object,
    verified_fact: dict,
    base_fact: dict | None,
    anchor_title_text: str | None,
    anchor_title_locator: dict | None,
    confidence: float,
    warnings: list[dict],
) -> dict | None:
    """Level 3 招采决策摘要：宽松原文锚定（或回落至标题锚点）+ 金额防幻觉护栏。"""
    if raw_brief is None:
        return None
    if not isinstance(raw_brief, dict):
        _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "决策摘要必须为对象")
        return None
    summary = _clean_single_line(raw_brief.get("summary"), min_len=10, max_len=480)
    if summary is None or len(summary.encode("utf-8")) > _MAX_DECISION_BRIEF_BYTES:
        _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "决策摘要长度须在 10 到 1536 字节之间")
        return None

    # Anti-hallucination guardrail: every explicit money amount mentioned in the brief
    # must match an explicit money mention in the document or verified fact amounts.
    mentioned = list(_MONEY_MENTION_RE.finditer(summary))
    if mentioned:
        known_amounts = _collect_doc_and_fact_amounts(doc, [verified_fact, base_fact])
        for m in mentioned:
            try:
                val = Decimal(re.sub(r"[,\s]+", "", m.group(1))) * _BRIEF_MONEY_UNITS[m.group(2)]
            except (InvalidOperation, KeyError):
                _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", f"决策摘要包含不可解析金额：{m.group(0)!r}")
                return None
            if not any(abs(val - k) <= _BRIEF_NUMERIC_TOLERANCE for k in known_amounts):
                _warn(
                    warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief",
                    f"决策摘要出现原文未核验的金额数字：{m.group(0)!r}，已拦截",
                )
                return None

    ev_quote, hint_block = _unwrap_quote(raw_brief.get("evidence_quote"), _hint_block(raw_brief, "evidence"))
    span = verify_quote_span_lenient(doc, ev_quote, hint_block=hint_block) if ev_quote else None
    if span is None and isinstance(anchor_title_text, str) and anchor_title_text:
        title_hb = anchor_title_locator.get("block") if isinstance(anchor_title_locator, dict) else None
        span = verify_quote_span(doc, anchor_title_text, hint_block=title_hb)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "决策摘要未在原文或已核验标题处锚定证据")
        return None
    return {"summary": summary, "prov": ctx.prov(span, confidence, method="model")}


def _synthesize_llm_amendment_changes(fact: dict, ctx: ExtractionContext) -> list[dict]:
    """Synthesize grounded schema-valid amendment changes from verified deadlines/money when empty."""
    changes: list[dict] = []
    for lot_idx, lot in enumerate(fact.get("lots") or ()):
        if not isinstance(lot, dict):
            continue
        lot_key = str(lot.get("lot_key") or "1")
        for ddl_idx, ddl in enumerate(lot.get("deadlines") or ()):
            if not isinstance(ddl, dict) or not isinstance(ddl.get("at"), dict):
                continue
            prov = ddl["at"].get("prov")
            if not isinstance(prov, dict):
                continue
            changes.append({
                "id": ctx.new_id("amd", lot_key, "ddl", str(ddl.get("type") or ""), str(ddl_idx)),
                "field_path": f"/lots/{lot_idx}/deadlines/{ddl_idx}/at",
                "after": copy.deepcopy(ddl["at"]),
                "prov": copy.deepcopy(prov),
            })
    for mf in ("budget", "max_price"):
        val = fact.get(mf)
        if isinstance(val, dict) and isinstance(val.get("prov"), dict):
            changes.append({
                "id": ctx.new_id("amd", "1", mf),
                "field_path": f"/{mf}",
                "after": copy.deepcopy(val),
                "prov": copy.deepcopy(val["prov"]),
            })
    return changes


def verify_model_extraction(
    doc: Document,
    ctx: ExtractionContext,
    candidate: dict,
    *,
    default_confidence: float = 0.85,
    base_fact: dict | None = None,
    base_evidence: dict[str, dict] | None = None,
) -> ExtractionResult:
    """对模型产出的采购公告候选 JSON 做确定性逐字核验与语义约束检查。

    当提供 base_fact 时进入增强核验模式：保留 base_fact 的公告类型与标题锚点，核验所有可补充字段
    （含锚定于 base_fact 标题的 subject_categories），交由 merge_verified_fact 合并并再次校验。
    """
    confidence = _validate_confidence(default_confidence)

    res = ExtractionResult()
    if not isinstance(candidate, dict):
        _warn(res.warnings, "INVALID_MODEL_CANDIDATE", "", "模型候选输出必须为对象")
        return res

    is_non_proc = candidate.get("non_procurement") is True or candidate.get("is_procurement_notice") is False
    if is_non_proc and base_fact is None:
        _warn(res.warnings, "NON_PROCUREMENT_DOCUMENT", "", "模型判定文档为非采购类页面")
        return res

    enrichment_mode = isinstance(base_fact, dict) and isinstance(base_fact.get("notice_type"), str)
    body_term = has_strong_body_termination(doc)
    if enrichment_mode:
        notice_type = base_fact["notice_type"]
        cand_nt = candidate.get("notice_type")
        base_title_txt = (
            (base_fact.get("title") or {}).get("value", "")
            if isinstance(base_fact.get("title"), dict)
            else ""
        )
        if (
            notice_type in ("amendment", "clarification", "tender")
            and cand_nt in ("termination", "failure")
            and (body_term is not None or _TERMINATION_OR_FAILURE_TITLE_RE.search(base_title_txt))
        ):
            notice_type = cand_nt
        elif notice_type == "tender" and not _TERMINATION_OR_FAILURE_TITLE_RE.search(base_title_txt):
            if _CLARIFICATION_TITLE_RE.search(base_title_txt) and not _AMENDMENT_TITLE_RE.search(base_title_txt):
                notice_type = "clarification"
            elif _AMENDMENT_TITLE_RE.search(base_title_txt):
                notice_type = "amendment"
    else:
        notice_type = candidate.get("notice_type")
        if notice_type not in SUPPORTED_NOTICE_TYPES:
            _warn(res.warnings, "INVALID_MODEL_CANDIDATE", "/notice_type",
                  f"不支持或缺失公告类型：{notice_type!r}")
            return res

    staged = _scratch_ctx(ctx)
    warnings: list[dict] = []
    fact: dict = {"notice_type": notice_type}

    if (title := _verify_text(doc, staged, candidate.get("title_quote"), _hint_block(candidate, "title"),
                              "/title", confidence, warnings)) is not None:
        fact["title"] = title
        if not enrichment_mode and notice_type == "tender":
            tval = title["value"]
            if _TERMINATION_OR_FAILURE_TITLE_RE.search(tval) or body_term is not None:
                if body_term is not None and body_term[0] in ("failed_bid", "voided"):
                    notice_type = "failure"
                else:
                    notice_type = "failure" if ("废标" in tval or "流标" in tval or "失败" in tval) else "termination"
                fact["notice_type"] = notice_type
            elif _CLARIFICATION_TITLE_RE.search(tval) and not _AMENDMENT_TITLE_RE.search(tval):
                notice_type = "clarification"
                fact["notice_type"] = notice_type
            elif _AMENDMENT_TITLE_RE.search(tval):
                notice_type = "amendment"
                fact["notice_type"] = notice_type

    doc_full_text = _doc_full_text(doc)

    for field_name, quote_key in (
        ("notice_code", "notice_code_quote"),
        ("project_code", "project_code_quote"),
        ("approval_code", "approval_code_quote"),
        ("funding_source", "funding_source_quote"),
    ):
        if (val := _verify_text(doc, staged, candidate.get(quote_key), _hint_block(candidate, field_name),
                                f"/{field_name}", confidence, warnings)) is not None:
            fact[field_name] = val

    for field_name in ("buyer", "agency", "project_owner", "single_source_supplier"):
        if (org := _verify_org(
            doc, staged,
            candidate.get(f"{field_name}_quote"), _hint_block(candidate, field_name),
            candidate.get(f"{field_name}_uscc_quote"), _hint_block(candidate, f"{field_name}_uscc"),
            f"/{field_name}", confidence, warnings,
        )) is not None:
            fact[field_name] = org

    for field_name in ("budget", "award_amount"):
        if (money := _verify_money(
            doc, staged, candidate.get(f"{field_name}_quote"),
            _hint_block(candidate, field_name),
            f"/{field_name}", confidence, warnings,
            allow_unit_price=False,
            reject_total_investment=(field_name == "budget"),
            reject_agency_fee=(field_name == "award_amount"),
        )) is not None:
            fact[field_name] = money

    max_price_scratch = _scratch_ctx(staged)
    if (mp_money := _verify_money(
        doc, max_price_scratch, candidate.get("max_price_quote"),
        _hint_block(candidate, "max_price"),
        "/max_price", confidence, warnings, allow_unit_price=False,
    )) is not None:
        if _is_implausible_unit_max_price(mp_money, fact.get("budget")):
            _warn(warnings, "UNVERIFIED_MODEL_UNIT_PRICE", "/max_price",
                  f"最高限价 {mp_money.get('value')} 远低于预算 {fact['budget'].get('value')}，疑似单价限价已忽略")
        else:
            used_mp = {ref for _, ref in evidence_links([mp_money])}
            staged.evidence.update({k: v for k, v in max_price_scratch.evidence.items() if k in used_mp})
            fact["max_price"] = mp_money
    title_str_for_budget = (
        (fact.get("title") or {}).get("value")
        or ((base_fact or {}).get("title") or {}).get("value")
        or ""
    )
    if _is_inflated_total_investment_budget(fact.get("budget"), fact.get("max_price"), title_str_for_budget):
        fact.pop("budget", None)
        _warn(warnings, "UNVERIFIED_MODEL_TOTAL_INVESTMENT", "/budget",
              "附属服务类公告候选预算显著高于最高限价，疑似母项目总投资已忽略")

    if (parsed_pub := _verify_instant(
        doc, staged, candidate.get("published_at_quote"), _hint_block(candidate, "published_at"),
        "/published_at", confidence, warnings,
    )) is not None:
        pub_dt = _parse_iso_dt(parsed_pub.get("value"))
        anchor_dt = _parse_iso_dt((base_fact or {}).get("observed_at")) or datetime.now(timezone.utc)
        if pub_dt is not None and pub_dt.tzinfo is not None and pub_dt > anchor_dt + timedelta(hours=24):
            _warn(
                warnings,
                "UNVERIFIED_MODEL_FUTURE_DATE",
                "/published_at",
                f"模型候选发布时间 {parsed_pub.get('value')} 晚于观察锚点超过 24 小时，疑似未来年份幻觉已忽略",
            )
        else:
            fact["published_at"] = parsed_pub

    loc_quote, loc_hint = _unwrap_quote(candidate.get("location_quote"), _hint_block(candidate, "location"))
    if loc_quote is not None:
        loc_span = verify_quote_span(doc, loc_quote, hint_block=loc_hint)
        if loc_span is None:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", "/location", "模型提供的项目地点原文未能逐字定位，已省略")
        else:
            parsed_loc = staged.region(loc_span, confidence=confidence, method="model")
            if parsed_loc is not None:
                fact["location"] = parsed_loc
            else:
                _warn(warnings, "UNVERIFIED_MODEL_REGION", "/location", "模型提供的项目地点无法映射国标区划码，已省略")
    if loc_quote is None and "location" not in fact and not (
        isinstance(base_fact, dict) and isinstance((base_fact.get("location") or {}).get("code"), str)
    ):
        base_buyer_raw = (
            ((fact.get("buyer") or {}).get("name_raw"))
            or (((base_fact or {}).get("buyer") or {}).get("name_raw"))
        )
        base_title_raw = (
            ((fact.get("title") or {}).get("value"))
            or (((base_fact or {}).get("title") or {}).get("value"))
        )
        buyer_loc_span = (
            verify_quote_span(doc, base_buyer_raw)
            if isinstance(base_buyer_raw, str) and base_buyer_raw.strip()
            else None
        )
        title_loc_span = (
            verify_quote_span(doc, base_title_raw)
            if isinstance(base_title_raw, str) and base_title_raw.strip()
            else None
        )
        base_code_raw = (
            ((fact.get("project_code") or {}).get("value"))
            or (((base_fact or {}).get("project_code") or {}).get("value"))
        )
        pcode_loc_span = (
            verify_quote_span(doc, base_code_raw)
            if isinstance(base_code_raw, str) and base_code_raw.strip()
            else None
        )
        fallback_span = (
            find_region_span(doc, buyer_span=buyer_loc_span, allow_title_or_buyer=not enrichment_mode)
            or find_title_region_span(doc, title_loc_span)
            or find_buyer_region_span(doc, buyer_loc_span)
            or find_source_area_region_span(doc)
        )
        fallback_loc = resolve_fallback_location(
            doc,
            staged,
            loc_span=fallback_span,
            project_code_span=pcode_loc_span,
            title_span=title_loc_span,
            confidence=confidence,
            method="model",
        )
        if fallback_loc is not None:
            fact["location"] = fallback_loc

    proc_cat = candidate.get("procurement_category")
    if isinstance(proc_cat, str) and proc_cat in VALID_PROCUREMENT_CATEGORIES:
        fact["procurement_category"] = proc_cat

    trading_sys = candidate.get("trading_system")
    if isinstance(trading_sys, str) and trading_sys in VALID_TRADING_SYSTEMS:
        if trading_sys == "government_procurement":
            title_txt = (fact.get("title") or {}).get("value", "")
            buyer_txt = (fact.get("buyer") or {}).get("name_raw", "")
            if (
                (_SOE_ORG_TITLE_RE.search(title_txt) or _SOE_ORG_TITLE_RE.search(buyer_txt))
                and not _GOV_PROC_CUE_RE.search(doc_full_text)
            ):
                trading_sys = "soe_procurement"
        fact["trading_system"] = trading_sys

    if notice_type in ("amendment", "clarification"):
        orig_ref = (
            fact.get("title")
            or (base_fact or {}).get("title")
            or fact.get("project_code")
            or (base_fact or {}).get("project_code")
            or fact.get("notice_code")
            or (base_fact or {}).get("notice_code")
        )
        amend_summary = _verify_text(
            doc, staged, candidate.get("amendment_summary_quote"),
            _hint_block(candidate, "amendment_summary"),
            "/amendment/summary", confidence, warnings,
        )
        if orig_ref is not None:
            amend_sec: dict = {
                "amends_notice_ids": [],
                "original_reference": copy.deepcopy(orig_ref),
                "changes": [],
            }
            if amend_summary is not None:
                amend_sec["summary"] = amend_summary
            fact["amendment"] = amend_sec

    method = candidate.get("method")
    if isinstance(method, str) and method in VALID_METHODS:
        fact["method"] = method

    if (contacts := _verify_contacts(doc, staged, candidate.get("contacts"), confidence, warnings)):
        fact["contacts"] = contacts

    # Determine anchor title text & exact locator for subject_categories (/title/value).
    anchor_title_text: str | None = None
    anchor_title_locator: dict | None = None
    if enrichment_mode and isinstance(base_fact.get("title"), dict):
        anchor_title_text = base_fact["title"].get("value")
        ev_id = (base_fact["title"].get("prov") or {}).get("evidence_ref")
        if base_evidence and isinstance(ev_id, str) and ev_id in base_evidence:
            loc = base_evidence[ev_id].get("locator")
            if isinstance(loc, dict):
                anchor_title_locator = loc
    elif "title" in fact:
        anchor_title_text = fact["title"]["value"]
        ev_id = fact["title"]["prov"]["evidence_ref"]
        if ev_id in staged.evidence:
            loc = staged.evidence[ev_id].get("locator")
            if isinstance(loc, dict):
                anchor_title_locator = loc

    if (subject_cats := _verify_subject_categories(
        doc, staged, candidate.get("subject_categories"), anchor_title_text, anchor_title_locator, confidence, warnings
    )):
        fact["subject_categories"] = subject_cats

    raw_proc_cat = fact.get("procurement_category") or (
        (base_fact or {}).get("procurement_category") if enrichment_mode else None
    )
    subj_code_list = [
        sc["category"]["code"]
        for sc in (fact.get("subject_categories") or (base_fact or {}).get("subject_categories") or ())
        if isinstance(sc, dict) and isinstance((sc.get("category") or {}).get("code"), str)
    ]
    if (norm_proc_cat := normalize_procurement_category(raw_proc_cat, anchor_title_text or "", subj_code_list)) in VALID_PROCUREMENT_CATEGORIES:
        if "procurement_category" in fact or raw_proc_cat is not None or not enrichment_mode:
            fact["procurement_category"] = norm_proc_cat

    needs_ending = (
        notice_type in ("termination", "failure")
        and "ending" not in fact
        and (not enrichment_mode or notice_type != base_fact.get("notice_type"))
    )
    if needs_ending:
        ending_type = "terminated"
        if notice_type == "failure":
            if anchor_title_text and "废标" in anchor_title_text:
                ending_type = "voided"
            elif body_term is not None and body_term[0] in ("failed_bid", "voided"):
                ending_type = body_term[0]
            else:
                ending_type = "failed_bid"
        ending_sec: dict = {"ending_type": ending_type}
        ending_reason = _verify_text(
            doc, staged, candidate.get("amendment_summary_quote"),
            _hint_block(candidate, "amendment_summary"),
            "/ending/reason", confidence, warnings,
        )
        if ending_reason is None and body_term is not None:
            ending_reason = staged.text(body_term[1], confidence=confidence, method="model")
        if ending_reason is not None:
            ending_sec["reason"] = ending_reason
        fact["ending"] = ending_sec
    if not enrichment_mode and notice_type == "acceptance" and "acceptance" not in fact and "title" in fact:
        fact["acceptance"] = {"id": staged.new_id("acc", fact["title"]["value"])}

    pending_quote, pending_hint = _unwrap_quote(
        candidate.get("result_details_pending_quote"), _hint_block(candidate, "result_details_pending")
    )
    if pending_quote is not None and notice_type in ("award", "candidate"):
        if PENDING_RE.search(pending_quote) and verify_quote_span(doc, pending_quote, hint_block=pending_hint) is not None:
            fact["result_details_pending"] = True
            _warn(warnings, "RESULT_DETAILS_PENDING", "/result_details_pending", "模型定位到正文标注结果详见附件")
        else:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", "/result_details_pending", "模型提供的详见附件原文未能逐字核验，已忽略")

    if notice_type == "contract":
        contract_cand = candidate.get("contract") if isinstance(candidate.get("contract"), dict) else candidate
        supplier_raw = contract_cand.get("supplier_quote")
        amount_raw = contract_cand.get("amount_quote", contract_cand.get("contract_amount_quote"))
        contract_staged = _scratch_ctx(staged)
        supplier = _verify_org(
            doc, contract_staged, supplier_raw, _hint_block(contract_cand, "supplier"),
            contract_cand.get("supplier_uscc_quote"), _hint_block(contract_cand, "supplier_uscc"),
            "/contract/supplier", confidence, warnings,
        )
        amount = _verify_money(
            doc, contract_staged, amount_raw, _hint_block(contract_cand, "amount"),
            "/contract/amount", confidence, warnings,
        )
        if supplier is not None and amount is not None:
            ctr_obj: dict = {
                "id": contract_staged.new_id("ctr", supplier["name_raw"], amount["value"]),
                "supplier": supplier,
                "amount": amount,
            }
        elif enrichment_mode:
            ctr_obj = {}
        else:
            ctr_obj = None

        if ctr_obj is not None:
            if (signed_at := _verify_instant(
                doc, contract_staged, contract_cand.get("signed_at_quote"), _hint_block(contract_cand, "signed_at"),
                "/contract/signed_at", confidence, warnings,
            )) is not None:
                ctr_obj["signed_at"] = signed_at
            term_start = _verify_instant(
                doc, contract_staged, contract_cand.get("term_start_quote"), _hint_block(contract_cand, "term_start"),
                "/contract/term_start", confidence, warnings,
            )
            term_end = _verify_instant(
                doc, contract_staged, contract_cand.get("term_end_quote"), _hint_block(contract_cand, "term_end"),
                "/contract/term_end", confidence, warnings,
            )
            if term_start is not None and term_end is not None:
                ts = datetime.fromisoformat(term_start["value"].replace("Z", "+00:00"))
                te = datetime.fromisoformat(term_end["value"].replace("Z", "+00:00"))
                if ts <= te:
                    ctr_obj["term_start"] = term_start
                    ctr_obj["term_end"] = term_end
                else:
                    _warn(warnings, "UNVERIFIED_MODEL_DATE", "/contract/term_end", "模型候选合同期限倒置，已省略")
            elif term_start is not None:
                ctr_obj["term_start"] = term_start
            elif term_end is not None:
                ctr_obj["term_end"] = term_end
            for cf, cq in (("code", "code_quote"), ("name", "name_quote")):
                if (cv := _verify_text(
                    doc, contract_staged, contract_cand.get(cq), _hint_block(contract_cand, cf),
                    f"/contract/{cf}", confidence, warnings,
                )) is not None:
                    ctr_obj[cf] = cv
            if ctr_obj:
                fact["contract"] = ctr_obj
                staged.evidence.update(contract_staged.evidence)

    lots: list[dict] = []
    seen_lot_keys: set[str] = set()
    raw_lots = candidate.get("lots")
    if isinstance(raw_lots, list):
        for lot_idx, raw_lot in enumerate(raw_lots):
            if not isinstance(raw_lot, dict):
                continue
            raw_key = raw_lot.get("lot_key")
            if isinstance(raw_key, str) and raw_key.strip() and is_footnote_or_junk_lot_key(raw_key):
                continue
            lot_key = str(raw_key).strip() if raw_key is not None and str(raw_key).strip() else str(lot_idx + 1)
            if is_footnote_or_junk_lot_key(lot_key):
                continue
            if lot_key in seen_lot_keys:
                continue
            seen_lot_keys.add(lot_key)

            lot_obj: dict = {"lot_key": lot_key}
            lot_path = f"/lots/{len(lots)}"

            if (lot_name := _verify_text(
                doc, staged, raw_lot.get("name_quote"), _hint_block(raw_lot, "name"),
                f"{lot_path}/name", confidence, warnings,
            )) is not None:
                if sanitize_lot_name(lot_name.get("value")) is not None:
                    lot_obj["name"] = lot_name
                else:
                    lot_name = None

            lot_cat = raw_lot.get("procurement_category")
            norm_lot_cat = normalize_procurement_category(
                lot_cat if isinstance(lot_cat, str) else None,
                ((lot_name or {}).get("value") or anchor_title_text or ""),
                subj_code_list,
            )
            if isinstance(lot_cat, str) and norm_lot_cat in VALID_PROCUREMENT_CATEGORIES:
                lot_obj["procurement_category"] = norm_lot_cat
            elif isinstance(lot_cat, str) and lot_cat in VALID_PROCUREMENT_CATEGORIES:
                lot_obj["procurement_category"] = lot_cat

            for mf in ("bid_bond", "document_fee"):
                if (mv := _verify_money(
                    doc, staged, raw_lot.get(f"{mf}_quote"), _hint_block(raw_lot, mf),
                    f"{lot_path}/{mf}", confidence, warnings,
                )) is not None:
                    lot_obj[mf] = mv
            if (mv := _verify_money(
                doc, staged, raw_lot.get("budget_quote"), _hint_block(raw_lot, "budget"),
                f"{lot_path}/budget", confidence, warnings,
                allow_unit_price=False, reject_total_investment=True,
            )) is not None:
                lot_obj["budget"] = mv

            lot_mp_scratch = _scratch_ctx(staged)
            if (lot_mp := _verify_money(
                doc, lot_mp_scratch, raw_lot.get("max_price_quote"), _hint_block(raw_lot, "max_price"),
                f"{lot_path}/max_price", confidence, warnings, allow_unit_price=False,
            )) is not None:
                if _is_implausible_unit_max_price(lot_mp, lot_obj.get("budget") or fact.get("budget")):
                    _warn(warnings, "UNVERIFIED_MODEL_UNIT_PRICE", f"{lot_path}/max_price",
                          f"标段最高限价 {lot_mp.get('value')} 远低于预算，疑似单价限价已忽略")
                else:
                    used_lmp = {ref for _, ref in evidence_links([lot_mp])}
                    staged.evidence.update({k: v for k, v in lot_mp_scratch.evidence.items() if k in used_lmp})
                    lot_obj["max_price"] = lot_mp
            title_str_lot = (
                (fact.get("title") or {}).get("value")
                or ((base_fact or {}).get("title") or {}).get("value")
                or ""
            )
            if _is_inflated_total_investment_budget(
                lot_obj.get("budget"), lot_obj.get("max_price") or fact.get("max_price"), title_str_lot
            ):
                lot_obj.pop("budget", None)
                _warn(warnings, "UNVERIFIED_MODEL_TOTAL_INVESTMENT", f"{lot_path}/budget",
                      "附属服务类标段候选预算显著高于最高限价，疑似母项目总投资已忽略")

            eval_m = raw_lot.get("evaluation_method")
            if isinstance(eval_m, str) and eval_m in VALID_EVALUATION_METHODS:
                lot_obj["evaluation_method"] = eval_m

            if isinstance(raw_lot.get("consortium_allowed"), bool):
                lot_obj["consortium_allowed"] = raw_lot["consortium_allowed"]

            if isinstance(raw_lot.get("authorization_required"), bool):
                auth_val = raw_lot["authorization_required"]
                if auth_val and not _OEM_AUTH_POSITIVE_RE.search(doc_full_text):
                    _warn(warnings, "UNVERIFIED_MODEL_AUTH_FLAG", f"{lot_path}/authorization_required",
                          "未检出明确的原厂/制造商授权或原厂质保承诺依据，已重置 authorization_required=false")
                    auth_val = False
                lot_obj["authorization_required"] = auth_val

            published_at_dt = _parse_iso_dt((fact.get("published_at") or (base_fact or {}).get("published_at") or {}).get("value"))
            if (deadlines := _verify_lot_deadlines(
                doc, staged, lot_key, raw_lot.get("deadlines"), lot_path, confidence, warnings,
                published_at_dt=published_at_dt,
            )):
                lot_obj["deadlines"] = deadlines

            if (items := _verify_lot_items(
                doc, staged, lot_key, raw_lot.get("items"), lot_path, confidence, warnings
            )):
                lot_obj["items"] = items

            if (reqs := _verify_lot_requirements(
                doc, staged, lot_key, raw_lot.get("requirements"), lot_path, confidence, warnings,
                notice_type=notice_type,
            )):
                lot_obj["requirements"] = reqs

            if (cond := _verify_lot_conditions(
                doc, staged, raw_lot.get("conditions"), lot_path, confidence, warnings,
                notice_type=notice_type,
            )) is not None:
                lot_obj["conditions"] = cond

            bid_results: list[dict] = []
            raw_results = raw_lot.get("bid_results")
            if isinstance(raw_results, list):
                for br_idx, raw_br in enumerate(raw_results):
                    if not isinstance(raw_br, dict):
                        continue
                    br_path = f"{lot_path}/bid_results/{br_idx}"
                    bidder_quote, bidder_hb = _unwrap_quote(
                        raw_br.get("bidder_quote"), _hint_block(raw_br, "bidder")
                    )
                    if bidder_quote is None:
                        continue
                    if PENDING_RE.search(bidder_quote):
                        if notice_type in ("award", "candidate"):
                            fact["result_details_pending"] = True
                            _warn(warnings, "RESULT_DETAILS_PENDING", f"{br_path}/bidder",
                                  "结果主体标注为详见附件，未伪造组织实体")
                        continue

                    bidder = _verify_org(
                        doc, staged, raw_br.get("bidder_quote"), bidder_hb,
                        raw_br.get("bidder_uscc_quote"), _hint_block(raw_br, "bidder_uscc"),
                        f"{br_path}/bidder", confidence, warnings,
                    )
                    if bidder is None:
                        continue

                    raw_stage = raw_br.get("stage")
                    if notice_type == "candidate":
                        stage = "candidate"
                    elif notice_type == "award":
                        stage = "award"
                    elif raw_stage in ("opening", "candidate", "award"):
                        stage = raw_stage
                    else:
                        stage = "award"

                    entry: dict = {
                        "id": staged.new_id("bdr", lot_key, str(len(bid_results)), bidder["name_raw"]),
                        "stage": stage,
                        "bidder": bidder,
                    }

                    result_kind = raw_br.get("result_kind")
                    if result_kind in VALID_RESULT_KINDS:
                        entry["result_kind"] = result_kind

                    rank = raw_br.get("rank")
                    if isinstance(rank, int) and not isinstance(rank, bool) and rank >= 1:
                        entry["rank"] = rank

                    # 严格语义约束：候选人永不标 is_winner=True；框架入围永不标 is_winner=True
                    if stage == "candidate":
                        pass
                    elif entry.get("result_kind") == "framework_shortlist":
                        entry["is_winner"] = False
                    elif isinstance(raw_br.get("is_winner"), bool):
                        entry["is_winner"] = raw_br["is_winner"]
                    elif stage == "award":
                        entry["is_winner"] = True

                    if raw_br.get("price_quote") is not None:
                        price_unit_flags: list[bool] = []
                        price = _verify_money(
                            doc, staged, raw_br.get("price_quote"), _hint_block(raw_br, "price"),
                            f"{br_path}/price", confidence, warnings,
                            unit_rate_flag=price_unit_flags,
                        )
                        if price is not None:
                            entry["price"] = price
                            is_unit_price = bool(price_unit_flags and price_unit_flags[0])
                            price_kind = "unit" if is_unit_price else raw_br.get("price_kind")
                            if price_kind in VALID_PRICE_KINDS:
                                entry["price_kind"] = price_kind
                                entry["price_kind_prov"] = price["prov"]

                    raw_members = raw_br.get("consortium_member_quotes")
                    if isinstance(raw_members, list):
                        members: list[dict] = []
                        seen_member_names: set[str] = set()
                        for m_idx, raw_member in enumerate(raw_members):
                            m_quote, m_hb = _unwrap_quote(raw_member, _hint_block(raw_br, "consortium_member"))
                            if m_quote is None:
                                continue
                            if PENDING_RE.search(m_quote):
                                if notice_type in ("award", "candidate"):
                                    fact["result_details_pending"] = True
                                    _warn(warnings, "RESULT_DETAILS_PENDING",
                                          f"{br_path}/consortium_members/{m_idx}",
                                          "联合体成员标注为详见附件，未伪造组织实体")
                                continue
                            m_stripped = ORG_LABEL_PREFIX_RE.sub("", m_quote).strip()
                            m_span = verify_quote_span(doc, m_stripped, hint_block=m_hb) if m_stripped else None
                            if m_span is None and m_stripped != m_quote:
                                m_span = verify_quote_span(doc, m_quote, hint_block=m_hb)
                            if m_span is None:
                                _warn(warnings, "UNVERIFIED_MODEL_QUOTE",
                                      f"{br_path}/consortium_members/{m_idx}",
                                      f"模型候选联合体成员未在原文逐字命中：{m_quote!r}")
                                continue
                            if m_span.text in seen_member_names:
                                continue
                            seen_member_names.add(m_span.text)
                            members.append(staged.org(m_span, confidence=confidence, method="model"))
                        if members:
                            entry["consortium_members"] = members

                    if (awarded_items := _verify_awarded_items(
                        doc, staged, raw_br.get("awarded_items"), br_path, confidence, warnings
                    )):
                        entry["awarded_items"] = awarded_items

                    bid_results.append(entry)

            if bid_results:
                lot_obj["bid_results"] = _fold_same_rank_candidate_consortiums_facts(bid_results)
            lots.append(lot_obj)

    fact["lots"] = lots or [{"lot_key": "1"}]
    if isinstance(fact.get("amendment"), dict) and not fact["amendment"].get("changes"):
        if syn_changes := _synthesize_llm_amendment_changes(fact, staged):
            fact["amendment"]["changes"] = syn_changes

    if (flex_attrs := _verify_flexible_attributes(
        doc, staged, candidate.get("flexible_attributes"), confidence, warnings
    )):
        fact["flexible_attributes"] = flex_attrs

    if (sem_tags := _verify_semantic_tags(
        doc, staged, candidate.get("semantic_tags"), confidence, warnings
    )):
        fact["semantic_tags"] = sem_tags

    if (search_kws := _verify_search_keywords(
        doc, staged, candidate.get("search_keywords"), confidence, warnings
    )):
        fact["search_keywords"] = search_kws

    if (dec_brief := _verify_decision_brief(
        doc, staged, candidate.get("decision_brief"), fact, base_fact,
        anchor_title_text, anchor_title_locator, confidence, warnings,
    )) is not None:
        fact["decision_brief"] = dec_brief

    if not enrichment_mode:
        missing_required = False
        if "title" not in fact:
            missing_required = True
            _warn(warnings, "MISSING_REQUIRED_FIELD", "/title", "公告缺少通过逐字核验的标题，已丢弃该候选事实")
        if notice_type == "contract" and "contract" not in fact:
            missing_required = True
            _warn(warnings, "MISSING_REQUIRED_FIELD", "/contract", "合同公告缺少完整的已核验合同主体与金额，已丢弃该候选事实")
        if notice_type in ("amendment", "clarification") and "amendment" not in fact:
            missing_required = True
            _warn(warnings, "MISSING_REQUIRED_FIELD", "/amendment", "更正或澄清公告缺少关联原文参照，已丢弃该候选事实")
        if notice_type in ("award", "candidate"):
            has_bid_results = any(lot.get("bid_results") for lot in fact["lots"])
            if not has_bid_results and fact.get("result_details_pending") is not True:
                missing_required = True
                _warn(warnings, "MISSING_REQUIRED_FIELD", "/lots", "结果或候选人公告未核验到有效投标结果且未标注详见附件，已丢弃该候选事实")

        if missing_required:
            res.warnings.extend(warnings)
            return res

    used_refs = {ref for _, ref in evidence_links([fact])}
    ctx.evidence.update({k: v for k, v in staged.evidence.items() if k in used_refs})
    if warnings:
        if not enrichment_mode:
            fact["quality"] = {"status": "warning", "warnings": list(warnings)}
        res.warnings.extend(warnings)

    res.facts.append(fact)
    return res


_JUNK_PROJECT_CODES_MERGE = frozenset({
    "/", "-", "—", "--", "无", "暂无", "空", "不详", "见附件", "详见附件", "无编号", "暂无编号", "未编号", "null", "none", "n/a", "na",
})


def _is_junk_project_code_merge(val: object) -> bool:
    if not isinstance(val, dict):
        return True
    raw = val.get("value")
    if not isinstance(raw, str):
        return True
    s = raw.strip()
    if not s or s.lower() in _JUNK_PROJECT_CODES_MERGE or _HEADER_CODE_NOISE_RE.fullmatch(re.sub(r"\s+", "", s)):
        return True
    if not re.search(r"[A-Za-z0-9]", s):
        return True
    return len(re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]", "", s)) < 4


_PLACEHOLDER_INHERIT_FIELDS = (
    "consortium_allowed",
    "deadlines",
    "requirements",
    "evaluation_method",
    "authorization_required",
    "procurement_category",
)


def _is_unconfirmed_placeholder_lot(lot: object) -> bool:
    """Return True when deterministic rules emitted only a default placeholder lot without lot-specific identity, money, items, or results."""
    if not isinstance(lot, dict):
        return False
    lkey = str(lot.get("lot_key") or "").strip()
    if lkey not in ("1", "默认", "01", "第一包", "包1", "标段1"):
        return False
    return not any(
        lot.get(k)
        for k in ("name", "budget", "max_price", "items", "bid_results", "ending")
    )


def _merge_expanded_tender_lots(
    base_lots: list[dict],
    llm_lots: list[dict],
    notice_type: object,
    llm_notice_type: object,
) -> list[dict] | None:
    """Expand a single deterministic placeholder lot into >= 2 verified LLM tender/prequalification lots when valid."""
    if (
        notice_type not in ("tender", "prequalification")
        or (llm_notice_type is not None and llm_notice_type != notice_type)
        or len(base_lots) != 1
        or not _is_unconfirmed_placeholder_lot(base_lots[0])
    ):
        return None
    placeholder = base_lots[0]
    seen_keys: set[str] = set()
    valid_lots: list[dict] = []
    for raw_lot in llm_lots:
        if not isinstance(raw_lot, dict):
            continue
        raw_key = raw_lot.get("lot_key")
        if not isinstance(raw_key, str) or not raw_key.strip():
            continue
        lkey = raw_key.strip()
        if is_footnote_or_junk_lot_key(lkey) or lkey in seen_keys:
            continue
        seen_keys.add(lkey)
        lot_copy = copy.deepcopy(raw_lot)
        lot_copy["lot_key"] = lkey
        lot_copy.pop("bid_results", None)
        lot_copy.pop("ending", None)
        valid_lots.append(lot_copy)
    if len(valid_lots) < 2:
        return None
    substantive = sum(
        1
        for lot in valid_lots
        if any(
            lot.get(k)
            for k in (
                "name",
                "budget",
                "max_price",
                "items",
                "bid_bond",
                "document_fee",
                "deadlines",
                "requirements",
                "conditions",
            )
        )
    )
    if substantive < 2:
        return None
    for lot in valid_lots:
        ph_ddls = placeholder.get("deadlines")
        if isinstance(ph_ddls, list) and ph_ddls:
            if not lot.get("deadlines"):
                lot["deadlines"] = copy.deepcopy(ph_ddls)
            elif isinstance(lot["deadlines"], list):
                existing_types = {
                    d.get("type") for d in lot["deadlines"] if isinstance(d, dict) and d.get("type")
                }
                for d in ph_ddls:
                    if isinstance(d, dict) and d.get("type") and d["type"] not in existing_types:
                        lot["deadlines"].append(copy.deepcopy(d))
                        existing_types.add(d["type"])
        ph_cond = placeholder.get("conditions")
        if isinstance(ph_cond, dict) and ph_cond:
            if not isinstance(lot.get("conditions"), dict):
                lot["conditions"] = copy.deepcopy(ph_cond)
            else:
                for ck, cv in ph_cond.items():
                    if ck not in lot["conditions"]:
                        lot["conditions"][ck] = copy.deepcopy(cv)
        for inherit_field in _PLACEHOLDER_INHERIT_FIELDS:
            if inherit_field in ("deadlines",):
                continue
            if inherit_field in placeholder and (
                inherit_field not in lot
                or (isinstance(lot.get(inherit_field), list) and not lot[inherit_field])
            ):
                lot[inherit_field] = copy.deepcopy(placeholder[inherit_field])
    return valid_lots


def merge_verified_fact(
    base_fact: dict,
    base_evidence: dict[str, dict],
    llm_fact: dict,
    llm_evidence: dict[str, dict],
    *,
    doc: Document | None = None,
) -> tuple[dict, dict[str, dict], list[str]]:
    """把已逐字核验的 LLM 增强字段安全合入确定性规则事实。

    规则不变式：
      - 绝不覆盖确定性规则已提取出的合法字段、标包元数据与 notice_type（除非为明确废标/终止或更正重判）；
      - 仅在缺失或为垃圾占位时补充标量、组织、USCC、联系人、主题品类、标包元数据以及 award/candidate 的 bid_results；
      - 清理与当前标题/原文规则冲突的旧主体品类污染；
      - 自动清除已被补齐的 NO_RESULT / MISSING_KEY_FIELD 告警；
      - 最终证据字典严格裁剪到合并后事实引用的 ev_ 集合，杜绝孤儿证据。
    """
    merged = copy.deepcopy(base_fact)
    fields_added: list[str] = []
    notice_type = merged.get("notice_type")
    llm_notice_type = llm_fact.get("notice_type")
    if (
        isinstance(llm_notice_type, str)
        and llm_notice_type != notice_type
    ):
        if (
            notice_type in ("amendment", "clarification", "tender")
            and llm_notice_type in ("termination", "failure")
            and isinstance(llm_fact.get("ending"), dict)
        ):
            merged["notice_type"] = llm_notice_type
            merged["ending"] = copy.deepcopy(llm_fact["ending"])
            merged.pop("amendment", None)
            notice_type = llm_notice_type
            fields_added.append("notice_type")
        elif (
            notice_type == "tender"
            and llm_notice_type in ("amendment", "clarification")
            and isinstance(llm_fact.get("amendment"), dict)
        ):
            merged["notice_type"] = llm_notice_type
            merged["amendment"] = copy.deepcopy(llm_fact["amendment"])
            notice_type = llm_notice_type
            fields_added.append("notice_type")
    if (
        notice_type in ("amendment", "clarification")
        and isinstance(merged.get("amendment"), dict)
        and isinstance(llm_fact.get("amendment"), dict)
    ):
        base_amd = merged["amendment"]
        llm_amd = llm_fact["amendment"]
        if "summary" not in base_amd and isinstance(llm_amd.get("summary"), dict):
            base_amd["summary"] = copy.deepcopy(llm_amd["summary"])
            fields_added.append("amendment.summary")
        llm_changes = llm_amd.get("changes")
        if isinstance(llm_changes, list) and llm_changes:
            base_changes = list(base_amd.get("changes") or [])
            seen_ch = {
                (ch.get("field_path"), json.dumps(ch.get("after"), sort_keys=True, ensure_ascii=False))
                for ch in base_changes
                if isinstance(ch, dict)
            }
            added_ch = False
            for ch in llm_changes:
                if not isinstance(ch, dict):
                    continue
                ck = (ch.get("field_path"), json.dumps(ch.get("after"), sort_keys=True, ensure_ascii=False))
                if ck in seen_ch:
                    continue
                seen_ch.add(ck)
                base_changes.append(copy.deepcopy(ch))
                added_ch = True
            if added_ch:
                base_amd["changes"] = base_changes
                fields_added.append("amendment.changes")

    for field in _MERGEABLE_SCALAR_FIELDS:
        if field not in merged and field in llm_fact:
            merged[field] = copy.deepcopy(llm_fact[field])
            fields_added.append(field)
        elif (
            field == "project_code"
            and field in merged
            and field in llm_fact
            and _is_junk_project_code_merge(merged.get("project_code"))
            and not _is_junk_project_code_merge(llm_fact.get("project_code"))
        ):
            merged[field] = copy.deepcopy(llm_fact[field])
            fields_added.append(field)

    if notice_type in ("award", "candidate") and "award_amount" not in merged and "award_amount" in llm_fact:
        merged["award_amount"] = copy.deepcopy(llm_fact["award_amount"])
        fields_added.append("award_amount")

    for org_field in _MERGEABLE_ORG_FIELDS:
        if org_field not in merged and org_field in llm_fact:
            merged[org_field] = copy.deepcopy(llm_fact[org_field])
            fields_added.append(org_field)
        elif (
            org_field in merged
            and org_field in llm_fact
            and isinstance(merged[org_field], dict)
            and isinstance(llm_fact[org_field], dict)
            and _is_junk_org_placeholder(merged[org_field].get("name_raw"))
            and not _is_junk_org_placeholder(llm_fact[org_field].get("name_raw"))
        ):
            merged[org_field] = copy.deepcopy(llm_fact[org_field])
            fields_added.append(org_field)
        elif (
            org_field in merged
            and org_field in llm_fact
            and isinstance(merged[org_field], dict)
            and isinstance(llm_fact[org_field], dict)
            and "uscc" not in merged[org_field]
            and "uscc" in llm_fact[org_field]
            and "uscc_prov" in llm_fact[org_field]
            and merged[org_field].get("name_raw") == llm_fact[org_field].get("name_raw")
        ):
            merged[org_field]["uscc"] = llm_fact[org_field]["uscc"]
            merged[org_field]["uscc_prov"] = copy.deepcopy(llm_fact[org_field]["uscc_prov"])
            fields_added.append(f"{org_field}.uscc")

    if not merged.get("contacts") and llm_fact.get("contacts"):
        merged["contacts"] = copy.deepcopy(llm_fact["contacts"])
        fields_added.append("contacts")

    if not merged.get("flexible_attributes") and llm_fact.get("flexible_attributes"):
        merged["flexible_attributes"] = copy.deepcopy(llm_fact["flexible_attributes"])
        fields_added.append("flexible_attributes")

    if not merged.get("semantic_tags") and llm_fact.get("semantic_tags"):
        merged["semantic_tags"] = copy.deepcopy(llm_fact["semantic_tags"])
        fields_added.append("semantic_tags")

    if llm_fact.get("search_keywords"):
        existing_kws = merged.get("search_keywords")
        all_model_kws = isinstance(existing_kws, list) and all(
            isinstance(x, dict) and (x.get("prov") or {}).get("method") == "model" for x in existing_kws
        )
        if not existing_kws or (all_model_kws and len(llm_fact["search_keywords"]) > len(existing_kws)):
            merged["search_keywords"] = copy.deepcopy(llm_fact["search_keywords"])
            fields_added.append("search_keywords")

    if isinstance(llm_fact.get("decision_brief"), dict):
        existing_brief = merged.get("decision_brief")
        is_model_brief = (
            isinstance(existing_brief, dict)
            and (existing_brief.get("prov") or {}).get("method") == "model"
        )
        if "decision_brief" not in merged or (
            is_model_brief
            and len(llm_fact["decision_brief"].get("summary", "")) > len(existing_brief.get("summary", ""))
        ):
            merged["decision_brief"] = copy.deepcopy(llm_fact["decision_brief"])
            fields_added.append("decision_brief")

    # Enrich missing contract metadata sub-fields without overwriting deterministic contract fields.
    if (
        notice_type == "contract"
        and isinstance(merged.get("contract"), dict)
        and isinstance(llm_fact.get("contract"), dict)
    ):
        base_ctr = merged["contract"]
        llm_ctr = llm_fact["contract"]
        for cf in ("signed_at", "code", "name"):
            if cf not in base_ctr and cf in llm_ctr:
                base_ctr[cf] = copy.deepcopy(llm_ctr[cf])
                fields_added.append(f"contract.{cf}")
        cand_start = base_ctr.get("term_start") or llm_ctr.get("term_start")
        cand_end = base_ctr.get("term_end") or llm_ctr.get("term_end")
        terms_ok = True
        if cand_start is not None and cand_end is not None:
            ts = datetime.fromisoformat(cand_start["value"].replace("Z", "+00:00"))
            te = datetime.fromisoformat(cand_end["value"].replace("Z", "+00:00"))
            terms_ok = ts <= te
        if terms_ok:
            if "term_start" not in base_ctr and "term_start" in llm_ctr:
                base_ctr["term_start"] = copy.deepcopy(llm_ctr["term_start"])
                fields_added.append("contract.term_start")
            if "term_end" not in base_ctr and "term_end" in llm_ctr:
                base_ctr["term_end"] = copy.deepcopy(llm_ctr["term_end"])
                fields_added.append("contract.term_end")

    # Subject categories: prune blocked legacy bleed on base_fact, then union-merge verified LLM categories
    # (including /body) onto valid base categories without losing cross-domain recall, capped at 5.
    title_obj = merged.get("title") if isinstance(merged.get("title"), dict) else None
    title_val = title_obj.get("value") if title_obj else None
    title_ev_id = (title_obj.get("prov") or {}).get("evidence_ref") if title_obj else None
    title_locator = (
        base_evidence[title_ev_id].get("locator")
        if isinstance(title_ev_id, str) and title_ev_id in base_evidence
        else None
    )
    existing_raw_cats = list(merged.get("subject_categories") or [])
    merged_cats: list[dict] = []
    pruned_any_cat = False
    for existing in existing_raw_cats:
        ec = existing.get("category") if isinstance(existing, dict) else None
        ec_code = ec.get("code", "") if isinstance(ec, dict) else ""
        ex_quote = ""
        ex_ev_ref = ((existing.get("prov") or {}).get("evidence_ref") if isinstance(existing, dict) else None)
        ex_ev_obj = (base_evidence.get(ex_ev_ref) if isinstance(ex_ev_ref, str) else None)
        if doc is not None and isinstance(ex_ev_obj, dict) and "locator" in ex_ev_obj:
            try:
                ex_quote = doc.quote(ex_ev_obj["locator"])
            except Exception:
                ex_quote = ""
        if ec_code == "medical_equipment" and is_blocked_medical_title(title_val or "", ex_quote):
            pruned_any_cat = True
            continue
        if ec_code == "medical_consumables" and _is_blocked_medical_consumables_title(title_val or "", ex_quote):
            pruned_any_cat = True
            continue
        if ec_code == "it_software" and _is_blocked_it_software_title(title_val or "", ex_quote):
            pruned_any_cat = True
            continue
        if ec_code == "security_weak_current" and _is_blocked_security_weak_current_title(title_val or "", ex_quote):
            pruned_any_cat = True
            continue
        merged_cats.append(existing)

    added_any_cat = False
    if llm_fact.get("subject_categories"):
        seen_codes: set[tuple[str, str, str]] = set()
        seen_code_names: set[str] = set()
        for existing in merged_cats:
            if isinstance(existing, dict) and isinstance(existing.get("category"), dict):
                ec = existing["category"]
                seen_codes.add((ec.get("scheme", ""), ec.get("scheme_version", ""), ec.get("code", "")))
                if isinstance(ec.get("code"), str):
                    seen_code_names.add(ec["code"])
        for item in llm_fact["subject_categories"]:
            if len(merged_cats) >= 5:
                break
            if not isinstance(item, dict):
                continue
            cat = item.get("category")
            prov = item.get("prov")
            if not isinstance(cat, dict) or not isinstance(prov, dict):
                continue
            code_str = cat.get("code", "")
            key = (cat.get("scheme", ""), cat.get("scheme_version", ""), code_str)
            if key in seen_codes or code_str in seen_code_names or code_str not in SUBJECT_CATEGORY_CODES:
                continue
            ev_ref = prov.get("evidence_ref")
            ev_obj = llm_evidence.get(ev_ref) if isinstance(ev_ref, str) else None
            if ev_obj is None:
                continue
            source_field = item.get("source_field")
            quoted = ""
            if source_field == "/body":
                if doc is not None:
                    try:
                        quoted = doc.quote(ev_obj["locator"])
                    except Exception:
                        continue
                    if not isinstance(quoted, str) or not quoted.strip():
                        continue
            else:
                if not isinstance(title_val, str) or not title_val:
                    continue
                if not _locator_within_title(ev_obj.get("locator") or {}, title_locator):
                    continue
                if doc is not None:
                    try:
                        quoted = doc.quote(ev_obj["locator"])
                    except Exception:
                        continue
                    if quoted not in title_val:
                        continue
                elif llm_fact.get("title", {}).get("value") != title_val:
                    continue
            if code_str == "medical_equipment" and is_blocked_medical_title(title_val or "", quoted):
                continue
            if code_str == "medical_consumables" and _is_blocked_medical_consumables_title(title_val or "", quoted):
                continue
            if code_str == "it_software" and _is_blocked_it_software_title(title_val or "", quoted):
                continue
            if code_str == "security_weak_current" and _is_blocked_security_weak_current_title(title_val or "", quoted):
                continue
            if code_str == "office_supplies" and _is_blocked_office_supplies_title(title_val or "", quoted):
                continue
            if _body_cat_blocked_by_primary_title(code_str, source_field, title_val or "", quoted):
                continue
            seen_codes.add(key)
            seen_code_names.add(code_str)
            merged_cats.append(copy.deepcopy(item))
            added_any_cat = True
    if pruned_any_cat or added_any_cat:
        if merged_cats:
            merged["subject_categories"] = merged_cats
        else:
            merged.pop("subject_categories", None)
        fields_added.append("subject_categories")

    # Merge missing lot-level metadata (deadlines, items, requirements, conditions, lot budgets, etc.)
    # onto matching lot_key without overwriting any deterministic lot field or sub-field.
    base_lots = merged.get("lots") or []
    llm_lots = llm_fact.get("lots") or []
    lot_meta_added: set[str] = set()
    expanded_lots = _merge_expanded_tender_lots(
        base_lots,
        llm_lots,
        notice_type,
        llm_fact.get("notice_type"),
    )
    if expanded_lots is not None:
        merged["lots"] = expanded_lots
        base_lots = expanded_lots
        fields_added.append("lots")
    else:
        block_lot_money_graft = len(llm_lots) > len(base_lots)
        base_by_key = {
            lot["lot_key"]: lot for lot in base_lots if isinstance(lot, dict) and "lot_key" in lot
        }
        base_by_canon: dict[str, dict] = {}
        for lot in base_lots:
            if isinstance(lot, dict) and "lot_key" in lot:
                ck = _canonicalize_llm_lot_key(lot["lot_key"], "")
                if ck and ck not in base_by_canon:
                    base_by_canon[ck] = lot
        for llm_lot in llm_lots:
            if not isinstance(llm_lot, dict):
                continue
            lkey = llm_lot.get("lot_key")
            target_lot = base_by_key.get(lkey)
            if target_lot is None:
                c_lkey = _canonicalize_llm_lot_key(lkey, "")
                if c_lkey:
                    target_lot = base_by_canon.get(c_lkey)
            if target_lot is None:
                continue
            for lf in _MERGEABLE_LOT_FIELDS:
                if lf not in llm_lot:
                    continue
                if block_lot_money_graft and lf in ("budget", "max_price", "bid_bond", "document_fee"):
                    continue
                if lf == "conditions":
                    llm_cond = llm_lot["conditions"]
                    if not isinstance(llm_cond, dict) or not llm_cond:
                        continue
                    if "conditions" not in target_lot or not isinstance(target_lot["conditions"], dict):
                        cleaned_cond = {
                            k: copy.deepcopy(v) for k, v in llm_cond.items()
                            if not (k == "consortium_terms" and (
                                notice_type in _NON_ELIGIBILITY_NOTICE_TYPES
                                or _is_winning_consortium_roster(v.get("value") if isinstance(v, dict) else v)
                            ))
                        }
                        if cleaned_cond:
                            target_lot["conditions"] = cleaned_cond
                            lot_meta_added.add("lots.conditions")
                    else:
                        cond_added = False
                        for ck, cv in llm_cond.items():
                            if ck == "consortium_terms" and (
                                notice_type in _NON_ELIGIBILITY_NOTICE_TYPES
                                or _is_winning_consortium_roster(cv.get("value") if isinstance(cv, dict) else cv)
                            ):
                                continue
                            if ck not in target_lot["conditions"]:
                                target_lot["conditions"][ck] = copy.deepcopy(cv)
                                cond_added = True
                        if cond_added:
                            lot_meta_added.add("lots.conditions")
                elif lf == "deadlines":
                    llm_ddls = llm_lot["deadlines"]
                    if not isinstance(llm_ddls, list) or not llm_ddls:
                        continue
                    if not target_lot.get("deadlines"):
                        target_lot["deadlines"] = copy.deepcopy(llm_ddls)
                        lot_meta_added.add("lots.deadlines")
                    elif isinstance(target_lot["deadlines"], list):
                        existing_types = {
                            d.get("type") for d in target_lot["deadlines"] if isinstance(d, dict) and d.get("type")
                        }
                        ddl_added = False
                        for d in llm_ddls:
                            if isinstance(d, dict) and d.get("type") and d["type"] not in existing_types:
                                target_lot["deadlines"].append(copy.deepcopy(d))
                                existing_types.add(d["type"])
                                ddl_added = True
                        if ddl_added:
                            lot_meta_added.add("lots.deadlines")
                elif lf == "requirements":
                    if notice_type in _STRICT_NON_ELIGIBILITY_NOTICE_TYPES:
                        continue
                    llm_list = [
                        r for r in (llm_lot[lf] if isinstance(llm_lot[lf], list) else [])
                        if isinstance(r, dict) and not _is_disqualification_reason((r.get("text") or {}).get("value"))
                    ]
                    if not llm_list:
                        continue
                    if not target_lot.get(lf):
                        target_lot[lf] = copy.deepcopy(llm_list)
                        lot_meta_added.add(f"lots.{lf}")
                elif lf == "items":
                    llm_list = llm_lot[lf]
                    if not isinstance(llm_list, list) or not llm_list:
                        continue
                    if not target_lot.get(lf):
                        target_lot[lf] = copy.deepcopy(llm_list)
                        lot_meta_added.add(f"lots.{lf}")
                elif lf not in target_lot:
                    target_lot[lf] = copy.deepcopy(llm_lot[lf])
                    lot_meta_added.add(f"lots.{lf}")

            # Enrich missing awarded_items, price, and bidder.uscc on existing deterministic bid_results
            # matched by (stage, bidder.name_raw).
            if isinstance(target_lot.get("bid_results"), list) and isinstance(llm_lot.get("bid_results"), list):
                llm_br_by_bidder: dict[tuple[str, str], dict] = {}
                for lbr in llm_lot["bid_results"]:
                    if not isinstance(lbr, dict):
                        continue
                    bname = (lbr.get("bidder") or {}).get("name_raw") if isinstance(lbr.get("bidder"), dict) else None
                    stage = lbr.get("stage")
                    if isinstance(bname, str) and isinstance(stage, str):
                        llm_br_by_bidder.setdefault((stage, bname), lbr)
                if llm_br_by_bidder:
                    for tbr in target_lot["bid_results"]:
                        if not isinstance(tbr, dict):
                            continue
                        if tbr.get("awarded_items"):
                            tbr["awarded_items"] = _clean_awarded_items_brands(tbr["awarded_items"])
                        bname = (tbr.get("bidder") or {}).get("name_raw") if isinstance(tbr.get("bidder"), dict) else None
                        stage = tbr.get("stage")
                        if not (isinstance(bname, str) and isinstance(stage, str)):
                            continue
                        match_lbr = llm_br_by_bidder.get((stage, bname))
                        if not isinstance(match_lbr, dict):
                            continue
                        if not tbr.get("awarded_items") and match_lbr.get("awarded_items"):
                            cleaned_mi = _clean_awarded_items_brands(match_lbr["awarded_items"])
                            if cleaned_mi:
                                tbr["awarded_items"] = cleaned_mi
                                lot_meta_added.add("lots.bid_results.awarded_items")
                        if "price" not in tbr and isinstance(match_lbr.get("price"), dict):
                            tbr["price"] = copy.deepcopy(match_lbr["price"])
                            if isinstance(match_lbr.get("price_kind"), str):
                                tbr["price_kind"] = match_lbr["price_kind"]
                            if isinstance(match_lbr.get("price_kind_prov"), dict):
                                tbr["price_kind_prov"] = copy.deepcopy(match_lbr["price_kind_prov"])
                            lot_meta_added.add("lots.bid_results.price")
                        t_bidder = tbr.get("bidder")
                        l_bidder = match_lbr.get("bidder")
                        if (
                            isinstance(t_bidder, dict)
                            and isinstance(l_bidder, dict)
                            and "uscc" not in t_bidder
                            and "uscc" in l_bidder
                            and "uscc_prov" in l_bidder
                        ):
                            t_bidder["uscc"] = l_bidder["uscc"]
                            t_bidder["uscc_prov"] = copy.deepcopy(l_bidder["uscc_prov"])
                            lot_meta_added.add("lots.bid_results.bidder.uscc")
    base_by_key = {
        lot["lot_key"]: lot for lot in base_lots if isinstance(lot, dict) and "lot_key" in lot
    }
    for lf in sorted(lot_meta_added):
        fields_added.append(lf)

    # Fill bid_results / result_details_pending ONLY when base_fact lacks valid results
    # (missing OR only junk table-header placeholders like "名称"/"投标人名称") on award/candidate notices,
    # while NEVER overwriting valid deterministic lot-level fields (ending, conditions, budget, deadlines, etc.).
    if notice_type in ("award", "candidate"):
        base_has_valid_results = any(
            isinstance(lot, dict)
            and any(
                isinstance(br, dict)
                and not _is_junk_org_placeholder((br.get("bidder") or {}).get("name_raw"))
                for br in (lot.get("bid_results") or [])
            )
            for lot in base_lots
        )
        llm_has_results = any(isinstance(lot, dict) and lot.get("bid_results") for lot in llm_lots)
        # Also allow expanding a collapsed single-"1" award/candidate into >=2 distinct verified LLM lots
        # when the LLM partitions more lots and preserves every deterministic rule-verified bidder.
        base_is_collapsed_single = (
            len(base_lots) == 1
            and isinstance(base_lots[0], dict)
            and str(base_lots[0].get("lot_key") or "").strip() in ("1", "01", "默认", "第一包", "包1", "标段1")
            and sum(1 for l in llm_lots if isinstance(l, dict) and l.get("bid_results")) >= 2
        )
        base_bidder_names = {
            _canon.clean_org_name((br.get("bidder") or {}).get("name_raw")) or ((br.get("bidder") or {}).get("name_raw") or "").strip()
            for lot in base_lots if isinstance(lot, dict)
            for br in (lot.get("bid_results") or [])
            if isinstance(br, dict) and not _is_junk_org_placeholder((br.get("bidder") or {}).get("name_raw"))
        }
        llm_bidder_names = {
            _canon.clean_org_name((br.get("bidder") or {}).get("name_raw")) or ((br.get("bidder") or {}).get("name_raw") or "").strip()
            for lot in llm_lots if isinstance(lot, dict)
            for br in (lot.get("bid_results") or [])
            if isinstance(br, dict) and not _is_junk_org_placeholder((br.get("bidder") or {}).get("name_raw"))
        }
        can_expand_multilot = bool(
            base_has_valid_results
            and base_is_collapsed_single
            and base_bidder_names
            and base_bidder_names <= llm_bidder_names
        )
        if not base_has_valid_results or can_expand_multilot:
            if llm_has_results and llm_fact.get("notice_type") == notice_type:
                cleaned_lots = copy.deepcopy(llm_lots)
                valid_lots = True
                llm_has_winner = False
                for lot in cleaned_lots:
                    if not isinstance(lot, dict) or not lot.get("lot_key"):
                        valid_lots = False
                        break
                    if lot.get("ending") and any(br.get("is_winner") for br in lot.get("bid_results", [])):
                        valid_lots = False
                        break
                    for br in lot.get("bid_results", []):
                        if br.get("stage") != notice_type:
                            valid_lots = False
                            break
                        if notice_type == "candidate" and br.get("is_winner"):
                            valid_lots = False
                            break
                        if br.get("result_kind") == "framework_shortlist" and br.get("is_winner"):
                            valid_lots = False
                            break
                        if br.get("is_winner"):
                            llm_has_winner = True
                    if not valid_lots:
                        break
                base_has_ending = any(isinstance(lot, dict) and lot.get("ending") for lot in base_lots)
                if valid_lots and not (base_has_ending and llm_has_winner):
                    bare_placeholders = bool(base_lots) and all(
                        isinstance(lot, dict) and set(lot.keys()) == {"lot_key"} for lot in base_lots
                    )
                    if not base_lots or bare_placeholders or can_expand_multilot:
                        merged["lots"] = cleaned_lots
                        merged.pop("result_details_pending", None)
                        fields_added.append("lots.bid_results")
                    else:
                        added_any = False
                        for llm_lot in cleaned_lots:
                            brs = llm_lot.get("bid_results")
                            if not brs:
                                continue
                            lkey = llm_lot["lot_key"]
                            if lkey in base_by_key:
                                target_lot = base_by_key[lkey]
                                if target_lot.get("ending") and any(br.get("is_winner") for br in brs):
                                    continue
                                target_lot["bid_results"] = brs
                                added_any = True
                            else:
                                base_lots.append(llm_lot)
                                base_by_key[lkey] = llm_lot
                                added_any = True
                        if added_any:
                            merged["lots"] = base_lots
                            merged.pop("result_details_pending", None)
                            fields_added.append("lots.bid_results")
            elif not merged.get("result_details_pending") and llm_fact.get("result_details_pending") is True:
                merged["result_details_pending"] = True
                fields_added.append("result_details_pending")

    # Clean resolved quality warnings and maintain notice.schema.json invariants.
    existing_warnings = list((merged.get("quality") or {}).get("warnings") or [])
    if fields_added:
        kept_warnings: list[dict] = []
        for w in existing_warnings:
            if not isinstance(w, dict):
                continue
            code = w.get("code")
            fp = w.get("field_path")
            if "lots.bid_results" in fields_added and code in ("NO_RESULT", "RESULT_DETAILS_PENDING"):
                continue
            if "buyer" in fields_added and code == "MISSING_KEY_FIELD" and fp == "/buyer":
                continue
            if "budget" in fields_added and code == "MISSING_KEY_FIELD" and fp == "/budget":
                continue
            kept_warnings.append(w)
        if merged.get("result_details_pending") is True and not any(
            w.get("code") == "RESULT_DETAILS_PENDING" for w in kept_warnings
        ):
            kept_warnings.append({
                "code": "RESULT_DETAILS_PENDING",
                "field_path": "/result_details_pending",
                "message": "模型定位到正文标注结果详见附件",
            })
        if kept_warnings:
            prev_status = (merged.get("quality") or {}).get("status")
            merged["quality"] = {
                "status": "suspect" if prev_status == "suspect" else "warning",
                "warnings": kept_warnings,
            }
        else:
            merged.pop("quality", None)

    combined_ev = {**base_evidence, **llm_evidence}
    used_refs = {ref for _, ref in evidence_links([merged])}
    pruned_ev = {k: v for k, v in combined_ev.items() if k in used_refs}
    return merged, pruned_ev, fields_added


def _is_model_prov_obj(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    prov = obj.get("prov") if "prov" in obj else obj
    if not isinstance(prov, dict):
        return False
    ext = str(prov.get("extractor") or "")
    return prov.get("method") == "model" or ext.startswith("proc.llm-cleaner@")


def _clean_overlay_brand(val: object) -> dict | None:
    if not isinstance(val, dict) or not _is_model_prov_obj(val):
        return None
    raw = val.get("value")
    if not isinstance(raw, str) or _is_junk_brand(raw):
        return None
    return copy.deepcopy(val)


def extract_model_only_overlay(
    llm_fact: dict,
    base_fact: dict | None = None,
    *,
    doc: Document | None = None,
    llm_evidence: dict[str, dict] | None = None,
) -> dict:
    """Strip legacy deterministic rule fields from a historical LLM revision, retaining only clean model-sourced enrichments."""
    if not isinstance(llm_fact, dict):
        return {}
    overlay: dict = {}
    notice_type = (base_fact.get("notice_type") if isinstance(base_fact, dict) else None) or llm_fact.get("notice_type")
    llm_nt = llm_fact.get("notice_type")
    if isinstance(llm_nt, str):
        overlay["notice_type"] = llm_nt

    title_val = ""
    if isinstance(base_fact, dict) and isinstance(base_fact.get("title"), dict):
        title_val = str(base_fact["title"].get("value") or "")
    elif isinstance(llm_fact.get("title"), dict):
        title_val = str(llm_fact["title"].get("value") or "")

    for sf in (
        "project_code", "notice_code", "approval_code", "funding_source",
        "budget", "max_price", "award_amount", "published_at", "location",
    ):
        val = llm_fact.get(sf)
        if not isinstance(val, dict) or not _is_model_prov_obj(val):
            continue
        if sf == "project_code" and _is_junk_project_code_merge(val):
            continue
        if sf == "award_amount":
            aw_raw = str(val.get("raw") or "")
            if _AGENCY_FEE_CONTEXT_RE.search(aw_raw) and not _AWARD_MONEY_CONTEXT_RE.search(aw_raw):
                continue
            ev_ref = (val.get("prov") or {}).get("evidence_ref") if isinstance(val.get("prov"), dict) else None
            ev_obj = llm_evidence.get(ev_ref) if (isinstance(llm_evidence, dict) and isinstance(ev_ref, str)) else None
            if doc is not None and isinstance(ev_obj, dict) and _locator_is_agency_fee_context(doc, ev_obj.get("locator"), aw_raw):
                continue
        overlay[sf] = copy.deepcopy(val)

    base_mp = base_fact.get("max_price") if isinstance(base_fact, dict) else None
    if _is_inflated_total_investment_budget(overlay.get("budget"), overlay.get("max_price") or base_mp, title_val):
        overlay.pop("budget", None)

    for org_field in _MERGEABLE_ORG_FIELDS:
        val = llm_fact.get(org_field)
        if not isinstance(val, dict):
            continue
        name_raw = val.get("name_raw")
        if _is_junk_org_placeholder(name_raw) or (isinstance(name_raw, str) and is_junk_org_name(name_raw)):
            continue
        if _is_model_prov_obj(val):
            cleaned_org = copy.deepcopy(val)
            if "uscc" in cleaned_org and not _is_model_prov_obj(cleaned_org.get("uscc_prov")):
                cleaned_org.pop("uscc", None)
                cleaned_org.pop("uscc_prov", None)
            overlay[org_field] = cleaned_org
        elif (
            isinstance(base_fact, dict)
            and isinstance(base_fact.get(org_field), dict)
            and base_fact[org_field].get("name_raw") == name_raw
            and "uscc" in val
            and _is_model_prov_obj(val.get("uscc_prov"))
        ):
            overlay[org_field] = {
                "name_raw": name_raw,
                "prov": copy.deepcopy(base_fact[org_field]["prov"]),
                "uscc": val["uscc"],
                "uscc_prov": copy.deepcopy(val["uscc_prov"]),
            }

    raw_cat = llm_fact.get("procurement_category")
    norm_cat = normalize_procurement_category(raw_cat if isinstance(raw_cat, str) else None, title_val)
    if norm_cat in VALID_PROCUREMENT_CATEGORIES:
        overlay["procurement_category"] = norm_cat
    if isinstance(llm_fact.get("trading_system"), str) and llm_fact["trading_system"] in VALID_TRADING_SYSTEMS:
        overlay["trading_system"] = llm_fact["trading_system"]
    if isinstance(llm_fact.get("method"), str) and llm_fact["method"] in VALID_METHODS:
        overlay["method"] = llm_fact["method"]

    if isinstance(llm_fact.get("contacts"), list):
        kept_contacts = [
            copy.deepcopy(c)
            for c in llm_fact["contacts"]
            if isinstance(c, dict) and (_is_model_prov_obj(c.get("name")) or _is_model_prov_obj(c.get("phone")) or _is_model_prov_obj(c.get("email")))
        ]
        if kept_contacts:
            overlay["contacts"] = kept_contacts

    for list_field in ("flexible_attributes", "semantic_tags", "search_keywords", "subject_categories"):
        items = llm_fact.get(list_field)
        if not isinstance(items, list):
            continue
        kept_list = []
        for it in items:
            if not isinstance(it, dict) or not _is_model_prov_obj(it):
                continue
            if list_field == "semantic_tags":
                tag_val = it.get("value")
                if not isinstance(tag_val, str) or not tag_val.strip():
                    continue
                if "SME" in str(it.get("category") or "") and _is_title_leak_sme(tag_val):
                    continue
            elif list_field == "subject_categories":
                cat_obj = it.get("category") if isinstance(it.get("category"), dict) else {}
                cat_code = cat_obj.get("code", "")
                if cat_code == "medical_equipment" and is_blocked_medical_title(title_val):
                    continue
                if cat_code == "medical_consumables" and _is_blocked_medical_consumables_title(title_val):
                    continue
                if cat_code == "it_software" and _is_blocked_it_software_title(title_val):
                    continue
                if cat_code == "security_weak_current" and _is_blocked_security_weak_current_title(title_val):
                    continue
            kept_list.append(copy.deepcopy(it))
        if kept_list:
            overlay[list_field] = kept_list

    if isinstance(llm_fact.get("decision_brief"), dict) and _is_model_prov_obj(llm_fact["decision_brief"]):
        overlay["decision_brief"] = copy.deepcopy(llm_fact["decision_brief"])

    if isinstance(llm_fact.get("contract"), dict):
        ctr_out = {
            cf: copy.deepcopy(llm_fact["contract"][cf])
            for cf in ("signed_at", "code", "name", "term_start", "term_end")
            if isinstance(llm_fact["contract"].get(cf), dict) and _is_model_prov_obj(llm_fact["contract"][cf])
        }
        if ctr_out:
            overlay["contract"] = ctr_out

    if isinstance(llm_fact.get("ending"), dict) and _is_model_prov_obj(llm_fact["ending"].get("reason")):
        overlay["ending"] = copy.deepcopy(llm_fact["ending"])
    elif llm_fact.get("notice_type") in ("termination", "failure") and notice_type != llm_fact.get("notice_type"):
        # Avoid re-triggering notice_type flip when ending wasn't model-verified.
        overlay["notice_type"] = notice_type

    if isinstance(llm_fact.get("amendment"), dict):
        amd = llm_fact["amendment"]
        changes_out = [
            copy.deepcopy(c)
            for c in (amd.get("changes") or ())
            if isinstance(c, dict) and (_is_model_prov_obj(c) or _is_model_prov_obj(c.get("after")))
        ]
        has_summary = isinstance(amd.get("summary"), dict) and _is_model_prov_obj(amd["summary"])
        if has_summary or changes_out:
            amd_out: dict = {"amends_notice_ids": [], "changes": changes_out}
            if has_summary:
                amd_out["summary"] = copy.deepcopy(amd["summary"])
            if isinstance(amd.get("original_reference"), dict):
                amd_out["original_reference"] = copy.deepcopy(amd["original_reference"])
            overlay["amendment"] = amd_out
        elif llm_fact.get("notice_type") in ("amendment", "clarification") and notice_type != llm_fact.get("notice_type"):
            overlay["notice_type"] = notice_type

    if llm_fact.get("result_details_pending") is True:
        overlay["result_details_pending"] = True

    base_bidders_by_lot: dict[str, set[tuple[str, str]]] = {}
    if isinstance(base_fact, dict):
        for blot in base_fact.get("lots") or []:
            if not isinstance(blot, dict) or not isinstance(blot.get("lot_key"), str):
                continue
            bset = base_bidders_by_lot.setdefault(blot["lot_key"], set())
            for br in blot.get("bid_results") or []:
                if isinstance(br, dict) and isinstance(br.get("stage"), str):
                    bn = (br.get("bidder") or {}).get("name_raw") if isinstance(br.get("bidder"), dict) else None
                    if isinstance(bn, str) and bn.strip() and not _is_junk_org_placeholder(bn):
                        bset.add((br["stage"], bn))

    doc_full_text = _doc_full_text(doc) if doc is not None else ""
    out_lots: list[dict] = []
    for lot in llm_fact.get("lots") or []:
        if not isinstance(lot, dict) or not isinstance(lot.get("lot_key"), str) or not lot["lot_key"].strip():
            continue
        lkey = lot["lot_key"]
        if is_footnote_or_junk_lot_key(lkey):
            continue
        ol: dict = {"lot_key": lkey}
        lot_title = (lot.get("name") or {}).get("value") if isinstance(lot.get("name"), dict) else ""
        for lf in ("name", "budget", "max_price", "bid_bond", "document_fee"):
            lv = lot.get(lf)
            if isinstance(lv, dict) and _is_model_prov_obj(lv):
                ol[lf] = copy.deepcopy(lv)
        if _is_inflated_total_investment_budget(ol.get("budget"), ol.get("max_price") or overlay.get("max_price"), str(lot_title or title_val)):
            ol.pop("budget", None)

        if isinstance(lot.get("procurement_category"), str):
            lnorm = normalize_procurement_category(lot["procurement_category"], str(lot_title or title_val))
            if lnorm in VALID_PROCUREMENT_CATEGORIES:
                ol["procurement_category"] = lnorm
        if isinstance(lot.get("evaluation_method"), str) and lot["evaluation_method"] in VALID_EVALUATION_METHODS:
            ol["evaluation_method"] = lot["evaluation_method"]
        if isinstance(lot.get("consortium_allowed"), bool):
            ol["consortium_allowed"] = lot["consortium_allowed"]
        if isinstance(lot.get("authorization_required"), bool):
            auth_val = lot["authorization_required"]
            if auth_val and doc is not None and not _OEM_AUTH_POSITIVE_RE.search(doc_full_text):
                auth_val = False
            ol["authorization_required"] = auth_val

        if isinstance(lot.get("deadlines"), list):
            ddls = [
                copy.deepcopy(d) for d in lot["deadlines"]
                if isinstance(d, dict) and _is_model_prov_obj(d.get("at"))
            ]
            if ddls:
                ol["deadlines"] = ddls

        if isinstance(lot.get("items"), list):
            items_out = []
            for it in lot["items"]:
                if not isinstance(it, dict) or not _is_model_prov_obj(it.get("name")):
                    continue
                oit = copy.deepcopy(it)
                if "brand_required" in oit and _clean_overlay_brand(oit["brand_required"]) is None:
                    oit.pop("brand_required", None)
                items_out.append(oit)
            if items_out:
                ol["items"] = items_out

        if notice_type not in _STRICT_NON_ELIGIBILITY_NOTICE_TYPES and isinstance(lot.get("requirements"), list):
            reqs = [
                copy.deepcopy(r) for r in lot["requirements"]
                if isinstance(r, dict)
                and _is_model_prov_obj(r.get("text"))
                and not _is_disqualification_reason((r.get("text") or {}).get("value"))
            ]
            if reqs:
                ol["requirements"] = reqs

        if isinstance(lot.get("conditions"), dict):
            cond_out = {}
            for ck, cv in lot["conditions"].items():
                if not isinstance(cv, dict) or not _is_model_prov_obj(cv):
                    continue
                if ck == "sme_policy" and isinstance(cv.get("value"), str) and _is_title_leak_sme(cv["value"]):
                    continue
                if ck == "consortium_terms" and (
                    notice_type in _NON_ELIGIBILITY_NOTICE_TYPES
                    or _is_winning_consortium_roster(cv.get("value"))
                ):
                    continue
                cond_out[ck] = copy.deepcopy(cv)
            if cond_out:
                ol["conditions"] = cond_out

        if isinstance(lot.get("bid_results"), list):
            brs_out = []
            existing_bidders = base_bidders_by_lot.get(lkey, set())
            for br in lot["bid_results"]:
                if not isinstance(br, dict) or not isinstance(br.get("bidder"), dict):
                    continue
                bname = br["bidder"].get("name_raw")
                if not isinstance(bname, str) or _is_junk_org_placeholder(bname) or is_junk_org_name(bname):
                    continue
                stage = br.get("stage")
                bidder_is_model = _is_model_prov_obj(br["bidder"])
                price_is_model = _is_model_prov_obj(br.get("price"))
                uscc_is_model = _is_model_prov_obj(br["bidder"].get("uscc_prov"))
                raw_aitems = br.get("awarded_items") if isinstance(br.get("awarded_items"), list) else []
                model_aitems = []
                for ai in raw_aitems:
                    if not isinstance(ai, dict) or not _is_model_prov_obj(ai.get("name")):
                        continue
                    oai = copy.deepcopy(ai)
                    if "brand" in oai and _clean_overlay_brand(oai["brand"]) is None:
                        oai.pop("brand", None)
                    model_aitems.append(oai)
                if not bidder_is_model and not ((stage, bname) in existing_bidders and (price_is_model or uscc_is_model or model_aitems)):
                    continue
                obr = copy.deepcopy(br)
                if not price_is_model:
                    obr.pop("price", None)
                    obr.pop("price_kind", None)
                    obr.pop("price_kind_prov", None)
                if "uscc" in obr["bidder"] and not uscc_is_model:
                    obr["bidder"].pop("uscc", None)
                    obr["bidder"].pop("uscc_prov", None)
                if model_aitems:
                    obr["awarded_items"] = model_aitems
                else:
                    obr.pop("awarded_items", None)
                if "consortium_members" in obr:
                    cms = [cm for cm in (obr["consortium_members"] or []) if _is_model_prov_obj(cm)]
                    if cms:
                        obr["consortium_members"] = cms
                    else:
                        obr.pop("consortium_members", None)
                brs_out.append(obr)
            if brs_out:
                ol["bid_results"] = brs_out

        if len(ol) > 1:
            out_lots.append(ol)
    if out_lots:
        overlay["lots"] = out_lots
    return overlay


def sanitize_llm_only_fact(
    llm_fact: dict,
    *,
    doc: Document | None = None,
    llm_evidence: dict[str, dict] | None = None,
) -> tuple[dict, dict[str, dict], list[str]]:
    """Re-verify and strip stale/dirty fields from an LLM-only revision when no rule extractor applies."""
    if not isinstance(llm_fact, dict):
        return {}, {}, []
    sanitized = copy.deepcopy(llm_fact)
    changed_fields: list[str] = []
    notice_type = sanitized.get("notice_type")
    title_val = (sanitized.get("title") or {}).get("value") if isinstance(sanitized.get("title"), dict) else ""
    title_str = str(title_val or "")

    if _is_junk_project_code_merge(sanitized.get("project_code")):
        if "project_code" in sanitized:
            sanitized.pop("project_code", None)
            changed_fields.append("project_code")

    if isinstance(sanitized.get("award_amount"), dict):
        aw_raw = str(sanitized["award_amount"].get("raw") or "")
        ev_ref = (sanitized["award_amount"].get("prov") or {}).get("evidence_ref") if isinstance(sanitized["award_amount"].get("prov"), dict) else None
        ev_obj = llm_evidence.get(ev_ref) if (isinstance(llm_evidence, dict) and isinstance(ev_ref, str)) else None
        if (_AGENCY_FEE_CONTEXT_RE.search(aw_raw) and not _AWARD_MONEY_CONTEXT_RE.search(aw_raw)) or (
            doc is not None and isinstance(ev_obj, dict) and _locator_is_agency_fee_context(doc, ev_obj.get("locator"), aw_raw)
        ):
            sanitized.pop("award_amount", None)
            changed_fields.append("award_amount")

    if _is_inflated_total_investment_budget(sanitized.get("budget"), sanitized.get("max_price"), title_str):
        if "budget" in sanitized:
            sanitized.pop("budget", None)
            changed_fields.append("budget")

    for org_field in _MERGEABLE_ORG_FIELDS:
        val = sanitized.get(org_field)
        if not isinstance(val, dict):
            continue
        name_raw = val.get("name_raw")
        if _is_junk_org_placeholder(name_raw) or (isinstance(name_raw, str) and is_junk_org_name(name_raw)):
            sanitized.pop(org_field, None)
            changed_fields.append(org_field)

    if isinstance(sanitized.get("subject_categories"), list):
        kept_sc = []
        for it in sanitized["subject_categories"]:
            if not isinstance(it, dict):
                continue
            cat_code = (it.get("category") or {}).get("code", "") if isinstance(it.get("category"), dict) else ""
            if cat_code == "medical_equipment" and is_blocked_medical_title(title_str):
                continue
            if cat_code == "medical_consumables" and _is_blocked_medical_consumables_title(title_str):
                continue
            if cat_code == "it_software" and _is_blocked_it_software_title(title_str):
                continue
            if cat_code == "security_weak_current" and _is_blocked_security_weak_current_title(title_str):
                continue
            kept_sc.append(it)
        if len(kept_sc) != len(sanitized["subject_categories"]):
            changed_fields.append("subject_categories")
            if kept_sc:
                sanitized["subject_categories"] = kept_sc
            else:
                sanitized.pop("subject_categories", None)

    if isinstance(sanitized.get("semantic_tags"), list):
        kept_tags = [
            it for it in sanitized["semantic_tags"]
            if isinstance(it, dict)
            and isinstance(it.get("value"), str)
            and it["value"].strip()
            and not ("SME" in str(it.get("category") or "") and _is_title_leak_sme(it["value"]))
        ]
        if len(kept_tags) != len(sanitized["semantic_tags"]):
            changed_fields.append("semantic_tags")
            if kept_tags:
                sanitized["semantic_tags"] = kept_tags
            else:
                sanitized.pop("semantic_tags", None)

    normalize_fact_procurement_category(sanitized)
    if sanitized.get("procurement_category") != llm_fact.get("procurement_category"):
        changed_fields.append("procurement_category")

    if isinstance(sanitized.get("lots"), list):
        doc_full_text = _doc_full_text(doc) if doc is not None else ""
        kept_lots: list[dict] = []
        lots_changed = False
        for lot in sanitized["lots"]:
            if not isinstance(lot, dict) or not isinstance(lot.get("lot_key"), str) or not lot["lot_key"].strip():
                lots_changed = True
                continue
            if is_footnote_or_junk_lot_key(lot["lot_key"]):
                lots_changed = True
                continue
            lot_title = (lot.get("name") or {}).get("value") if isinstance(lot.get("name"), dict) else ""
            if _is_inflated_total_investment_budget(lot.get("budget"), lot.get("max_price") or sanitized.get("max_price"), str(lot_title or title_str)):
                lot.pop("budget", None)
                lots_changed = True
            if lot.get("authorization_required") is True and doc is not None and not _OEM_AUTH_POSITIVE_RE.search(doc_full_text):
                lot["authorization_required"] = False
                lots_changed = True
            if isinstance(lot.get("items"), list):
                for it in lot["items"]:
                    if isinstance(it, dict) and isinstance(it.get("brand_required"), dict):
                        braw = it["brand_required"].get("value")
                        if not isinstance(braw, str) or _is_junk_brand(braw):
                            it.pop("brand_required", None)
                            lots_changed = True
            if isinstance(lot.get("requirements"), list):
                if notice_type in _STRICT_NON_ELIGIBILITY_NOTICE_TYPES:
                    lot.pop("requirements", None)
                    lots_changed = True
                else:
                    reqs = [
                        r for r in lot["requirements"]
                        if isinstance(r, dict) and not _is_disqualification_reason((r.get("text") or {}).get("value"))
                    ]
                    if len(reqs) != len(lot["requirements"]):
                        lots_changed = True
                        if reqs:
                            lot["requirements"] = reqs
                        else:
                            lot.pop("requirements", None)
            if isinstance(lot.get("conditions"), dict):
                cond = lot["conditions"]
                if isinstance(cond.get("sme_policy"), dict) and _is_title_leak_sme(str(cond["sme_policy"].get("value") or "")):
                    cond.pop("sme_policy", None)
                    lots_changed = True
                if isinstance(cond.get("consortium_terms"), dict) and (
                    notice_type in _NON_ELIGIBILITY_NOTICE_TYPES
                    or _is_winning_consortium_roster(cond["consortium_terms"].get("value"))
                ):
                    cond.pop("consortium_terms", None)
                    lots_changed = True
                if not cond:
                    lot.pop("conditions", None)
            if isinstance(lot.get("bid_results"), list):
                kept_brs = []
                for br in lot["bid_results"]:
                    if not isinstance(br, dict) or not isinstance(br.get("bidder"), dict):
                        lots_changed = True
                        continue
                    bname = br["bidder"].get("name_raw")
                    if not isinstance(bname, str) or _is_junk_org_placeholder(bname) or is_junk_org_name(bname):
                        lots_changed = True
                        continue
                    if isinstance(br.get("awarded_items"), list):
                        for ai in br["awarded_items"]:
                            if isinstance(ai, dict) and isinstance(ai.get("brand"), dict):
                                braw = ai["brand"].get("value")
                                if not isinstance(braw, str) or _is_junk_brand(braw):
                                    ai.pop("brand", None)
                                    lots_changed = True
                    kept_brs.append(br)
                if len(kept_brs) != len(lot["bid_results"]):
                    lots_changed = True
                    if kept_brs:
                        lot["bid_results"] = kept_brs
                    else:
                        lot.pop("bid_results", None)
            kept_lots.append(lot)
        if lots_changed:
            changed_fields.append("lots")
            sanitized["lots"] = kept_lots

    used_refs = {ref for _, ref in evidence_links([sanitized])}
    pruned_ev = {k: copy.deepcopy(v) for k, v in (llm_evidence or {}).items() if k in used_refs}
    return sanitized, pruned_ev, list(dict.fromkeys(changed_fields))


def normalize_fact_procurement_category(fact: dict) -> bool:
    """Re-apply deterministic procurement_category rules to a merged fact; returns True if modified."""
    if not isinstance(fact, dict):
        return False
    title_val = (fact.get("title") or {}).get("value") if isinstance(fact.get("title"), dict) else ""
    sc_codes = [
        (sc.get("category") or {}).get("code")
        for sc in (fact.get("subject_categories") or ())
        if isinstance(sc, dict) and isinstance((sc.get("category") or {}).get("code"), str)
    ]
    raw_cat = fact.get("procurement_category") if isinstance(fact.get("procurement_category"), str) else None
    norm = normalize_procurement_category(raw_cat, str(title_val or ""), sc_codes)
    if norm is not None and norm != raw_cat:
        fact["procurement_category"] = norm
        return True
    return False


def is_complete_notice_fact(fact: dict) -> bool:
    """检查事实是否满足 notice.schema.json 的阶段必填结构约束，防止物化阶段触发契约失败。"""
    if not isinstance(fact, dict):
        return False
    notice_type = fact.get("notice_type")
    if not isinstance(notice_type, str) or "title" not in fact:
        return False
    lots = fact.get("lots")
    if not isinstance(lots, list) or not lots:
        return False
    if notice_type in ("amendment", "clarification") and "amendment" not in fact:
        return False
    if notice_type == "contract" and "contract" not in fact:
        return False
    if notice_type == "acceptance" and "acceptance" not in fact:
        return False
    if notice_type in ("termination", "failure") and "ending" not in fact:
        return False
    if notice_type in ("award", "candidate"):
        if fact.get("result_details_pending") is True:
            warnings = (fact.get("quality") or {}).get("warnings") or []
            return any(isinstance(w, dict) and w.get("code") == "RESULT_DETAILS_PENDING" for w in warnings)
        return any(isinstance(lot, dict) and bool(lot.get("bid_results")) for lot in lots)
    return True


class ModelVerifiedNoticeExtractor:
    """可插拔的混合提取器：通过外部 proposer 提供候选 JSON，经逐字核验生成带证据领域事实。"""

    id = "proc.llm-verified"
    version = "0.1.0"
    fact_types = ("tendering.notice",)

    def __init__(
        self,
        proposer: Callable[[Document], dict | None],
        *,
        default_confidence: float = 0.85,
    ) -> None:
        self._proposer = proposer
        self._default_confidence = _validate_confidence(default_confidence)

    def applies(self, doc: Document, source: dict) -> bool:
        return bool(doc.blocks)

    def extract(self, doc: Document, ctx: ExtractionContext) -> ExtractionResult:
        candidate = self._proposer(doc)
        if candidate is None:
            return ExtractionResult()
        return verify_model_extraction(
            doc, ctx, candidate, default_confidence=self._default_confidence
        )


def _norm_compare_scalar(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = "".join(value.split()).strip().lower()
    return s or None


def _norm_compare_money(obj: object) -> str | None:
    if not isinstance(obj, dict) or obj.get("currency") != "CNY":
        return None
    raw = obj.get("value")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dec = Decimal(raw.strip()).normalize()
        return str(dec)
    except InvalidOperation:
        return raw.strip()


def _fact_field_snapshot(fact: dict | None, *, raw_candidate: dict | None = None) -> dict[str, object]:
    if not isinstance(fact, dict):
        return {}
    out: dict[str, object] = {}
    nt = (raw_candidate.get("notice_type") if isinstance(raw_candidate, dict) else None) or fact.get("notice_type")
    if isinstance(nt, str) and nt.strip():
        out["notice_type"] = nt.strip()
    for org_key in ("buyer", "agency", "project_owner", "single_source_supplier"):
        org = fact.get(org_key)
        if isinstance(org, dict) and (n := _norm_compare_scalar(org.get("name_raw"))):
            out[org_key] = n
    for code_key in ("project_code", "notice_code"):
        obj = fact.get(code_key)
        if isinstance(obj, dict) and (v := _norm_compare_scalar(obj.get("value"))):
            out[code_key] = v
    loc = fact.get("location")
    if isinstance(loc, dict) and isinstance(loc.get("code"), str) and loc["code"].strip():
        out["location"] = loc["code"].strip()
    for money_key in ("budget", "max_price", "award_amount"):
        if (m := _norm_compare_money(fact.get(money_key))):
            out[money_key] = m
    for enum_key in ("procurement_category", "method", "trading_system"):
        val = fact.get(enum_key)
        if isinstance(val, str) and val.strip():
            out[enum_key] = val.strip()
    winners: set[str] = set()
    eval_method: str | None = None
    bid_ddl: str | None = None
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        if eval_method is None and isinstance(lot.get("evaluation_method"), str) and lot["evaluation_method"].strip():
            eval_method = lot["evaluation_method"].strip()
        for ddl in lot.get("deadlines") or []:
            if isinstance(ddl, dict) and ddl.get("type") == "bid_submission" and isinstance(ddl.get("at"), dict):
                at_v = ddl["at"].get("value")
                if isinstance(at_v, str) and at_v.strip():
                    if bid_ddl is None or at_v.strip() < bid_ddl:
                        bid_ddl = at_v.strip()
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            if br.get("stage") == "award" or br.get("is_winner") is True:
                bidder = br.get("bidder")
                if isinstance(bidder, dict) and (bn := _norm_compare_scalar(bidder.get("name_raw"))):
                    winners.add(bn)
    if winners:
        out["winners"] = sorted(winners)
    if eval_method:
        out["evaluation_method"] = eval_method
    if bid_ddl:
        out["deadline_bid_submission"] = bid_ddl
    return out


def compute_rule_llm_diff(
    base_fact: dict | None,
    llm_fact: dict,
    *,
    raw_candidate: dict | None = None,
) -> dict:
    """保留规则层与 LLM 提取字段的双轨对比矩阵，用于持续评估幻觉率/一致率与反哺确定性规则。"""
    rule_snap = _fact_field_snapshot(base_fact)
    llm_snap = _fact_field_snapshot(llm_fact, raw_candidate=raw_candidate)
    fields: dict[str, dict] = {}
    counts = {"agree": 0, "conflict": 0, "llm_fill": 0, "rule_only": 0}
    for key in sorted(set(rule_snap) | set(llm_snap)):
        in_r = key in rule_snap
        in_l = key in llm_snap
        if in_r and in_l:
            status = "agree" if rule_snap[key] == llm_snap[key] else "conflict"
            fields[key] = {"rule": rule_snap[key], "llm": llm_snap[key], "status": status}
        elif in_l:
            status = "llm_fill"
            fields[key] = {"rule": None, "llm": llm_snap[key], "status": status}
        else:
            status = "rule_only"
            fields[key] = {"rule": rule_snap[key], "llm": None, "status": status}
        counts[status] += 1
    return {"fields": fields, "summary": counts}


def summarize_verification_tiers(llm_fact: dict, warnings: list[dict]) -> dict:
    """按 Level 1 (硬事实) / Level 2 (灵活属性) / Level 3 (语义标签与摘要) 统计核验通过与拦截数。"""
    l1_acc = sum(
        1 for k in (
            "title", "notice_code", "project_code", "approval_code", "funding_source",
            "buyer", "agency", "project_owner", "single_source_supplier",
            "budget", "max_price", "award_amount", "published_at", "location",
            "procurement_category", "trading_system", "method", "contract",
        )
        if k in llm_fact
    )
    l1_acc += len(llm_fact.get("contacts") or []) + len(llm_fact.get("subject_categories") or [])
    for lot in llm_fact.get("lots") or []:
        if isinstance(lot, dict):
            l1_acc += len(lot.get("items") or []) + len(lot.get("requirements") or [])
            l1_acc += len(lot.get("deadlines") or []) + len(lot.get("bid_results") or [])
    l2_acc = len(llm_fact.get("flexible_attributes") or [])
    l3_acc = (
        len(llm_fact.get("semantic_tags") or [])
        + len(llm_fact.get("search_keywords") or [])
        + (1 if isinstance(llm_fact.get("decision_brief"), dict) else 0)
    )

    l1_rej = l2_rej = l3_rej = 0
    for w in warnings:
        if not isinstance(w, dict):
            continue
        code = w.get("code", "")
        if code in _LEVEL2_WARN_CODES:
            l2_rej += 1
        elif code in _LEVEL3_WARN_CODES:
            l3_rej += 1
        elif isinstance(code, str) and code.startswith("UNVERIFIED_MODEL_"):
            l1_rej += 1
    return {
        "l1": {"accepted": l1_acc, "rejected": l1_rej},
        "l2": {"accepted": l2_acc, "rejected": l2_rej},
        "l3": {"accepted": l3_acc, "rejected": l3_rej},
    }
