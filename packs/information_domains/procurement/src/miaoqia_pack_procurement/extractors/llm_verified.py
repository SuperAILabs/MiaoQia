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
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE, is_footnote_or_junk_lot_key
from miaoqia.sdk.normalize import STRICT_HTML_TAG_RE
from miaoqia.sdk.validation import evidence_links
from miaoqia.sdk.zh import UNITS as MONEY_UNITS, parse_money

from miaoqia.sdk import canon as _canon

from ._common import (
    EXPLICIT_TOTAL_PRICE_LABEL_RE,
    MAX_ORG_NAME_BYTES,
    SUBJECT_CATEGORY_SCHEME,
    SUBJECT_CATEGORY_SCHEME_VERSION,
    UNIT_RATE_COMPOUND_TOTAL_RE,
    UNIT_RATE_INLINE_RE,
    UNIT_RATE_SUFFIX_RE,
    UNIT_RATE_PREFIX_RE,
    _HEADER_CODE_NOISE_RE,
    _PUBLICITY_RANGE_RE,
    _eligible_buyer_block_indices,
    _is_center_self_procurement_title,
    block_clause_prefix_before_span,
    extract_emall_method,
    is_trading_center_or_gov_proc_center,
    extract_lot_key_from_title_single,
    extract_single_lot_allocation_span,
    find_approval_code_span,
    has_strong_body_termination,
    is_bare_generic_org_suffix,
    is_blocked_medical_title,
    is_blocked_security_or_it_title,
    is_junk_org_name,
    narrow_code_span,
    normalize_procurement_category,
    resolve_fallback_location,
    sanitize_lot_name,
)
from miaoqia.sdk.canon import (
    is_blocked_it_software_title as _is_blocked_it_software_title,
    is_blocked_medical_consumables_title as _is_blocked_medical_consumables_title,
    is_blocked_office_supplies_title as _is_blocked_office_supplies_title,
    is_blocked_security_weak_current_title as _is_blocked_security_weak_current_title,
)

from .spec_filter import is_valid_model_or_spec
from .sku_guard import ValidProductNameSpec
from .llm_verification_rules import (
    AmountPlausibilityRule,
    DecisionBriefGroundingRule,
    SUBJECT_CATEGORY_CODES,
    SUPPORTED_NOTICE_TYPES,
    StageCompatibilityRule,
    TableRowLocalityRule,
    VALID_CONDITION_FIELDS,
    VALID_CONTACT_ROLES,
    VALID_DEADLINE_TYPES,
    VALID_EVALUATION_METHODS,
    VALID_METHODS,
    VALID_PRICE_KINDS,
    VALID_PROCUREMENT_CATEGORIES,
    VALID_REQUIREMENT_KINDS,
    VALID_RESULT_KINDS,
    VALID_TRADING_SYSTEMS,
    VerbatimSpanRule,
    VerificationChain,
    VerificationRule,
    VerificationState,
    _is_agency_fee_context,
    _is_award_money_context,
    _has_pending_attachment_cue,
    _is_positive_decimal,
    _is_valid_uscc,
    _strip_org_label_prefix,
    _BRIEF_MONEY_UNITS,
    _BRIEF_NUMERIC_TOLERANCE,
    _LEVEL2_WARN_CODES,
    _LEVEL3_WARN_CODES,
    _MAX_DECISION_BRIEF_BYTES,
    _MERGEABLE_LOT_FIELDS,
    _MERGEABLE_ORG_FIELDS,
    _MERGEABLE_SCALAR_FIELDS,
    _MONEY_MENTION_RE,
    _NON_ELIGIBILITY_NOTICE_TYPES,
    _NON_IT_PRIMARY_TITLE_CATS,
    _STRICT_NON_ELIGIBILITY_NOTICE_TYPES,
    _body_cat_blocked_by_primary_title,
    _canonicalize_llm_lot_key,
    _clean_awarded_items_brands,
    _clean_single_line,
    _collect_doc_and_fact_amounts,
    _doc_full_text,
    _hint_block,
    _is_disqualification_reason,
    _is_implausible_unit_max_price,
    _is_inflated_total_investment_budget,
    _is_junk_brand,
    _is_junk_org_placeholder,
    _is_title_leak_sme,
    _is_winning_consortium_roster,
    _locator_is_agency_fee_context,
    _locator_within_title,
    _unwrap_quote,
    _validate_confidence,
    _verify_decision_brief,
    _warn,
    synthesize_verified_decision_brief,
)
from .llm_merge_policy import (
    ModelVerifiedNoticeExtractor,
    ProtectedRuleMergePolicy,
    _is_junk_project_code_merge,
    _merge_expanded_tender_lots,
    compute_rule_llm_diff,
    extract_model_only_overlay,
    is_complete_notice_fact,
    merge_verified_fact,
    normalize_fact_procurement_category,
    sanitize_llm_only_fact,
    summarize_verification_tiers,
)
from .gap_diagnosis import CompletionStrategyFactory, GapDiagnosis, GapDiagnosisClassifier, diagnose_notice_gap







def _scratch_ctx(ctx: ExtractionContext) -> ExtractionContext:
    return ExtractionContext(
        doc=ctx.doc,
        extractor=ctx.extractor,
        region_resolver=ctx.region_resolver,
    )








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
    span = verify_quote_span_lenient(doc, quote, hint_block=hb, numeric_left_boundary=True)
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
    prefix = block_clause_prefix_before_span(doc, span)
    if (
        prefix
        and UNIT_RATE_PREFIX_RE.search(prefix)
        and not EXPLICIT_TOTAL_PRICE_LABEL_RE.search(UNIT_RATE_COMPOUND_TOTAL_RE.sub("", prefix))
    ):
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


def _is_bare_number_str(text: str) -> bool:
    s = text.strip()
    if not s or not s[0].isdigit():
        return False
    seen_dot = False
    for ch in s:
        if ch.isdigit() or ch == ",":
            continue
        if ch == "." and not seen_dot:
            seen_dot = True
            continue
        if ch.isspace() and not seen_dot:
            continue
        if ch.isspace() and seen_dot:
            continue
        return False
    parts = s.split(".")
    if len(parts) > 2:
        return False
    if len(parts) == 2 and (not parts[1].strip().isdigit()):
        return False
    return parts[0].strip().replace(",", "").isdigit()


_NON_MONEY_COL_HEADERS = frozenset({
    "序号", "编号", "数量", "单位", "品目", "品目名称", "品目编码", "规格",
    "型号", "品牌", "名称", "备注", "比例", "占比", "税率", "折扣", "费率", "工期", "交货期",
})
_RATE_SCORE_CONTEXT_CUES = (
    "费率", "下浮", "折扣", "优惠率", "让利率", "报价率", "取费率", "收费率",
    "得分", "评标得分", "评审得分", "系数", "比率",
)
_AMENDMENT_TITLE_CUES = ("更正公告", "变更公告", "延期公告", "补充公告", "修正公告")
_CLARIFICATION_TITLE_CUES = ("澄清公告", "答疑公告")
_TERMINATION_OR_FAILURE_TITLE_CUES = ("终止", "废标", "流标")
_SOE_ORG_TITLE_CUES = (
    "中国铁塔", "铁塔能源", "中国电信", "中国移动", "中国联通", "南方电网", "国家电网",
    "中国石油", "中国石化", "中海油", "中国邮政", "光大环保", "中国中铁", "中国铁建",
    "中国建筑", "中国交建",
)
_GOV_PROC_CUES = ("政府采购", "采购意向", "政采")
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




def _parse_iso_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


_FOREIGN_CURRENCY_CN = ("美元", "欧元", "日元", "英镑", "港元", "港币", "澳元", "加元", "韩元", "新台币", "瑞郎", "卢布")
_FOREIGN_CURRENCY_CODES = frozenset({"USD", "EUR", "JPY", "GBP", "HKD", "AUD", "CAD", "KRW", "CHF", "SGD"})


def _has_foreign_currency(text: str) -> bool:
    if any(tok in text for tok in _FOREIGN_CURRENCY_CN):
        return True
    upper = text.upper()
    tok_chars: list[str] = []
    for ch in upper:
        if "A" <= ch <= "Z" or "0" <= ch <= "9" or ch == "_":
            tok_chars.append(ch)
        else:
            if tok_chars:
                if "".join(tok_chars) in _FOREIGN_CURRENCY_CODES:
                    return True
                tok_chars.clear()
    return bool(tok_chars) and "".join(tok_chars) in _FOREIGN_CURRENCY_CODES


_HEADER_UNIT_RE = re.compile(
    r"[（(]\s*(?:人民币\s*)?(亿元|万元|(?<![万亿])元)\s*[)）]"
    r"|(?:单位|计价|货币|币种)\s*[：:]\s*(?:人民币\s*)?(亿元|万元|(?<![万亿])元)"
    r"|(?:金额|总价|预算|限价|单价|报价|保证金|工本费)\s*(?:[（(]\s*人民币\s*[)）])?\s*(亿元|万元|(?<![万亿])元)(?:\s*$|[)）\s：:])"
)
def _extract_header_money_unit(text: str) -> str | None:
    if _has_foreign_currency(text):
        return None
    m = _HEADER_UNIT_RE.search(text)
    if not m:
        return None
    return m.group(1) or m.group(2) or m.group(3)


def _infer_table_money_unit(doc: Document, span) -> str | None:
    """When a cell quotes a bare decimal in a table, infer CNY currency unit strictly from unambiguous headers."""
    stripped = (span.text or "").strip()
    if not _is_bare_number_str(stripped):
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
                    if _has_foreign_currency(clean_h):
                        return None
                    if (u := _extract_header_money_unit(clean_h)) is not None:
                        return u
                    if re.sub(r"\s+", "", clean_h) in _NON_MONEY_COL_HEADERS:
                        has_non_money_col_header = True
        if has_non_money_col_header:
            return None
        if r_i >= 5:
            for r in range(r_i - 5, -1, -1):
                row_cells = rows[r]
                if not (0 <= c_i < len(row_cells)):
                    continue
                t = row_cells[c_i].get("text")
                if not isinstance(t, str) or not t.strip():
                    continue
                clean_h = t.strip()
                if (
                    _is_bare_number_str(clean_h)
                    or len(clean_h) > 40
                    or clean_h[0].isdigit()
                    or clean_h[0] in ("￥", "¥")
                    or (r >= 2 and any(ch.isdigit() for ch in clean_h))
                ):
                    continue
                if _has_foreign_currency(clean_h):
                    return None
                if (u := _extract_header_money_unit(clean_h)) is not None:
                    if c_i > 0 and c_i - 1 < len(rows[r_i]):
                        left_t = rows[r_i][c_i - 1].get("text")
                        if isinstance(left_t, str):
                            clean_left = left_t.strip()
                            if clean_left and (
                                re.sub(r"\s+", "", clean_left) in _NON_MONEY_COL_HEADERS
                                or _has_foreign_currency(clean_left)
                            ):
                                return None
                    return u
                if re.sub(r"\s+", "", clean_h) in _NON_MONEY_COL_HEADERS:
                    has_non_money_col_header = True
                    break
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
                if _has_foreign_currency(clean_l):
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


def _strip_wrapped_money_brackets(text: str) -> str:
    """Strip 【】/[] only when directly wrapping a digit/decimal run."""
    if not any(ch in text for ch in ("【", "】", "[", "]")):
        return text
    out: list[str] = []
    n = len(text)
    for i, ch in enumerate(text):
        if ch in ("【", "["):
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt.isdigit():
                continue
        elif ch in ("】", "]"):
            prv = text[i - 1] if i > 0 else ""
            if prv.isdigit():
                continue
        out.append(ch)
    return "".join(out)


def _extract_colon_num_tail(text: str) -> str:
    """Return stripped numeric tail after the last ':' or '：', or '' if absent."""
    sep = max(text.rfind(":"), text.rfind("："))
    if sep < 0:
        return ""
    tail = text[sep + 1 :].strip()
    for ch in ("【", "】", "[", "]", "￥", "¥"):
        tail = tail.replace(ch, "")
    tail = tail.strip()
    for sfx in ("（不含税）", "(不含税)", "（含税）", "(含税)", "。"):
        if tail.endswith(sfx):
            tail = tail[: -len(sfx)].strip()
    return tail


def _span_source_text(doc: Document, span) -> str:
    block_idx = getattr(span, "block", None)
    if block_idx is None or not (0 <= block_idx < len(doc.blocks)):
        return ""
    blk = doc.blocks[block_idx]
    if not isinstance(blk, dict):
        return ""
    if blk.get("kind") == "table":
        rows = blk.get("rows") or []
        r_i, c_i = getattr(span, "row", None), getattr(span, "col", None)
        if r_i is not None and c_i is not None and 0 <= r_i < len(rows) and 0 <= c_i < len(rows[r_i]):
            cell = rows[r_i][c_i]
            return cell.get("text") or "" if isinstance(cell, dict) else ""
        return ""
    return blk.get("text") or ""


def _infer_money_unit_from_context(doc: Document, span) -> str | None:
    """Infer CNY currency unit from span header, left same-line prefix, immediate right suffix, or table headers."""
    span_txt = span.text or ""
    if _has_foreign_currency(span_txt):
        return None
    if (u := _extract_header_money_unit(span_txt)) is not None:
        return u
    stripped = span_txt.strip()
    num_candidate = stripped if _is_bare_number_str(stripped) else _extract_colon_num_tail(stripped)
    if num_candidate and _is_bare_number_str(num_candidate):
        src_txt = _span_source_text(doc, span)
        if src_txt and 0 <= span.char_start <= span.char_end <= len(src_txt):
            nl_before = src_txt.rfind("\n", 0, span.char_start)
            left_start = max(0, nl_before + 1, span.char_start - 64)
            left_ctx = src_txt[left_start : span.char_start]
            if left_ctx and not _has_foreign_currency(left_ctx):
                if (u := _extract_header_money_unit(left_ctx)) is not None:
                    return u
            right_end = min(len(src_txt), span.char_end + 14)
            nl_after = src_txt.find("\n", span.char_end, right_end)
            if nl_after >= 0:
                right_end = nl_after
            right_ctx = src_txt[span.char_end : right_end].lstrip(" \t】]")
            if right_ctx and not right_ctx.startswith("/") and not _has_foreign_currency(right_ctx):
                for pfx, unit in (
                    ("（亿元）", "亿元"),
                    ("(亿元)", "亿元"),
                    ("（万元）", "万元"),
                    ("(万元)", "万元"),
                    ("（元）", "元"),
                    ("(元)", "元"),
                    ("亿元", "亿元"),
                    ("万元", "万元"),
                ):
                    if right_ctx.startswith(pfx):
                        return unit
                if right_ctx.startswith("元"):
                    after_yuan = right_ctx[1:2]
                    if not after_yuan or (
                        not after_yuan.isalnum() and not ("\u4e00" <= after_yuan <= "\u9fff")
                    ):
                        return "元"
        if (
            src_txt
            and src_txt.strip() == num_candidate
            and isinstance(getattr(span, "block", None), int)
            and span.block > 0
            and span.block < len(doc.blocks)
            and isinstance(doc.blocks[span.block], dict)
            and doc.blocks[span.block].get("kind") != "table"
        ):
            prev_blk = doc.blocks[span.block - 1]
            if isinstance(prev_blk, dict) and prev_blk.get("kind") != "table":
                prev_txt = (prev_blk.get("text") or "").strip()
                if (
                    prev_txt
                    and len(prev_txt) <= 64
                    and prev_txt[-1] in (":", "：")
                    and not _has_foreign_currency(prev_txt)
                ):
                    if (u := _extract_header_money_unit(prev_txt)) is not None:
                        return u
    return _infer_table_money_unit(doc, span)


from miaoqia.sdk.canon.amount_policy import (
    MACRO_TOTAL_INVESTMENT_RE as _TOTAL_INVESTMENT_CONTEXT_RE,
    SELF_BUDGET_SCOPE_RE as _SELF_BUDGET_CONTEXT_RE,
    is_inflated_macro_budget_vs_max_price as _is_inflated_macro_budget,
    is_macro_total_investment_context as _is_macro_total_inv_ctx,
)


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
                    parts.append(cell_t[max(0, span.char_start - 80) : span.char_start])
        return " ".join(parts)
    text = block.get("text")
    if not isinstance(text, str):
        return ""
    return text[max(0, span.char_start - 80) : span.char_start]


def _span_is_parent_total_investment(doc: Document, span) -> bool:
    prefix = _span_prefix_text(doc, span)
    return _is_macro_total_inv_ctx("", prefix, getattr(span, "text", "") or "")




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
        if any(cue in prefix for cue in _RATE_SCORE_CONTEXT_CUES):
            return True
        if block.get("kind") == "table":
            row, col = getattr(span, "row", None), getattr(span, "col", None)
            rows = block.get("rows") or []
            if row is not None and col is not None and 0 <= row < len(rows):
                hdr_rows = list(range(row - 1, max(-1, row - 4), -1))
                if row >= 4:
                    hdr_rows.extend(r for r in (1, 0) if 0 <= r < row - 3)
                for r in hdr_rows:
                    if 0 <= col < len(rows[r]):
                        ht = (rows[r][col].get("text") or "").strip()
                        if not ht or ht[0].isdigit():
                            continue
                        if any(cue in ht for cue in _RATE_SCORE_CONTEXT_CUES) and not any(u in ht for u in ("元", "万元", "亿元")):
                            return True
    return False












def _fold_same_rank_candidate_consortiums_facts(bid_results: list[dict]) -> list[dict]:
    from miaoqia.sdk.canon.bidder_merge import fold_same_rank_candidate_consortiums

    return fold_same_rank_candidate_consortiums(bid_results)


_TRAILING_DENG_EXEMPT_STEMS = frozenset({
    "一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
    "特", "优", "同", "平", "中", "初", "高", "上", "下", "低",
})


def _strip_trailing_deng_quote(q: str) -> str:
    s = q.strip()
    if s.endswith("等品牌") and len(s) >= 5:
        return s[:-3].strip()
    if s.endswith("等") and len(s) >= 3:
        stem = s[:-1].strip()
        if len(stem) >= 2 and stem not in _TRAILING_DENG_EXEMPT_STEMS and not (
            len(stem) == 1
        ):
            return stem
    return q


def _extend_span_across_template_var(doc: Document, span: Span) -> Span:
    """When a quote stops right before inline `${...}`, extend verbatim span to clause end."""
    if getattr(span, "block_end", None) is not None or not (0 <= span.block < len(doc.blocks)):
        return span
    blk = doc.blocks[span.block]
    unit_text: str | None = None
    if blk.get("kind") == "table":
        r_i, c_i = getattr(span, "row", None), getattr(span, "col", None)
        rows = blk.get("rows") or []
        if r_i is not None and c_i is not None and 0 <= r_i < len(rows) and 0 <= c_i < len(rows[r_i]):
            unit_text = rows[r_i][c_i].get("text")
    else:
        unit_text = blk.get("text")
    if not isinstance(unit_text, str) or not unit_text[span.char_end :].lstrip().startswith("${"):
        return span
    end = span.char_end
    n = len(unit_text)
    while end < n and unit_text[end] not in "。；;\n\r":
        end += 1
    if end < n and unit_text[end] in "。；;":
        end += 1
    if end <= span.char_end:
        return span
    ext = Span(
        text=unit_text[span.char_start : end],
        block=span.block,
        char_start=span.char_start,
        char_end=end,
        row=getattr(span, "row", None),
        col=getattr(span, "col", None),
    )
    if doc.quote(ext.locator()) == ext.text:
        return ext
    return span


def _narrow_span_for_single_lot_budget(doc: Document, span: Span, target_lot_key: str | None) -> Span:
    """When single-lot title sees total budget + parenthetical lot breakdown, narrow to target lot Span."""
    if not target_lot_key or getattr(span, "block_end", None) is not None or not (0 <= span.block < len(doc.blocks)):
        return span
    blk = doc.blocks[span.block]
    unit_text: str | None = None
    row_i, col_i = getattr(span, "row", None), getattr(span, "col", None)
    if blk.get("kind") == "table":
        rows = blk.get("rows") or []
        if row_i is not None and col_i is not None and 0 <= row_i < len(rows) and 0 <= col_i < len(rows[row_i]):
            unit_text = rows[row_i][col_i].get("text")
    else:
        unit_text = blk.get("text")
    if not isinstance(unit_text, str):
        return span
    tail_end = unit_text.find("\n", span.char_start)
    if tail_end < 0:
        tail_end = min(len(unit_text), span.char_start + 180)
    unit = TextUnit(unit_text, span.block, row=row_i, col=col_i)
    lot_sp, _ = extract_single_lot_allocation_span(unit, span.char_start, tail_end, None, target_lot_key)
    if lot_sp is not None and doc.quote(lot_sp.locator()) == lot_sp.text:
        return lot_sp
    return span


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
    target_lot_key: str | None = None,
) -> dict | None:
    quote, hb = _unwrap_quote(raw, hint_block)
    if quote is None:
        return None
    span = verify_quote_span_lenient(doc, quote, hint_block=hb, numeric_left_boundary=True)
    if span is None and hb is not None and (":" in quote or "：" in quote):
        sep = max(quote.rfind(":"), quote.rfind("："))
        tail = quote[sep + 1 :].strip()
        if tail and any(ch.isdigit() for ch in tail):
            cand_span = verify_quote_span_lenient(doc, tail, hint_block=hb, numeric_left_boundary=True)
            if cand_span is not None and cand_span.block == hb:
                span = cand_span
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选金额未在原文逐字命中：{quote!r}")
        return None
    src_txt = _span_source_text(doc, span)
    if src_txt and span.text and span.text[0].isdigit() and span.char_start > 0 and src_txt[span.char_start - 1] in "0123456789.":
        _warn(warnings, "UNVERIFIED_MODEL_MONEY", field_path, f"模型候选金额截断了前置数字/小数点：{span.text!r}")
        return None
    if target_lot_key:
        span = _narrow_span_for_single_lot_budget(doc, span, target_lot_key)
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
        debracketed = _strip_wrapped_money_brackets(span.text)
        if debracketed != span.text:
            parsed_br = parse_money(debracketed)
            if parsed_br is not None:
                val, cur = parsed_br
                money_obj = {
                    "value": val,
                    "currency": cur,
                    "raw": span.text,
                    "prov": ctx.prov(span, confidence=confidence, method="model"),
                }
        if money_obj is None and (";" in debracketed or "；" in debracketed):
            cleaned_semi = (
                debracketed.replace(";（", "（")
                .replace("；（", "（")
                .replace(";(", "(")
                .replace("；(", "(")
            )
            if cleaned_semi != debracketed:
                parsed_semi = parse_money(cleaned_semi)
                if parsed_semi is not None:
                    val, cur = parsed_semi
                    money_obj = {
                        "value": val,
                        "currency": cur,
                        "raw": span.text,
                        "prov": ctx.prov(span, confidence=confidence, method="model"),
                    }
    if money_obj is None:
        ctx_unit = _infer_money_unit_from_context(doc, span)
        if ctx_unit is not None:
            money_obj = ctx.money(span, confidence=confidence, default_unit=ctx_unit, method="model")
            if money_obj is None and (":" in span.text or "：" in span.text):
                num_tail = _extract_colon_num_tail(span.text)
                if num_tail and _is_bare_number_str(num_tail):
                    parsed_tail = parse_money(num_tail, default_unit=ctx_unit)
                    if parsed_tail is not None:
                        val, cur = parsed_tail
                        money_obj = {
                            "value": val,
                            "currency": cur,
                            "raw": span.text,
                            "prov": ctx.prov(span, confidence=confidence, method="model"),
                        }
    if money_obj is None and field_path.endswith(("/bid_bond", "/document_fee")):
        fee_txt = span.text
        fee_stripped = fee_txt.strip()
        fee_ctx = f"{_span_prefix_text(doc, span)} {fee_txt}"
        fee_cues = ("保证金", "售价", "文件费", "工本费", "标书费", "费用")
        if (
            fee_stripped in ("0", "0.0", "0.00")
            and not any(tok in fee_ctx for tok in fee_cues)
            and isinstance(getattr(span, "block", None), int)
            and 0 <= span.block < len(doc.blocks)
            and isinstance(doc.blocks[span.block], dict)
            and doc.blocks[span.block].get("kind") == "table"
        ):
            t_rows = doc.blocks[span.block].get("rows") or []
            c_i = getattr(span, "col", None)
            if isinstance(c_i, int):
                hdr_parts = []
                for hr in (0, 1):
                    if hr < len(t_rows) and 0 <= c_i < len(t_rows[hr]) and isinstance(t_rows[hr][c_i], dict):
                        ht = (t_rows[hr][c_i].get("text") or "").strip()
                        if ht:
                            hdr_parts.append(ht)
                if hdr_parts:
                    fee_ctx = f"{fee_ctx} {' '.join(hdr_parts)}"
        has_fee_cue = any(tok in fee_ctx for tok in fee_cues)
        is_zero_fee = any(
            tok in fee_txt
            for tok in ("免费", "不收取", "不需要", "免收", "免缴", "不交纳", "不缴纳", "不要求缴纳", "不要求交纳")
        ) or (
            has_fee_cue
            and (
                fee_stripped in ("0", "0.0", "0.00", "无")
                or fee_stripped.endswith(("：无", ":无"))
            )
        )
        if is_zero_fee:
            money_obj = {
                "value": "0",
                "currency": "CNY",
                "raw": fee_txt,
                "prov": ctx.prov(span, confidence=confidence, method="model"),
            }
    if money_obj is None:
        _warn(warnings, "UNVERIFIED_MODEL_MONEY", field_path, f"模型候选金额无法确定性解析：{span.text!r}")
        return None
    return money_obj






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
    end_of_day: bool = False,
) -> dict | None:
    quote, hb = _unwrap_quote(raw, hint_block)
    if quote is None:
        return None
    span = verify_quote_span_lenient(doc, quote, hint_block=hb, numeric_left_boundary=True)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选时间未在原文逐字命中：{quote!r}")
        return None
    parsed = ctx.instant(span, confidence=confidence, method="model", pick_last=pick_last, end_of_day=end_of_day)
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
    if _has_pending_attachment_cue(quote):
        _warn(warnings, "RESULT_DETAILS_PENDING", field_path,
              f"组织字段标注为详见附件，未伪造组织实体：{quote!r}")
        return None
    # Strip accidental label prefix (e.g. "招标人：某公司") while still verifying verbatim in doc.
    stripped = _strip_org_label_prefix(quote).strip()
    span = verify_quote_span_lenient(doc, stripped, hint_block=hb) if stripped else None
    if span is None and stripped != quote:
        span = verify_quote_span_lenient(doc, quote, hint_block=hb)
    if span is None and stripped:
        for sfx in ("（本级）", "(本级)", "本级"):
            if stripped.endswith(sfx):
                stem = stripped[: -len(sfx)].strip()
                if stem:
                    span = verify_quote_span_lenient(doc, stem, hint_block=hb)
                    if span is not None:
                        break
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
            elif not _is_valid_uscc(uscc_span.text):
                _warn(warnings, "UNVERIFIED_MODEL_USCC", f"{field_path}/uscc",
                      f"模型候选统一社会信用代码格式不合法：{uscc_span.text!r}")
            else:
                org_obj["uscc"] = uscc_span.text
                org_obj["uscc_prov"] = ctx.prov(uscc_span, confidence=confidence, method="model")
    if not _canon.is_valid_org(span.text, uscc=org_obj.get("uscc")):
        _warn(warnings, "UNVERIFIED_MODEL_ORG", field_path, f"模型候选组织名未通过结构化实体校验，已忽略：{span.text!r}")
        return None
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




def _verify_subject_categories(
    doc: Document,
    ctx: ExtractionContext,
    raw_categories: object,
    title_text: str | None,
    title_locator: dict | None,
    confidence: float,
    warnings: list[dict],
    *,
    pure_invariant_mode: bool = False,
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
        if not pure_invariant_mode:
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
            if pure_invariant_mode:
                span = verify_quote_span(doc, quote, hint_block=hint_block)
            else:
                span = _locate_quote_in_title(doc, quote, safe_title, title_locator)
        if span is None:
            span = verify_quote_span(doc, quote, hint_block=hint_block)
            if span is not None:
                source_field = "/body"
        if span is None:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"/subject_categories/{idx}",
                  f"模型候选主题品类依据未在标题或正文逐字命中：{quote!r}")
            continue
        if not pure_invariant_mode and _body_cat_blocked_by_primary_title(code, source_field, safe_title, quote):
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
            end_of_day=(dtype == "doc_obtain_end"),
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
    "EPC": "EPC总承包",
    "工程总承包": "EPC总承包",
    "设计施工总承包": "EPC总承包",
    "特许经营权": "特许经营",
}






_SPEC_LABEL_PREFIX_CUES = ("规格", "型号", "尺寸", "品牌", "参数", "配置", "服务要求")


def _strip_spec_label_prefix(q: str) -> str:
    s = q.strip()
    idx = max(s.rfind("："), s.rfind(":"))
    if idx > 0:
        head = s[:idx]
        tail = s[idx + 1 :].strip()
        if tail and any(cue in head for cue in _SPEC_LABEL_PREFIX_CUES):
            return tail
    return s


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
        item_staged = _scratch_ctx(ctx)
        name = _verify_text(
            doc, item_staged, item.get("name_quote"), _hint_block(item, "name"),
            f"{item_path}/name", confidence, warnings,
        )
        if name is None or name["value"] in seen_names:
            continue
        seen_names.add(name["value"])
        entry: dict = {
            "id": item_staged.new_id("itm", lot_key, str(len(out)), name["value"]),
            "name": name,
        }
        for field_name, quote_key in (
            ("spec", "spec_quote"),
            ("brand_required", "brand_required_quote"),
            ("model_required", "model_required_quote"),
            ("unit_price_unit", "unit_price_unit_quote"),
        ):
            raw_val = item.get(quote_key)
            if field_name in ("brand_required", "model_required"):
                q_str, q_hb = _unwrap_quote(raw_val, _hint_block(item, field_name))
                if q_str is not None:
                    trimmed_q = _strip_trailing_deng_quote(q_str)
                    if trimmed_q != q_str:
                        raw_val = {"quote": trimmed_q, "hint_block": q_hb} if q_hb is not None else trimmed_q
            if field_name in ("spec", "model_required"):
                q_str, q_hb = _unwrap_quote(raw_val, _hint_block(item, field_name))
                if q_str is not None:
                    stripped_q = _strip_spec_label_prefix(q_str)
                    if stripped_q != q_str:
                        raw_val = {"quote": stripped_q, "hint_block": q_hb} if q_hb is not None else stripped_q
            if field_name == "brand_required":
                brand_q, _ = _unwrap_quote(raw_val)
                if brand_q is not None and _is_junk_brand(brand_q):
                    _warn(warnings, "UNVERIFIED_MODEL_BRAND", f"{item_path}/{field_name}",
                          f"模型候选品牌为占位词或无效描述：{brand_q!r}")
                    continue
            if (val := _verify_text(
                doc, item_staged, raw_val, _hint_block(item, field_name),
                f"{item_path}/{field_name}", confidence, warnings,
            )) is not None:
                if field_name == "brand_required" and _is_junk_brand(val["value"]):
                    _warn(warnings, "UNVERIFIED_MODEL_BRAND", f"{item_path}/{field_name}",
                          f"模型候选品牌为占位词或无效描述：{val['value']!r}")
                    continue
                if field_name in ("spec", "model_required") and not is_valid_model_or_spec(
                    val["value"], is_model=(field_name == "model_required"),
                ):
                    _warn(warnings, "UNVERIFIED_MODEL_SPEC", f"{item_path}/{field_name}",
                          f"模型候选规格/型号为施工概况或模板套话：{val['value']!r}")
                    continue
                entry[field_name] = val

        if "model_required" in entry and "spec" in entry:
            m_val = entry["model_required"]["value"].strip()
            s_val = entry["spec"]["value"].strip()
            if m_val.lower() == s_val.lower() or (
                len(m_val) >= 3 and m_val.lower() in s_val.lower() and len(s_val) <= len(m_val) + 12
            ):
                entry.pop("spec", None)

        qty_q, qty_hb = _unwrap_quote(item.get("quantity_quote"), _hint_block(item, "quantity"))
        if qty_q is not None:
            qty_span = verify_quote_span(doc, qty_q, hint_block=qty_hb, numeric_left_boundary=True)
            if qty_span is None:
                _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"{item_path}/quantity",
                      f"模型候选数量未在原文逐字命中：{qty_q!r}")
            else:
                unit_span = None
                unit_q, unit_hb = _unwrap_quote(item.get("unit_quote"), _hint_block(item, "unit"))
                if unit_q is not None:
                    unit_span = verify_quote_span(doc, unit_q, hint_block=unit_hb)
                if (qty_obj := item_staged.quantity(qty_span, unit_span=unit_span, confidence=confidence, method="model")) is not None:
                    entry["quantity"] = qty_obj
                else:
                    _warn(warnings, "UNVERIFIED_MODEL_QUANTITY", f"{item_path}/quantity",
                          f"模型候选数量不是合法非负十进制数字：{qty_span.text!r}")

        if (unit_price := _verify_money(
            doc, item_staged, item.get("unit_price_quote"), _hint_block(item, "unit_price"),
            f"{item_path}/unit_price", confidence, warnings,
        )) is not None:
            entry["unit_price"] = unit_price

        used_here = {ref for _, ref in evidence_links([entry])}
        ctx.evidence.update({k: v for k, v in item_staged.evidence.items() if k in used_here})
        out.append(entry)
    return out


_EMPTY_REQ_TAIL_CHARS = frozenset("/／;；。、,，-—_无暂无略详见附件 \t\n\r\u3000")
_EMPTY_REQ_TAIL_WORDS = ("无", "暂无", "略", "详见附件")


def _is_empty_req_stub(text: str) -> bool:
    s = text.strip()
    if not s:
        return True
    i = 0
    if i < len(s) and s[i] in ("（", "("):
        i += 1
    while i < len(s) and s[i].isspace():
        i += 1
    while i < len(s) and s[i].isascii() and s[i].isdigit():
        i += 1
    while i < len(s) and (s[i].isspace() or s[i] in ("）", ")")):
        i += 1
    colon_pos = -1
    for sep in ("：", ":"):
        p = s.find(sep, i)
        if p >= 0 and (colon_pos < 0 or p < colon_pos):
            colon_pos = p
    if colon_pos <= i or colon_pos - i > 20:
        return False
    if "\n" in s[i:colon_pos]:
        return False
    tail = s[colon_pos + 1 :].strip()
    if not tail:
        return True
    rem = tail
    for w in _EMPTY_REQ_TAIL_WORDS:
        rem = rem.replace(w, "")
    return all(ch in _EMPTY_REQ_TAIL_CHARS for ch in rem)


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
        if isinstance(raw_rq, str) and (_is_empty_req_stub(raw_rq) or _canon.is_junk_requirement_text(rq_text_peek or raw_rq)):
            _warn(warnings, "UNVERIFIED_EMPTY_REQUIREMENT_STUB", f"{req_path}/text",
                  f"跳过空资格要求小节标题：{raw_rq!r}")
            continue
        req_staged = _scratch_ctx(ctx)
        req_text = _verify_text(
            doc, req_staged, raw_rq, _hint_block(item, "text"),
            f"{req_path}/text", confidence, warnings,
        )
        if req_text is None:
            continue
        if _is_disqualification_reason(req_text.get("value")):
            _warn(warnings, "UNVERIFIED_DISQUALIFICATION_REQUIREMENT", f"{req_path}/text",
                  f"跳过废标/否决原因误入资格要求：{req_text['value']!r}")
            continue
        if _is_empty_req_stub(req_text["value"]) or _canon.is_junk_requirement_text(req_text["value"]):
            _warn(warnings, "UNVERIFIED_EMPTY_REQUIREMENT_STUB", f"{req_path}/text",
                  f"跳过空资格要求小节标题：{req_text['value']!r}")
            continue
        key = (kind, req_text["value"])
        if key in seen:
            continue
        seen.add(key)
        entry: dict = {
            "id": req_staged.new_id("req", lot_key, kind, req_text["value"]),
            "kind": kind,
            "text": req_text,
        }
        if (grade := _verify_text(
            doc, req_staged, item.get("grade_required_quote"), _hint_block(item, "grade_required"),
            f"{req_path}/grade_required", confidence, warnings,
        )) is not None:
            entry["grade_required"] = grade
        used_here = {ref for _, ref in evidence_links([entry])}
        ctx.evidence.update({k: v for k, v in req_staged.evidence.items() if k in used_here})
        out.append(entry)
    return out


def _extract_inline_unit_from_price(doc: Document, price_quote: str, hint_block: int | None):
    for sep in ("/", "／", "每"):
        if sep in price_quote:
            tail = price_quote.split(sep, 1)[1].strip()
            chars: list[str] = []
            for ch in tail:
                if ch in (" ", "（", "(", ")", "）", "，", ",", "；", ";", "。"):
                    break
                chars.append(ch)
            cand = "".join(chars).strip()
            if 1 <= len(cand) <= 8 and cand not in ("元", "万元", "亿元", "人民币"):
                sp = verify_quote_span(doc, cand, hint_block=hint_block)
                if sp is not None:
                    return sp
    return None


def _verify_awarded_items(
    doc: Document,
    ctx: ExtractionContext,
    raw_items: object,
    br_path: str,
    confidence: float,
    warnings: list[dict],
    *,
    pure_invariant_mode: bool = False,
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
        if pure_invariant_mode:
            ok_nm, cleaned_nm, _ = ValidProductNameSpec.validate(name["value"])
            if not ok_nm:
                _warn(warnings, "UNVERIFIED_MODEL_SKU_NAME", f"{item_path}/name",
                      f"模型候选标的名为机构名/表头串列：{name['value']!r}")
                continue
            if cleaned_nm and cleaned_nm != name["value"]:
                c_sp = verify_quote_span(doc, cleaned_nm, hint_block=_hint_block(item, "name"))
                if c_sp is not None:
                    name = item_staged.text(c_sp, confidence=confidence, method="model")
        entry: dict = {"name": name}
        for field_name, quote_key in (
            ("spec", "spec_quote"),
            ("brand", "brand_quote"),
            ("model", "model_quote"),
        ):
            raw_val = item.get(quote_key)
            if field_name in ("brand", "model"):
                q_str, q_hb = _unwrap_quote(raw_val, _hint_block(item, field_name))
                if q_str is not None:
                    trimmed_q = _strip_trailing_deng_quote(q_str)
                    if trimmed_q != q_str:
                        raw_val = {"quote": trimmed_q, "hint_block": q_hb} if q_hb is not None else trimmed_q
            if field_name in ("spec", "model"):
                q_str, q_hb = _unwrap_quote(raw_val, _hint_block(item, field_name))
                if q_str is not None:
                    stripped_q = _strip_spec_label_prefix(q_str)
                    if stripped_q != q_str:
                        raw_val = {"quote": stripped_q, "hint_block": q_hb} if q_hb is not None else stripped_q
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
                if field_name in ("spec", "model") and not is_valid_model_or_spec(
                    val["value"], is_model=(field_name == "model"),
                ):
                    _warn(warnings, "UNVERIFIED_MODEL_SPEC", f"{item_path}/{field_name}",
                          f"模型候选规格/型号为施工概况或模板套话：{val['value']!r}")
                    continue
                entry[field_name] = val

        if "model" in entry and "spec" in entry:
            m_val = entry["model"]["value"].strip()
            s_val = entry["spec"]["value"].strip()
            if m_val.lower() == s_val.lower() or (
                len(m_val) >= 3 and m_val.lower() in s_val.lower() and len(s_val) <= len(m_val) + 12
            ):
                entry.pop("spec", None)

        if (mfr_org := _verify_org(
            doc, item_staged, item.get("manufacturer_quote"), _hint_block(item, "manufacturer"),
            None, None, f"{item_path}/manufacturer", confidence, warnings,
        )) is not None:
            entry["manufacturer"] = mfr_org

        dedup_key = (
            name["value"],
            entry["brand"]["value"] if "brand" in entry else None,
            entry["model"]["value"] if "model" in entry else None,
            entry["spec"]["value"] if "spec" in entry else None,
            _unwrap_quote(item.get("unit_price_quote"))[0],
            _unwrap_quote(item.get("total_price_quote"))[0],
        )
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        qty_q, qty_hb = _unwrap_quote(item.get("quantity_quote"), _hint_block(item, "quantity"))
        if qty_q is not None:
            qty_span = verify_quote_span(doc, qty_q, hint_block=qty_hb, numeric_left_boundary=True)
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
        # Recall fix: resolve unit_price_unit from (a) unit_price_unit_quote, (b) unit_quote, or (c) inline '/台' in unit_price_quote.
        unit_price = _verify_money(
            doc, item_staged, item.get("unit_price_quote"), _hint_block(item, "unit_price"),
            f"{item_path}/unit_price", confidence, warnings,
        )
        if unit_price is not None:
            unit_price_unit = _verify_text(
                doc, item_staged, item.get("unit_price_unit_quote"), _hint_block(item, "unit_price_unit"),
                f"{item_path}/unit_price_unit", confidence, warnings,
            )
            if unit_price_unit is None:
                unit_price_unit = _verify_text(
                    doc, item_staged, item.get("unit_quote"), _hint_block(item, "unit"),
                    f"{item_path}/unit_price_unit", confidence, warnings,
                )
            if unit_price_unit is None:
                up_q, up_hb = _unwrap_quote(item.get("unit_price_quote"), _hint_block(item, "unit_price"))
                if up_q is not None:
                    u_sp = _extract_inline_unit_from_price(doc, up_q, up_hb)
                    if u_sp is not None:
                        unit_price_unit = item_staged.text(u_sp, confidence=confidence, method="model")
            if unit_price_unit is not None:
                entry["unit_price_unit"] = unit_price_unit
                entry["unit_price"] = unit_price

        if (total_price := _verify_money(
            doc, item_staged, item.get("total_price_quote"), _hint_block(item, "total_price"),
            f"{item_path}/total_price", confidence, warnings,
        )) is not None:
            entry["total_price"] = total_price

        if (tax_txt := _verify_text(
            doc, item_staged, item.get("tax_regime_quote"), _hint_block(item, "tax_regime"),
            f"{item_path}/tax_regime", confidence, warnings,
        )) is not None:
            tv = tax_txt["value"]
            if any(k in tv for k in ("不含税", "未税", "除税")):
                treg = "tax_excluded"
            elif "%" in tv or "％" in tv or "税率" in tv:
                treg = "vat_rate_stated"
            elif re.search(r"(?<!不)(?:含\s*税(?:总价|单价|金额|报价|价)?|含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|包含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|价税合计|包税)", tv):
                treg = "tax_included"
            else:
                treg = "unknown"
            entry["tax_regime"] = treg
            entry["tax_regime_prov"] = copy.deepcopy(tax_txt["prov"])

        if (dscope := _verify_text(
            doc, item_staged, item.get("delivery_scope_quote"), _hint_block(item, "delivery_scope"),
            f"{item_path}/delivery_scope", confidence, warnings,
        )) is not None:
            entry["delivery_scope"] = dscope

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
            if _canon.is_sme_unchecked_only(raw_s):
                continue
            cleaned_sme = _canon.clean_sme_policy(raw_s) or ""
            if not cleaned_sme or _is_title_leak_sme(cleaned_sme):
                if cleaned_sme:
                    _warn(warnings, "UNVERIFIED_MODEL_SME_POLICY", f"{lot_path}/conditions/{field_name}",
                          f"模型候选 sme_policy 疑似误抓项目标题：{cleaned_sme!r}")
                continue
            raw_val = {"quote": cleaned_sme, "hint_block": sme_hb} if sme_hb is not None else cleaned_sme
        if field_name == "imported_products":
            imp_q, imp_hb = _unwrap_quote(raw_val, _hint_block(raw_cond, field_name))
            if imp_q is None:
                continue
            imp_span = verify_quote_span(doc, imp_q, hint_block=imp_hb) or verify_quote_span_lenient(doc, imp_q, hint_block=imp_hb)
            if imp_span is not None:
                imp_span = _extend_span_across_template_var(doc, imp_span)
                if not _canon.clean_checkbox_policy(imp_span.text):
                    continue
                val = ctx.text(imp_span, confidence=confidence, method="model")
                cond[field_name] = val
            else:
                _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"{lot_path}/conditions/{field_name}",
                      f"模型候选文本未在原文逐字命中：{imp_q!r}")
            continue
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


_SEARCH_KEYWORD_STOPWORDS = frozenset({
    "招标公告", "采购公告", "中标公告", "成交公告", "中标结果公示", "结果公示",
    "采购项目", "招标项目", "本项目", "项目", "采购", "招标", "投标",
    "供应商", "投标人", "采购人", "招标人", "代理机构", "有限公司",
    "政府采购", "公开招标", "竞争性磋商", "竞争性谈判", "询价", "单一来源",
    "服务", "货物", "工程",
})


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
        if tag in ("专门面向中小企业", "专门面向中小微企业"):
            unit_txt = doc.blocks[span.block].get("text", "") if 0 <= span.block < len(doc.blocks) else ""
            pre_ctx = unit_txt[max(0, span.char_start - 10) : span.char_start]
            if _canon.is_sme_semantic_negated(span.text, pre_ctx):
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






_APPROVAL_DOC_CODE_CUES = ("发改", "批复", "核准", "备案", "立项")


def _is_approval_doc_code(val: str) -> bool:
    from miaoqia.sdk.fingerprint import is_ndrc_approval_code
    s = val.strip()
    if is_ndrc_approval_code(s):
        return True
    return "号" in s and any(c in s for c in _APPROVAL_DOC_CODE_CUES)


def _evidence_span_locator(evidence_map: dict[str, dict], obj: object) -> tuple[int, int, int] | None:
    if not isinstance(obj, dict):
        return None
    prov = obj.get("prov")
    if not isinstance(prov, dict):
        return None
    ref = prov.get("evidence_ref")
    if not isinstance(ref, str) or ref not in evidence_map:
        return None
    ev = evidence_map[ref]
    loc = ev.get("locator") if isinstance(ev, dict) else None
    if not isinstance(loc, dict):
        return None
    blk = loc.get("block")
    cs = loc.get("char_start")
    ce = loc.get("char_end")
    if isinstance(blk, int) and isinstance(cs, int) and isinstance(ce, int):
        return (blk, cs, ce)
    return None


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


def _base_has_valid_award_winner(base_fact: dict) -> bool:
    for lt in base_fact.get("lots") or ():
        if not isinstance(lt, dict):
            continue
        for br in lt.get("bid_results") or ():
            if not isinstance(br, dict):
                continue
            if br.get("stage") == "candidate" or br.get("is_winner") is False:
                continue
            bidder = br.get("bidder")
            if isinstance(bidder, dict) and str(bidder.get("name_raw") or "").strip():
                return True
    return False


def _cand_has_candidate_results(candidate: dict) -> bool:
    for lt in candidate.get("lots") or ():
        if not isinstance(lt, dict):
            continue
        for br in lt.get("bid_results") or ():
            if not isinstance(br, dict):
                continue
            b_q = _unwrap_quote(br.get("bidder_quote"))[0]
            if not (isinstance(b_q, str) and b_q.strip()):
                continue
            if br.get("stage") == "candidate" or (
                br.get("is_winner") is False
                and isinstance(br.get("rank"), int)
                and not isinstance(br.get("rank"), bool)
            ):
                return True
    return False


def _cand_has_award_winner(candidate: dict) -> bool:
    for lt in candidate.get("lots") or ():
        if not isinstance(lt, dict):
            continue
        for br in lt.get("bid_results") or ():
            if not isinstance(br, dict):
                continue
            b_q = _unwrap_quote(br.get("bidder_quote"))[0]
            if not (isinstance(b_q, str) and b_q.strip()):
                continue
            if br.get("stage") != "candidate" and br.get("is_winner") is not False:
                return True
    return False


def _cand_has_contract_evidence(candidate: dict) -> bool:
    ctr = candidate.get("contract")
    if not isinstance(ctr, dict):
        return False
    sup_q = _unwrap_quote(ctr.get("supplier_quote"))[0]
    amt_q = _unwrap_quote(ctr.get("amount_quote"))[0]
    return bool(
        (isinstance(sup_q, str) and sup_q.strip())
        or (isinstance(amt_q, str) and amt_q.strip())
    )


def verify_model_extraction(
    doc: Document,
    ctx: ExtractionContext,
    candidate: dict,
    *,
    default_confidence: float = 0.85,
    base_fact: dict | None = None,
    base_evidence: dict[str, dict] | None = None,
    pure_invariant_mode: bool = False,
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
    base_nt: str | None = None
    promoted_nt = False
    if enrichment_mode:
        base_nt = base_fact["notice_type"]
        notice_type = base_nt
        cand_nt = candidate.get("notice_type")
        base_title_txt = (
            (base_fact.get("title") or {}).get("value", "")
            if isinstance(base_fact.get("title"), dict)
            else ""
        )
        base_has_bid_results = any(
            isinstance(lt, dict) and lt.get("bid_results")
            for lt in (base_fact.get("lots") or ())
        )
        if (
            (
                notice_type in ("amendment", "clarification", "tender")
                or (notice_type == "award" and not base_has_bid_results and not base_fact.get("result_details_pending"))
            )
            and cand_nt in ("termination", "failure")
            and (body_term is not None or any(c in base_title_txt for c in _TERMINATION_OR_FAILURE_TITLE_CUES))
        ):
            notice_type = cand_nt
        elif notice_type == "tender" and not any(c in base_title_txt for c in _TERMINATION_OR_FAILURE_TITLE_CUES):
            if any(c in base_title_txt for c in _CLARIFICATION_TITLE_CUES) and not any(c in base_title_txt for c in _AMENDMENT_TITLE_CUES):
                notice_type = "clarification"
            elif any(c in base_title_txt for c in _AMENDMENT_TITLE_CUES):
                notice_type = "amendment"
            elif (
                cand_nt in ("award", "candidate", "contract")
                and not base_has_bid_results
                and not isinstance(base_fact.get("contract"), dict)
                and (
                    (cand_nt == "award" and _cand_has_award_winner(candidate))
                    or (cand_nt == "candidate" and _cand_has_candidate_results(candidate))
                    or (cand_nt == "contract" and _cand_has_contract_evidence(candidate))
                )
            ):
                notice_type = cand_nt
                promoted_nt = True
        elif (
            notice_type == "award"
            and cand_nt == "candidate"
            and not _base_has_valid_award_winner(base_fact)
            and _cand_has_candidate_results(candidate)
        ):
            notice_type = "candidate"
            promoted_nt = True
        elif (
            notice_type == "candidate"
            and cand_nt == "award"
            and "候选人" not in base_title_txt
            and "评标结果公示" not in base_title_txt
            and _cand_has_award_winner(candidate)
        ):
            notice_type = "award"
            promoted_nt = True
        elif (
            notice_type in ("other", "inquiry", "consultation", "amendment")
            and cand_nt in ("award", "candidate", "contract")
            and not base_has_bid_results
            and not isinstance(base_fact.get("contract"), dict)
            and (
                (cand_nt == "award" and _cand_has_award_winner(candidate))
                or (cand_nt == "candidate" and _cand_has_candidate_results(candidate))
                or (cand_nt == "contract" and _cand_has_contract_evidence(candidate))
            )
        ):
            notice_type = cand_nt
            promoted_nt = True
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
            if any(c in tval for c in _TERMINATION_OR_FAILURE_TITLE_CUES) or body_term is not None:
                if body_term is not None and body_term[0] in ("failed_bid", "voided"):
                    notice_type = "failure"
                else:
                    notice_type = "failure" if ("废标" in tval or "流标" in tval or "失败" in tval) else "termination"
                fact["notice_type"] = notice_type
            elif any(c in tval for c in _CLARIFICATION_TITLE_CUES) and not any(c in tval for c in _AMENDMENT_TITLE_CUES):
                notice_type = "clarification"
                fact["notice_type"] = notice_type
            elif any(c in tval for c in _AMENDMENT_TITLE_CUES):
                notice_type = "amendment"
                fact["notice_type"] = notice_type

    doc_full_text = _doc_full_text(doc)

    for field_name, quote_key in (
        ("notice_code", "notice_code_quote"),
        ("project_code", "project_code_quote"),
        ("approval_code", "approval_code_quote"),
        ("funding_source", "funding_source_quote"),
    ):
        raw_fld = candidate.get(quote_key)
        fld_hb = _hint_block(candidate, field_name)
        if field_name in ("project_code", "notice_code"):
            q_str, q_hb = _unwrap_quote(raw_fld, fld_hb)
            if q_str is not None:
                sp = verify_quote_span(doc, q_str, hint_block=q_hb) or verify_quote_span_lenient(doc, q_str, hint_block=q_hb)
                if sp is not None:
                    sp = narrow_code_span(sp)
                    if sp is None or STRICT_HTML_TAG_RE.search(sp.text):
                        continue
                    if field_name == "project_code" and _is_approval_doc_code(sp.text):
                        from miaoqia.sdk.fingerprint import is_ndrc_approval_code
                        if is_ndrc_approval_code(sp.text):
                            fact.setdefault("approval_code", staged.text(sp, confidence=confidence, method="model"))
                        else:
                            _warn(
                                warnings,
                                "UNVERIFIED_MODEL_APPROVAL_CODE",
                                "/project_code",
                                f"模型候选项目编号疑似立项/发改批复文号，已忽略：{sp.text!r}",
                            )
                        continue
                    fact[field_name] = staged.text(sp, confidence=confidence, method="model")
                    continue
        if (val := _verify_text(doc, staged, raw_fld, fld_hb,
                                f"/{field_name}", confidence, warnings)) is not None:
            if field_name in ("project_code", "notice_code") and STRICT_HTML_TAG_RE.search(val["value"]):
                continue
            if field_name == "project_code" and _is_approval_doc_code(val["value"]):
                from miaoqia.sdk.fingerprint import is_ndrc_approval_code
                if is_ndrc_approval_code(val["value"]):
                    fact.setdefault("approval_code", val)
                else:
                    _warn(
                        warnings,
                        "UNVERIFIED_MODEL_APPROVAL_CODE",
                        "/project_code",
                        f"模型候选项目编号疑似立项/发改批复文号，已忽略：{val['value']!r}",
                    )
                continue
            fact[field_name] = val

    target_lot_key = extract_lot_key_from_title_single((fact.get("title") or {}).get("value") or "")

    title_val_for_org = (fact.get("title") or {}).get("value") or ((base_fact or {}).get("title") or {}).get("value") or ""
    eligible_buyer_blocks = _eligible_buyer_block_indices(doc)
    for field_name in ("buyer", "agency", "project_owner", "single_source_supplier"):
        if field_name == "buyer":
            b_scratch = _scratch_ctx(staged)
            org = _verify_org(
                doc, b_scratch,
                candidate.get("buyer_quote"), _hint_block(candidate, "buyer"),
                candidate.get("buyer_uscc_quote"), _hint_block(candidate, "buyer_uscc"),
                "/buyer", confidence, warnings,
            )
            if org is not None:
                b_q, b_hint = _unwrap_quote(candidate.get("buyer_quote"), _hint_block(candidate, "buyer"))
                b_sp = verify_quote_span(doc, b_q, hint_block=b_hint) if b_q else None
                if b_sp is not None and b_sp.block not in eligible_buyer_blocks:
                    _warn(warnings, "UNVERIFIED_MODEL_PERF_BUYER", "/buyer", "模型候选采购人位于过往业绩区块/表格，已忽略")
                    continue
                if is_trading_center_or_gov_proc_center(org.get("name_raw")) and not _is_center_self_procurement_title(title_val_for_org, org.get("name_raw") or ""):
                    if "agency" not in fact:
                        used_b = {ref for _, ref in evidence_links([org])}
                        staged.evidence.update({k: v for k, v in b_scratch.evidence.items() if k in used_b})
                        fact["agency"] = org
                    continue
                used_b = {ref for _, ref in evidence_links([org])}
                staged.evidence.update({k: v for k, v in b_scratch.evidence.items() if k in used_b})
                fact["buyer"] = org
            continue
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
            reject_total_investment=True,
            reject_agency_fee=(field_name == "award_amount"),
            target_lot_key=(target_lot_key if field_name == "budget" else None),
        )) is not None:
            fact[field_name] = money

    max_price_scratch = _scratch_ctx(staged)
    if (mp_money := _verify_money(
        doc, max_price_scratch, candidate.get("max_price_quote"),
        _hint_block(candidate, "max_price"),
        "/max_price", confidence, warnings, allow_unit_price=False,
        reject_total_investment=True,
        target_lot_key=target_lot_key,
    )) is not None:
        if _is_implausible_unit_max_price(mp_money, fact.get("budget")):
            budget_val = (fact.get("budget") or {}).get("value")
            detail = (
                f"最高限价 {mp_money.get('value')} 远低于预算 {budget_val}，疑似单价限价已忽略"
                if budget_val is not None
                else f"最高限价 {mp_money.get('value')} 金额过小，疑似单价限价已忽略"
            )
            _warn(warnings, "UNVERIFIED_MODEL_UNIT_PRICE", "/max_price", detail)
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
              "候选预算显著高于最高限价或属于宏观概算/总投资，已忽略")

    pub_scratch = _scratch_ctx(staged)
    if (parsed_pub := _verify_instant(
        doc, pub_scratch, candidate.get("published_at_quote"), _hint_block(candidate, "published_at"),
        "/published_at", confidence, warnings,
    )) is not None:
        pub_q, pub_hint = _unwrap_quote(candidate.get("published_at_quote"), _hint_block(candidate, "published_at"))
        pub_sp = verify_quote_span(doc, pub_q, hint_block=pub_hint) if pub_q else None
        is_pub_range = False
        if pub_sp is not None and 0 <= pub_sp.block < len(doc.blocks):
            blk_txt = (doc.blocks[pub_sp.block].get("text") or "")
            prefix_24 = blk_txt[max(0, pub_sp.char_start - 24) : pub_sp.char_start]
            if re.search(r"公示时间\s*[：:]\s*自?$", prefix_24):
                tail_40 = blk_txt[pub_sp.char_start : min(len(blk_txt), pub_sp.char_end + 32)]
                if _PUBLICITY_RANGE_RE.search(tail_40):
                    is_pub_range = True
        pub_dt = _parse_iso_dt(parsed_pub.get("value"))
        anchor_dt = _parse_iso_dt((base_fact or {}).get("observed_at")) or datetime.now(timezone.utc)
        cst_tz = timezone(timedelta(hours=8))
        pub_cst_day = pub_dt.astimezone(cst_tz).date() if (pub_dt is not None and pub_dt.tzinfo is not None) else None
        anchor_cst_day = anchor_dt.astimezone(cst_tz).date()
        if is_pub_range:
            _warn(
                warnings,
                "UNVERIFIED_MODEL_FUTURE_DATE",
                "/published_at",
                "模型候选发布时间来自公示期起止区间，已忽略",
            )
        elif pub_dt is not None and pub_dt.tzinfo is not None and (
            pub_dt > anchor_dt + timedelta(hours=24) or (pub_cst_day is not None and pub_cst_day > anchor_cst_day)
        ):
            _warn(
                warnings,
                "UNVERIFIED_MODEL_FUTURE_DATE",
                "/published_at",
                f"模型候选发布时间 {parsed_pub.get('value')} 晚于观察锚点超过 24 小时，疑似未来年份幻觉已忽略",
            )
        else:
            used_pub = {ref for _, ref in evidence_links([parsed_pub])}
            staged.evidence.update({k: v for k, v in pub_scratch.evidence.items() if k in used_pub})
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
        )
        source_area_span = find_source_area_region_span(doc) if fallback_span is None else None
        approval_code_span = find_approval_code_span(doc) if fallback_span is None else None
        fallback_loc = resolve_fallback_location(
            doc,
            staged,
            loc_span=fallback_span,
            project_code_span=pcode_loc_span,
            title_span=title_loc_span,
            source_area_span=source_area_span,
            approval_code_span=approval_code_span,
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
                (any(c in title_txt for c in _SOE_ORG_TITLE_CUES) or any(c in buyer_txt for c in _SOE_ORG_TITLE_CUES))
                and not any(c in doc_full_text for c in _GOV_PROC_CUES)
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
    title_for_method = (
        (fact.get("title") or {}).get("value")
        if isinstance(fact.get("title"), dict)
        else ((base_fact or {}).get("title") or {}).get("value") if isinstance(base_fact, dict) else None
    )
    emall_m = extract_emall_method(title_for_method) if isinstance(title_for_method, str) else None
    if isinstance(method, str) and method in VALID_METHODS:
        fact["method"] = (
            emall_m
            if (emall_m is not None and method in ("comparison", "inquiry", "other", "direct"))
            else method
        )
    elif emall_m is not None:
        fact["method"] = emall_m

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
        doc, staged, candidate.get("subject_categories"), anchor_title_text, anchor_title_locator, confidence, warnings,
        pure_invariant_mode=pure_invariant_mode,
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
            if "废标" in str(ending_reason.get("value") or "") or (body_term is not None and body_term[0] == "voided"):
                ending_sec["ending_type"] = "voided"
                fact["notice_type"] = "failure"
        elif body_term is not None and body_term[0] == "voided":
            ending_sec["ending_type"] = "voided"
            fact["notice_type"] = "failure"
        fact["ending"] = ending_sec
    if not enrichment_mode and notice_type == "acceptance" and "acceptance" not in fact and "title" in fact:
        fact["acceptance"] = {"id": staged.new_id("acc", fact["title"]["value"])}

    pending_quote, pending_hint = _unwrap_quote(
        candidate.get("result_details_pending_quote"), _hint_block(candidate, "result_details_pending")
    )
    if pending_quote is not None and notice_type in ("award", "candidate"):
        if _has_pending_attachment_cue(pending_quote) and verify_quote_span(doc, pending_quote, hint_block=pending_hint) is not None:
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
            if supplier is not None:
                ctr_obj["supplier"] = supplier
            if amount is not None:
                ctr_obj["amount"] = amount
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
            if (c_items := _verify_awarded_items(
                doc, contract_staged, contract_cand.get("items"), "/contract", confidence, warnings,
                pure_invariant_mode=pure_invariant_mode,
            )):
                ctr_obj["items"] = c_items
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
                reject_total_investment=True,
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
                      "标段候选预算显著高于最高限价或属于宏观概算/总投资，已忽略")

            eval_m = raw_lot.get("evaluation_method")
            if isinstance(eval_m, str) and eval_m in VALID_EVALUATION_METHODS:
                lot_obj["evaluation_method"] = eval_m

            if isinstance(raw_lot.get("consortium_allowed"), bool):
                lot_obj["consortium_allowed"] = raw_lot["consortium_allowed"]

            if isinstance(raw_lot.get("authorization_required"), bool):
                auth_val = raw_lot["authorization_required"]
                if auth_val and not _canon.has_oem_auth_positive_cue(doc_full_text):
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
                    if _has_pending_attachment_cue(bidder_quote):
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
                            reject_agency_fee=True,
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
                            if _has_pending_attachment_cue(m_quote):
                                if notice_type in ("award", "candidate"):
                                    fact["result_details_pending"] = True
                                    _warn(warnings, "RESULT_DETAILS_PENDING",
                                          f"{br_path}/consortium_members/{m_idx}",
                                          "联合体成员标注为详见附件，未伪造组织实体")
                                continue
                            m_stripped = _strip_org_label_prefix(m_quote).strip()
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
                        doc, staged, raw_br.get("awarded_items"), br_path, confidence, warnings,
                        pure_invariant_mode=pure_invariant_mode,
                    )):
                        entry["awarded_items"] = awarded_items

                    bid_results.append(entry)

            if bid_results:
                lot_obj["bid_results"] = _fold_same_rank_candidate_consortiums_facts(bid_results)
            if notice_type in ("award", "contract") and lot_obj.get("items"):
                has_awarded_items = any(
                    isinstance(br, dict) and bool(br.get("awarded_items"))
                    for br in (lot_obj.get("bid_results") or ())
                ) or (isinstance(fact.get("contract"), dict) and bool(fact["contract"].get("items")))
                if has_awarded_items:
                    lot_obj.pop("items", None)
            lots.append(lot_obj)

    fact["lots"] = lots or [{"lot_key": "1"}]
    if promoted_nt and base_nt is not None:
        cur_nt = fact.get("notice_type")
        if cur_nt == "candidate" and not any(
            isinstance(br, dict) and br.get("stage") == "candidate"
            for lt in fact["lots"]
            if isinstance(lt, dict)
            for br in (lt.get("bid_results") or ())
        ):
            fact["notice_type"] = base_nt
            notice_type = base_nt
        elif cur_nt == "award" and not any(
            isinstance(br, dict) and br.get("stage") == "award" and br.get("is_winner") is True
            for lt in fact["lots"]
            if isinstance(lt, dict)
            for br in (lt.get("bid_results") or ())
        ):
            fact["notice_type"] = base_nt
            notice_type = base_nt
        elif cur_nt == "contract" and not (
            isinstance(fact.get("contract"), dict)
            and (fact["contract"].get("supplier") or fact["contract"].get("amount"))
        ):
            fact["notice_type"] = base_nt
            notice_type = base_nt
    if (
        notice_type == "award"
        and isinstance(candidate.get("contract"), dict)
        and isinstance(candidate["contract"].get("items"), list)
        and candidate["contract"]["items"]
        and not (
            candidate["contract"].get("supplier_quote")
            or candidate["contract"].get("amount_quote")
        )
    ):
        award_winners = [
            br
            for lt in fact["lots"]
            if isinstance(lt, dict)
            for br in (lt.get("bid_results") or ())
            if isinstance(br, dict) and br.get("stage") == "award" and br.get("is_winner") is True
        ]
        if len(award_winners) == 1:
            recovered_items = _verify_awarded_items(
                doc, staged, candidate["contract"]["items"], "/lots/0/bid_results/0",
                confidence, warnings, pure_invariant_mode=pure_invariant_mode,
            )
            if recovered_items:
                dst_items = award_winners[0].setdefault("awarded_items", [])
                seen_rec = {
                    (
                        (it.get("name") or {}).get("value") if isinstance(it.get("name"), dict) else None,
                        (it.get("brand") or {}).get("value") if isinstance(it.get("brand"), dict) else None,
                        (it.get("model") or {}).get("value") if isinstance(it.get("model"), dict) else None,
                        (it.get("spec") or {}).get("value") if isinstance(it.get("spec"), dict) else None,
                        (it.get("unit_price") or {}).get("value") if isinstance(it.get("unit_price"), dict) else None,
                        (it.get("total_price") or {}).get("value") if isinstance(it.get("total_price"), dict) else None,
                    )
                    for it in dst_items
                    if isinstance(it, dict)
                }
                for it in recovered_items:
                    rk = (
                        (it.get("name") or {}).get("value") if isinstance(it.get("name"), dict) else None,
                        (it.get("brand") or {}).get("value") if isinstance(it.get("brand"), dict) else None,
                        (it.get("model") or {}).get("value") if isinstance(it.get("model"), dict) else None,
                        (it.get("spec") or {}).get("value") if isinstance(it.get("spec"), dict) else None,
                        (it.get("unit_price") or {}).get("value") if isinstance(it.get("unit_price"), dict) else None,
                        (it.get("total_price") or {}).get("value") if isinstance(it.get("total_price"), dict) else None,
                    )
                    if rk not in seen_rec:
                        dst_items.append(it)
                        seen_rec.add(rk)
    if notice_type in ("award", "contract") and isinstance(fact.get("budget"), dict):
        b_loc = _evidence_span_locator(staged.evidence, fact["budget"])
        if b_loc is not None:
            award_locs: set[tuple[int, int, int]] = set()
            for top_obj in (
                fact.get("award_amount"),
                (fact.get("contract") or {}).get("amount") if isinstance(fact.get("contract"), dict) else None,
            ):
                loc = _evidence_span_locator(staged.evidence, top_obj)
                if loc is not None:
                    award_locs.add(loc)
            for lt in fact["lots"]:
                if not isinstance(lt, dict):
                    continue
                for br in lt.get("bid_results") or ():
                    if isinstance(br, dict):
                        loc = _evidence_span_locator(staged.evidence, br.get("price"))
                        if loc is not None:
                            award_locs.add(loc)
            if b_loc in award_locs:
                fact.pop("budget", None)
                _warn(
                    warnings,
                    "UNVERIFIED_MODEL_BUDGET_EQUALS_AWARD_SPAN",
                    "/budget",
                    "终局公告候选预算与中标/合同金额指向同一原文跨度，已忽略",
                )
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

    VerificationChain.default().run(
        VerificationState(
            doc=doc,
            ctx=staged,
            fact=fact,
            warnings=warnings,
            base_fact=base_fact,
            base_evidence=base_evidence,
        )
    )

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
