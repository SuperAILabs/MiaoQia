"""Ordered Extract-then-Verify rule chain (VerificationRule) and shared guards for procurement LLM extraction."""
from __future__ import annotations

from abc import ABC, abstractmethod
import copy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import math
import re

from miaoqia.sdk import (
    Document,
    ExtractionContext,
    verify_quote_span,
    verify_quote_span_lenient,
)
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.canon import (
    classify_title_subject_categories as _classify_title_subject_categories,
    is_blocked_medical_consumables_title as _is_blocked_medical_consumables_title,
    is_blocked_medical_title,
    is_disqualification_reason_text as _is_disqualification_reason_text,
)
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.extraction import _lenient_norm_with_map
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE
from miaoqia.sdk.validation import evidence_links
from miaoqia.sdk.zh import UNITS as MONEY_UNITS

from .spec_filter import is_valid_model_or_spec
from ._common import is_junk_org_name
from .table_grid import (
    AwardTableColumnStrategy,
    CandidateTableColumnStrategy,
    DOMTableGridParser,
    KV_AWARD_WINNER,
    KV_CANDIDATE_LABEL,
    LotKeyCellSpec,
    ParsedTableGrid,
    USCC_EXACT,
    _KV_CONSORTIUM_MEMBER_RE,
    _clean_kv_label,
    _detect_lot_cols,
    has_real_org_suffix,
    is_footnote_or_junk_lot_key,
    is_lot_header,
    normalize_lot_key,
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
_USCC_CHARS = frozenset("0123456789ABCDEFGHJKLMNPQRTUWXY")
_ORG_LABEL_PREFIXES = (
    "采购人", "采购单位", "招标人", "招标单位", "发包人", "招标代理机构", "采购代理机构",
    "代理机构", "中标人", "中标供应商", "成交供应商", "供应商", "建设单位", "项目业主", "需求单位",
)


def _is_valid_uscc(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 18:
        return False
    return (
        all(ch in _USCC_CHARS for ch in value[:2])
        and value[2:8].isascii()
        and value[2:8].isdigit()
        and all(ch in _USCC_CHARS for ch in value[8:])
    )


def _is_positive_decimal(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    parts = value.split(".")
    if len(parts) > 2:
        return False
    return all(p.isascii() and p.isdigit() for p in parts)


def _has_pending_attachment_cue(text: str) -> bool:
    return (
        "详见附件" in text or "见附件" in text
        or "详见PDF附件" in text or "详见pdf附件" in text
        or "见PDF附件" in text or "见pdf附件" in text
    )


def _strip_org_label_prefix(text: str) -> str:
    for pfx in _ORG_LABEL_PREFIXES:
        if text.startswith(pfx):
            rest = text[len(pfx):].lstrip()
            if rest and rest[0] in ("：", ":"):
                return rest[1:].lstrip()
    return text


_AGENCY_FEE_CONTEXT_CUES = (
    "代理服务收费", "代理服务费", "招标代理费", "采购代理费", "服务收费",
    "收费金额", "保证金", "工本费", "标书费", "文件售价",
)
_AWARD_MONEY_CONTEXT_CUES = (
    "中标金额", "成交金额", "中标价", "成交价", "中标（成交）金额",
    "中标(成交)金额", "合同金额", "中标总价",
)
_ELIG_CONSORTIUM_RULE_CUES = (
    "不得", "须", "应当", "要求", "不超过", "协议", "具备", "资质",
    "接受联合体", "不接受", "联合体投标",
)
_ELIG_ORG_ROSTER_CUES = (
    "牵头人：", "牵头人:", "联合体成员：", "联合体成员:", "成员单位：", "成员单位:",
    "中标人：", "中标人:", "中标单位：", "中标单位:", "中标供应商：", "中标供应商:",
    "有限公司", "有限责任公司", "股份有限公司", "研究院", "设计院", "研究所", "事务所",
)


def _is_agency_fee_context(text: str) -> bool:
    return any(c in text for c in _AGENCY_FEE_CONTEXT_CUES)


def _is_award_money_context(text: str) -> bool:
    return any(c in text for c in _AWARD_MONEY_CONTEXT_CUES)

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
# Delete dead _LLM_LOT_KEY_STRIP_RE (retired in W3-A)
_PARA_LOT_HEAD_RE = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.．]\s*|[（(][一二三四五六七八九十\d]+[）)]\s*)?"
    r"(?:第\s*([一二三四五六七八九十\d]+|[A-Za-z]{1,6}[-_]?\d{1,3}[A-Za-z]?)\s*(?:采购包|包件|标段|标包|分包|包|标)"
    r"|(?:采购包|包件|标段|标包|分包|包)\s*([一二三四五六七八九十\dA-Za-z]+))"
    r"(?:\s*[：:（(].*)?$"
)

_is_disqualification_reason = _is_disqualification_reason_text
_MONEY_MENTION_RE = re.compile(
    r"(?<![0-9.])([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*(亿元|万元|元|(?:亿|万)(?![人次平立吨千克米公里条份台套辆户家亩]))"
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
_QUAL_CLAIM_RE = re.compile(
    r"(?:特级|一级|二级|三级|甲级|乙级|丙级)(?:及以上)?资质|ISO\s*\d{4,5}|三级甲等|三甲"
    r"|医疗器械(?:生产|经营)许可证|安全生产许可证|许可证|备案凭证|备案证"
    r"|(?:一级|二级|注册)?建造师|执业资格|GMP|GSP|CMA|CNAS|CMMI\s*\d|等保[一二三四]级"
)
_BRIEF_AUTH_CLAIM_PHRASES = ("原厂专项授权", "原厂授权", "厂家授权")
_BRIEF_SME_CLAIM_PHRASE = "专门面向中小企业"
_MAX_DECISION_BRIEF_CITATIONS = 6


def _validate_confidence(value: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or math.isnan(value)
        or not (0.0 <= value <= 1.0)
    ):
        raise ValueError(f"default_confidence must be a finite number in [0, 1], got {value!r}")
    return float(value)


def _warn(warnings: list[dict], code: str, field_path: str, message: str) -> None:
    warnings.append({"code": code, "field_path": field_path, "message": message})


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


def _hint_block(mapping: dict, key: str) -> int | None:
    for candidate_key in (f"{key}_hint_block", f"{key}_block", "hint_block"):
        val = mapping.get(candidate_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _is_junk_org_placeholder(name: object) -> bool:
    return is_junk_org_name(name)


def _is_junk_brand(value: str | None) -> bool:
    return _canon.is_junk_brand(value)


def _is_title_leak_sme(value: str) -> bool:
    return _canon.is_title_leak_sme_policy(value)


def _doc_full_text(doc: Document) -> str:
    return "\n".join(u.text for u in doc.units() if getattr(u, "text", None))


def _clean_single_line(value: object, *, min_len: int, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).strip()
    if len(cleaned) < min_len or len(cleaned) > max_len:
        return None
    return cleaned


def _canonicalize_llm_lot_key(raw: object, default: str) -> str:
    if raw is None:
        return default
    s = re.sub(r"\s+", "", str(raw)).rstrip("：:")
    if not s:
        return default
    for open_c, close_c in (("【", "】"), ("[", "]"), ("（", "）"), ("(", ")")):
        if s.startswith(open_c):
            close_idx = s.find(close_c)
            if 1 <= close_idx <= 17:
                inner = s[1:close_idx].strip()
                inner_stripped = inner
                while True:
                    changed = False
                    for unit_suf in ("采购包", "标段", "标包", "分包", "包件", "标项", "包", "标"):
                        if inner_stripped.endswith(unit_suf) and len(inner_stripped) > len(unit_suf):
                            inner_stripped = inner_stripped[: -len(unit_suf)]
                            changed = True
                    if not changed:
                        break
                if inner_stripped and (
                    am := ALPHANUM_LOT_CODE_RE.fullmatch(
                        inner_stripped.upper() if inner_stripped.isascii() else inner_stripped
                    )
                ):
                    return am.group(1)
                norm_inner = normalize_lot_key(inner)
                if (
                    norm_inner
                    and len(norm_inner) <= 16
                    and norm_inner != s
                    and (
                        any(ch.isascii() and ch.isalnum() for ch in norm_inner)
                        or norm_inner in _LLM_LOT_CN_NUM
                    )
                ):
                    return norm_inner
    stripped_unit = re.sub(r"(?:采购包|标段|标包|分包|包件|标项|包|标)+$", "", s)
    if stripped_unit and (am := ALPHANUM_LOT_CODE_RE.fullmatch(stripped_unit.upper() if stripped_unit.isascii() else stripped_unit)):
        return am.group(1)
    norm = normalize_lot_key(s)
    if norm:
        return norm
    return default


def _verify_quote_in_block_row(
    doc: Document,
    quote: object,
    *,
    block_index: int,
    row_index: int | None = None,
) -> Span | None:
    """Strictly verify quote inside doc.blocks[block_index] (and rows[row_index] when provided) without whole-doc fallback."""
    if not isinstance(quote, str) or not quote.strip():
        return None
    if isinstance(block_index, bool) or not isinstance(block_index, int) or not (0 <= block_index < len(doc.blocks)):
        return None
    blk = doc.blocks[block_index]
    if not isinstance(blk, dict):
        return None
    units: list[TextUnit] = []
    if blk.get("kind") != "table":
        if row_index is not None:
            return None
        btext = str(blk.get("text") or "")
        if btext:
            units.append(TextUnit(btext, block_index))
    else:
        rows = blk.get("rows")
        if not isinstance(rows, list):
            return None
        seen_origins: set[tuple[int, int]] = set()
        if row_index is not None:
            if isinstance(row_index, bool) or not isinstance(row_index, int) or not (0 <= row_index < len(rows)):
                return None
            target_rows = [(row_index, rows[row_index])]
        else:
            target_rows = list(enumerate(rows))
        for r_i, row in target_rows:
            if not isinstance(row, list):
                continue
            for c_i, cell in enumerate(row):
                if not isinstance(cell, dict):
                    continue
                cov = cell.get("covered_by")
                if isinstance(cov, dict) and isinstance(cov.get("row"), int) and isinstance(cov.get("col"), int):
                    orig_r, orig_c = cov["row"], cov["col"]
                else:
                    orig_r, orig_c = r_i, c_i
                if (orig_r, orig_c) in seen_origins:
                    continue
                seen_origins.add((orig_r, orig_c))
                if not (0 <= orig_r < len(rows)) or not isinstance(rows[orig_r], list) or not (0 <= orig_c < len(rows[orig_r])):
                    continue
                orig_cell = rows[orig_r][orig_c]
                if not isinstance(orig_cell, dict) or orig_cell.get("covered_by"):
                    continue
                ctext = str(orig_cell.get("text") or "")
                if ctext:
                    units.append(TextUnit(ctext, block_index, orig_r, orig_c))

    if not units:
        return None

    def _match_in_units(candidate: str) -> Span | None:
        for unit in units:
            pos = unit.text.find(candidate)
            if pos >= 0:
                span = unit.span(pos, pos + len(candidate))
                if doc.quote(span.locator()) == candidate:
                    return span
        norm_cand, _ = _lenient_norm_with_map(candidate)
        if not norm_cand:
            return None
        for unit in units:
            norm_unit, idx_map = _lenient_norm_with_map(unit.text)
            pos = norm_unit.find(norm_cand)
            if pos >= 0:
                orig_start = idx_map[pos]
                orig_end = idx_map[pos + len(norm_cand) - 1] + 1
                span = unit.span(orig_start, orig_end)
                if span.text == unit.text[orig_start:orig_end] and doc.quote(span.locator()) == span.text:
                    return span
        return None

    if (direct := _match_in_units(quote)) is not None:
        return direct
    if any(sep in quote for sep in ("|", "……", "...", "…")):
        parts = [quote]
        for sep in ("|", "……", "...", "…"):
            next_parts: list[str] = []
            for p in parts:
                next_parts.extend(p.split(sep))
            parts = next_parts
        cleaned_parts = [p.strip() for p in parts if p.strip()]
        if len(cleaned_parts) < 2:
            return None
        substantive = [p for p in cleaned_parts if len(p) >= 4]
        if not substantive:
            return None
        matched_by_part: dict[str, Span] = {}
        for seg in cleaned_parts:
            seg_span = _match_in_units(seg)
            if seg_span is None:
                return None
            matched_by_part[seg] = seg_span
        best_seg = max(substantive, key=len)
        return matched_by_part[best_seg]
    return None


def _block_row_text(doc: Document, block_index: int, row_index: int | None = None) -> str:
    if isinstance(block_index, bool) or not isinstance(block_index, int) or not (0 <= block_index < len(doc.blocks)):
        return ""
    blk = doc.blocks[block_index]
    if not isinstance(blk, dict):
        return ""
    if blk.get("kind") != "table":
        return str(blk.get("text") or "") if row_index is None else ""
    rows = blk.get("rows")
    if not isinstance(rows, list):
        return ""
    target_rows = (
        [(row_index, rows[row_index])]
        if row_index is not None and not isinstance(row_index, bool) and isinstance(row_index, int) and 0 <= row_index < len(rows)
        else list(enumerate(rows))
    )
    parts: list[str] = []
    seen_origins: set[tuple[int, int]] = set()
    for r_i, row in target_rows:
        if not isinstance(row, list):
            continue
        for c_i, cell in enumerate(row):
            if not isinstance(cell, dict):
                continue
            cov = cell.get("covered_by")
            orig_r, orig_c = (
                (cov["row"], cov["col"])
                if isinstance(cov, dict) and isinstance(cov.get("row"), int) and isinstance(cov.get("col"), int)
                else (r_i, c_i)
            )
            if (orig_r, orig_c) in seen_origins:
                continue
            seen_origins.add((orig_r, orig_c))
            if 0 <= orig_r < len(rows) and isinstance(rows[orig_r], list) and 0 <= orig_c < len(rows[orig_r]):
                orig_cell = rows[orig_r][orig_c]
                if isinstance(orig_cell, dict) and not orig_cell.get("covered_by"):
                    ctext = str(orig_cell.get("text") or "").strip()
                    if ctext:
                        parts.append(ctext)
    return " ".join(parts)


def _resolve_title_locator(
    doc: Document,
    anchor_title_locator: dict | None,
    anchor_title_text: str | None = None,
    *,
    fact: dict | None = None,
    base_fact: dict | None = None,
    evidence: dict[str, dict] | None = None,
    base_evidence: dict[str, dict] | None = None,
) -> dict | None:
    if isinstance(anchor_title_locator, dict) and isinstance(anchor_title_locator.get("block"), int) and not isinstance(anchor_title_locator.get("block"), bool):
        return anchor_title_locator
    title_obj = (fact or {}).get("title") or (base_fact or {}).get("title")
    if isinstance(title_obj, dict):
        title_ref = (title_obj.get("prov") or {}).get("evidence_ref") if isinstance(title_obj.get("prov"), dict) else None
        if isinstance(title_ref, str):
            tev = (evidence or {}).get(title_ref) or (base_evidence or {}).get(title_ref)
            if isinstance(tev, dict) and isinstance(tev.get("locator"), dict):
                return tev["locator"]
    title_txt = anchor_title_text or (title_obj.get("value") if isinstance(title_obj, dict) else None)
    if isinstance(title_txt, str) and title_txt.strip():
        sp = verify_quote_span(doc, title_txt.strip())
        if sp is not None:
            return sp.locator()
    if doc.blocks and isinstance(doc.blocks[0], dict) and doc.blocks[0].get("kind") == "heading":
        return {"block": 0}
    return None


def _doc_has_substantive_body(doc: Document, anchor_title_locator: dict | None) -> bool:
    title_block = anchor_title_locator.get("block") if isinstance(anchor_title_locator, dict) else None
    if not isinstance(title_block, int) or isinstance(title_block, bool):
        return False
    return any(u.block != title_block and bool(u.text and u.text.strip()) for u in doc.units())


def _locator_is_title_only(loc: dict | None, anchor_title_locator: dict | None) -> bool:
    if not isinstance(loc, dict) or not isinstance(anchor_title_locator, dict):
        return False
    lb = loc.get("block")
    tb = anchor_title_locator.get("block")
    if not isinstance(lb, int) or not isinstance(tb, int) or lb != tb:
        return False
    return loc.get("row") is None and loc.get("col") is None


def _is_winning_consortium_roster(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    return any(c in value for c in _ELIG_ORG_ROSTER_CUES) and not any(c in value for c in _ELIG_CONSORTIUM_RULE_CUES)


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
        for sf, is_m in (("model", True), ("model_required", True), ("spec", False)):
            s_obj = item_copy.get(sf)
            s_val = s_obj.get("value") if isinstance(s_obj, dict) else (s_obj if isinstance(s_obj, str) else "")
            if s_obj is not None and not is_valid_model_or_spec(s_val, is_model=is_m):
                item_copy.pop(sf, None)
        out.append(item_copy)
    return out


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
    if _is_agency_fee_context(combined) and not _is_award_money_context(combined):
        return True
    if block_idx > 0 and not _is_award_money_context(combined):
        prev_block = doc.blocks[block_idx - 1]
        if isinstance(prev_block, dict) and prev_block.get("kind") != "table":
            prev_text = str(prev_block.get("text") or "")
            if _is_agency_fee_context(prev_text) and not _is_award_money_context(prev_text):
                return True
    return False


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
    from miaoqia.sdk.canon.amount_policy import (
        is_implausible_service_budget,
        is_inflated_macro_budget_vs_max_price,
    )

    return is_inflated_macro_budget_vs_max_price(budget, max_price, title_val) or is_implausible_service_budget(
        budget, title_val, max_price
    )


def _collect_text_and_fact_amounts(texts: list[str], facts: list[dict | None]) -> list[Decimal]:
    amounts: list[Decimal] = []

    def _add_cny(m: object) -> None:
        if isinstance(m, dict) and m.get("currency") == "CNY" and isinstance(m.get("value"), str):
            try:
                amounts.append(Decimal(m["value"]))
            except InvalidOperation:
                pass

    def _add_item_prices(items: object) -> None:
        for it in items or ():
            if isinstance(it, dict):
                _add_cny(it.get("unit_price"))
                _add_cny(it.get("total_price"))

    for fact in facts:
        if not isinstance(fact, dict):
            continue
        for k in ("budget", "max_price", "award_amount"):
            _add_cny(fact.get(k))
        contract = fact.get("contract")
        if isinstance(contract, dict):
            _add_cny(contract.get("amount"))
            _add_item_prices(contract.get("items"))
        for lot in fact.get("lots") or []:
            if isinstance(lot, dict):
                for k in ("budget", "max_price", "bid_bond", "document_fee", "estimated_contract_amount"):
                    _add_cny(lot.get(k))
                _add_item_prices(lot.get("items"))
                for br in lot.get("bid_results") or []:
                    if isinstance(br, dict):
                        _add_cny(br.get("price"))
                        _add_item_prices(br.get("awarded_items"))
    for txt in texts:
        for m in _MONEY_MENTION_RE.finditer(txt):
            try:
                amounts.append(Decimal(re.sub(r"[,\s]+", "", m.group(1))) * _BRIEF_MONEY_UNITS[m.group(2)])
            except (InvalidOperation, KeyError):
                pass
        for line in txt.splitlines():
            for sep_idx, ch in enumerate(line):
                if ch not in (":", "："):
                    continue
                prefix = line[max(0, sep_idx - 36) : sep_idx]
                mult: Decimal | None = None
                for tok, unit_mult in (
                    ("（亿元）", Decimal("100000000")),
                    ("(亿元)", Decimal("100000000")),
                    ("(亿元）", Decimal("100000000")),
                    ("（亿元)", Decimal("100000000")),
                    ("（万元）", Decimal("10000")),
                    ("(万元)", Decimal("10000")),
                    ("(万元）", Decimal("10000")),
                    ("（万元)", Decimal("10000")),
                    ("（元）", Decimal("1")),
                    ("(元)", Decimal("1")),
                    ("(元）", Decimal("1")),
                    ("（元)", Decimal("1")),
                ):
                    if tok in prefix:
                        mult = unit_mult
                        break
                if mult is None:
                    continue
                tail = line[sep_idx + 1 :].strip().lstrip("￥¥【[ ")
                num_chars: list[str] = []
                seen_dot = False
                for dch in tail:
                    if dch.isdigit() or dch == ",":
                        num_chars.append(dch)
                    elif dch == "." and not seen_dot and num_chars:
                        seen_dot = True
                        num_chars.append(dch)
                    else:
                        break
                if num_chars:
                    num_str = "".join(num_chars).replace(",", "")
                    try:
                        amounts.append(Decimal(num_str) * mult)
                    except InvalidOperation:
                        pass
    return amounts


_BRIEF_FOREIGN_CURRENCY_TOKENS = ("美元", "USD", "EUR", "欧元", "港元", "港币", "日元", "JPY", "英镑", "GBP")
_BRIEF_TBL_UNIT_TOKENS: tuple[tuple[str, Decimal], ...] = (
    ("（亿元）", Decimal("100000000")),
    ("(亿元)", Decimal("100000000")),
    ("(亿元）", Decimal("100000000")),
    ("（亿元)", Decimal("100000000")),
    ("单位：亿元", Decimal("100000000")),
    ("单位:亿元", Decimal("100000000")),
    ("（万元）", Decimal("10000")),
    ("(万元)", Decimal("10000")),
    ("(万元）", Decimal("10000")),
    ("（万元)", Decimal("10000")),
    ("单位：万元", Decimal("10000")),
    ("单位:万元", Decimal("10000")),
    ("（元）", Decimal("1")),
    ("(元)", Decimal("1")),
    ("(元）", Decimal("1")),
    ("（元)", Decimal("1")),
    ("单位：元", Decimal("1")),
    ("单位:元", Decimal("1")),
)
_BRIEF_NEGATION_CUES = (
    "未列明", "未说明", "未提及", "未明确", "未要求", "未规定",
    "无", "不要求", "无需", "非专门", "不涉及", "未涉及",
)


def _table_label_money_mult(label: str) -> Decimal | None:
    if not label or len(label) > 64:
        return None
    upper = label.upper()
    if any(tok in label or tok in upper for tok in _BRIEF_FOREIGN_CURRENCY_TOKENS):
        return None
    for tok, mult in _BRIEF_TBL_UNIT_TOKENS:
        if tok in label:
            return mult
    return None


def _parse_bare_decimal_str(s: str) -> Decimal | None:
    clean = s.replace(",", "").strip()
    if not clean:
        return None
    seen_dot = False
    for i, ch in enumerate(clean):
        if ch.isdigit():
            continue
        if ch == "." and not seen_dot and i > 0 and i + 1 < len(clean):
            seen_dot = True
            continue
        return None
    try:
        return Decimal(clean)
    except InvalidOperation:
        return None


def _collect_doc_and_fact_amounts(doc: Document, facts: list[dict | None]) -> list[Decimal]:
    amounts = _collect_text_and_fact_amounts([u.text for u in doc.units()], facts)
    for blk in doc.blocks:
        if not isinstance(blk, dict) or blk.get("kind") != "table":
            continue
        rows = blk.get("rows") or []
        if not rows:
            continue
        row0 = rows[0] if isinstance(rows[0], list) else []
        row1 = rows[1] if len(rows) > 1 and isinstance(rows[1], list) else []
        hdr_mult_0 = [
            _table_label_money_mult((c.get("text") or "").strip()) if isinstance(c, dict) else None
            for c in row0
        ]
        hdr_mult_1 = [
            _table_label_money_mult((c.get("text") or "").strip()) if isinstance(c, dict) else None
            for c in row1
        ]
        for r_i, row in enumerate(rows):
            if not isinstance(row, list):
                continue
            for c_i, cell in enumerate(row):
                if not isinstance(cell, dict):
                    continue
                dec = _parse_bare_decimal_str((cell.get("text") or "").strip())
                if dec is None:
                    continue
                mult: Decimal | None = None
                if c_i > 0 and isinstance(row[c_i - 1], dict):
                    mult = _table_label_money_mult((row[c_i - 1].get("text") or "").strip())
                if mult is None and r_i > 0 and c_i < len(hdr_mult_0):
                    mult = hdr_mult_0[c_i]
                if mult is None and r_i > 1 and c_i < len(hdr_mult_1):
                    mult = hdr_mult_1[c_i]
                if mult is not None:
                    amounts.append(dec * mult)
    return amounts


def _fact_requirement_texts(facts: list[dict | None]) -> str:
    parts: list[str] = []

    def _add_val(obj: object) -> None:
        if isinstance(obj, str) and obj.strip():
            parts.append(obj)
        elif isinstance(obj, dict) and isinstance(obj.get("value"), str) and obj["value"].strip():
            parts.append(obj["value"])

    for fobj in facts:
        if not isinstance(fobj, dict):
            continue
        _add_val(fobj.get("title"))
        for attr in fobj.get("flexible_attributes") or ():
            if isinstance(attr, dict):
                _add_val(attr.get("value"))
        for lot in fobj.get("lots") or ():
            if not isinstance(lot, dict):
                continue
            for req in lot.get("requirements") or ():
                if isinstance(req, dict):
                    _add_val(req.get("text"))
                    _add_val(req.get("description"))
                    _add_val(req.get("grade_required"))
            cond = lot.get("conditions")
            if isinstance(cond, dict):
                for cv in cond.values():
                    if isinstance(cv, dict) and isinstance(cv.get("value"), str):
                        parts.append(cv["value"])
    return " ".join(parts)


def _brief_claims_grounded(
    summary: str,
    doc: Document,
    verified_fact: dict,
    base_fact: dict | None,
    *,
    cited_text: str | None = None,
) -> str | None:
    """Reject summary containing fabricated qualification, SME, or OEM-authorization claims."""
    source_scope = (
        f"{cited_text} {_fact_requirement_texts([verified_fact, base_fact])}"
        if cited_text is not None
        else _doc_full_text(doc)
    )
    compact_scope = re.sub(r"\s+", "", source_scope).upper()
    def _has_unnegated_phrase(text: str, phrase: str) -> bool:
        start = 0
        while True:
            idx = text.find(phrase, start)
            if idx < 0:
                return False
            pre_raw = text[max(0, idx - 18) : idx]
            cut = max(pre_raw.rfind("。"), pre_raw.rfind("；"), pre_raw.rfind(";"), pre_raw.rfind("，"), pre_raw.rfind(","))
            pre = pre_raw[cut + 1 :] if cut >= 0 else pre_raw
            if not any(neg in pre for neg in _BRIEF_NEGATION_CUES):
                return True
            start = idx + len(phrase)

    for m in _QUAL_CLAIM_RE.finditer(summary):
        tok = re.sub(r"\s+", "", m.group(0)).upper()
        if tok not in compact_scope:
            if tok.endswith("资质") and len(tok) >= 4:
                stem = tok[:-2]
                if stem.endswith("及以上") and len(stem) > 3:
                    level = stem[:-3]
                    if f"{level}资质及以上" in compact_scope or f"{level}级资质及以上" in compact_scope:
                        continue
            return f"决策摘要包含未在引用来源核验的资质/认证声明：{m.group(0)!r}"

    def _has_flag(key: str) -> bool:
        for fobj in (verified_fact, base_fact):
            if not isinstance(fobj, dict):
                continue
            for lot in fobj.get("lots") or ():
                if not isinstance(lot, dict):
                    continue
                if lot.get(key) is True:
                    return True
                if key == "sme_reserved":
                    cond = lot.get("conditions")
                    if isinstance(cond, dict) and isinstance(cond.get("sme_policy"), dict):
                        if _canon.classify_sme_reserved(cond["sme_policy"].get("value")) is True:
                            return True
        return False

    if (
        _has_unnegated_phrase(summary, _BRIEF_SME_CLAIM_PHRASE)
        and _BRIEF_SME_CLAIM_PHRASE not in compact_scope
        and not _has_flag("sme_reserved")
    ):
        return f"决策摘要包含未在引用来源核验的政策声明：{_BRIEF_SME_CLAIM_PHRASE!r}"
    for phrase in _BRIEF_AUTH_CLAIM_PHRASES:
        if (
            _has_unnegated_phrase(summary, phrase)
            and phrase not in compact_scope
            and not _has_flag("authorization_required")
        ):
            return f"决策摘要包含未在引用来源核验的授权声明：{phrase!r}"
    return None


def _verify_decision_brief(
    doc: Document,
    ctx: ExtractionContext,
    raw_brief: object,
    verified_fact: dict,
    base_fact: dict | None,
    _anchor_title_text: str | None,
    _anchor_title_locator: dict | None,
    confidence: float,
    warnings: list[dict],
) -> dict | None:
    """Level 3 招采决策摘要：必须带原文逐字证据（正文结构化引用 + 废除标题假锚定）+ 金额/资质防幻觉护栏。"""
    if raw_brief is None:
        return None
    if not isinstance(raw_brief, dict):
        _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "决策摘要必须为对象")
        return None
    summary = _clean_single_line(raw_brief.get("summary"), min_len=10, max_len=480)
    if summary is None or len(summary.encode("utf-8")) > _MAX_DECISION_BRIEF_BYTES:
        _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "决策摘要长度须在 10 到 1536 字节之间")
        return None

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

    resolved_title_loc = _resolve_title_locator(
        doc,
        _anchor_title_locator,
        _anchor_title_text,
        fact=verified_fact,
        base_fact=base_fact,
        evidence=ctx.evidence,
    )
    has_body = _doc_has_substantive_body(doc, resolved_title_loc)
    primary_span: Span | None = None
    if "citations" in raw_brief and raw_brief.get("citations") is not None:
        raw_cits = raw_brief.get("citations")
        if not isinstance(raw_cits, list) or not (1 <= len(raw_cits) <= _MAX_DECISION_BRIEF_CITATIONS):
            _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "决策摘要必须提供 1 到 6 条结构化正文引用")
            return None
        verified_spans: list[Span] = []
        cited_texts: list[str] = []
        allow_salvage = len(raw_cits) >= 2
        for idx, cit in enumerate(raw_cits):
            if not isinstance(cit, dict):
                _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", f"决策摘要第 {idx + 1} 条引用格式非法")
                if allow_salvage:
                    continue
                return None
            claim_txt = _clean_single_line(cit.get("claim"), min_len=1, max_len=200)
            b_idx = cit.get("block_index")
            r_idx = cit.get("row_index")
            ev_q = cit.get("evidence_quote")
            if claim_txt is None or (r_idx is not None and (isinstance(r_idx, bool) or not isinstance(r_idx, int))):
                _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", f"决策摘要第 {idx + 1} 条引用字段缺失或行号非法")
                if allow_salvage:
                    continue
                return None
            sp = _verify_quote_in_block_row(doc, ev_q, block_index=b_idx, row_index=r_idx)
            if sp is None:
                _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", f"决策摘要第 {idx + 1} 条引用未在对应正文块/行逐字命中：{ev_q!r}")
                if allow_salvage:
                    continue
                return None
            unit_txt = _block_row_text(doc, b_idx, r_idx)
            if (cit_claim_err := _brief_claims_grounded(
                claim_txt, doc, verified_fact, base_fact, cited_text=unit_txt,
            )) is not None:
                _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", f"决策摘要第 {idx + 1} 条引用论断与该块原文不符：{cit_claim_err}")
                if allow_salvage:
                    continue
                return None
            claim_money = list(_MONEY_MENTION_RE.finditer(claim_txt))
            if claim_money:
                cit_amounts = _collect_text_and_fact_amounts([unit_txt], [verified_fact, base_fact])
                money_failed = False
                for cm in claim_money:
                    try:
                        cval = Decimal(re.sub(r"[,\s]+", "", cm.group(1))) * _BRIEF_MONEY_UNITS[cm.group(2)]
                    except (InvalidOperation, KeyError):
                        _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", f"决策摘要第 {idx + 1} 条引用包含不可解析金额：{cm.group(0)!r}")
                        money_failed = True
                        break
                    if not any(abs(cval - k) <= _BRIEF_NUMERIC_TOLERANCE for k in cit_amounts):
                        _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", f"决策摘要第 {idx + 1} 条引用金额未在该引用块核验：{cm.group(0)!r}")
                        money_failed = True
                        break
                if money_failed:
                    if allow_salvage:
                        continue
                    return None
            verified_spans.append(sp)
            cited_texts.append(unit_txt)
        if not verified_spans:
            return None
        non_title_spans = [
            sp for sp in verified_spans
            if not _locator_is_title_only(sp.locator(), resolved_title_loc)
        ]
        if has_body and not non_title_spans:
            _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "存在正文块时禁止决策摘要仅锚定标题")
            return None
        if (claim_err := _brief_claims_grounded(
            summary, doc, verified_fact, base_fact, cited_text=" ".join(cited_texts),
        )) is not None:
            _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", claim_err)
            return None
        primary_span = non_title_spans[0] if non_title_spans else verified_spans[0]
    else:
        if (claim_err := _brief_claims_grounded(summary, doc, verified_fact, base_fact)) is not None:
            _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", claim_err)
            return None
        ev_quote, hint_block = _unwrap_quote(raw_brief.get("evidence_quote"), _hint_block(raw_brief, "evidence"))
        span = verify_quote_span_lenient(doc, ev_quote, hint_block=hint_block) if ev_quote else None
        if span is None:
            _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "决策摘要缺少原文逐字锚定证据（已禁止回退标题锚定）")
            return None
        if has_body and _locator_is_title_only(span.locator(), resolved_title_loc):
            _warn(warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "存在正文块时禁止决策摘要仅锚定标题")
            return None
        primary_span = span
    return {"summary": summary, "prov": ctx.prov(primary_span, confidence, method="model")}


def _fmt_cny_summary(money_obj: object) -> str | None:
    if not isinstance(money_obj, dict) or money_obj.get("currency") != "CNY":
        return None
    try:
        dec = Decimal(str(money_obj.get("value") or ""))
    except (InvalidOperation, TypeError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    if dec >= Decimal("100000000"):
        s = format((dec / Decimal("100000000")).quantize(Decimal("0.01")).normalize(), "f")
        s = s.rstrip("0").rstrip(".") if "." in s else s
        return f"{s}亿元"
    if dec >= Decimal("10000"):
        s = format((dec / Decimal("10000")).quantize(Decimal("0.01")).normalize(), "f")
        s = s.rstrip("0").rstrip(".") if "." in s else s
        return f"{s}万元"
    s = format(dec.quantize(Decimal("0.01")).normalize(), "f")
    s = s.rstrip("0").rstrip(".") if "." in s else s
    return f"{s}元"


def synthesize_verified_decision_brief(fact: dict) -> dict | None:
    """Deterministically compose a grounded decision_brief from already-verified structured fields."""
    if not isinstance(fact, dict):
        return None
    title_obj = fact.get("title")
    title_val = str(title_obj.get("value") or "").strip() if isinstance(title_obj, dict) else ""
    buyer_val = str((fact.get("buyer") or {}).get("name_raw") or "").strip() if isinstance(fact.get("buyer"), dict) else ""
    loc_val = str((fact.get("location") or {}).get("name_raw") or "").strip() if isinstance(fact.get("location"), dict) else ""
    lots = [l for l in (fact.get("lots") or ()) if isinstance(l, dict)]

    parts: list[str] = []
    if buyer_val:
        parts.append(f"采购人：{buyer_val}")
    if loc_val:
        parts.append(f"地区：{loc_val}")
    if len(lots) > 1:
        parts.append(f"共{len(lots)}个标包")

    budget_str = _fmt_cny_summary(fact.get("budget")) or (
        _fmt_cny_summary(lots[0].get("budget")) if lots else None
    )
    max_str = _fmt_cny_summary(fact.get("max_price")) or (
        _fmt_cny_summary(lots[0].get("max_price")) if lots else None
    )
    if budget_str:
        parts.append(f"预算{budget_str}")
    elif max_str:
        parts.append(f"最高限价{max_str}")

    award_str = _fmt_cny_summary(fact.get("award_amount")) or _fmt_cny_summary((fact.get("contract") or {}).get("amount"))
    win_names: list[str] = []
    for lot in lots:
        for br in lot.get("bid_results") or ():
            if isinstance(br, dict) and br.get("stage") == "award" and br.get("is_winner") is not False:
                bname = str(((br.get("bidder") or {}).get("name_raw")) or "").strip()
                if bname:
                    cms = br.get("consortium_members") or ()
                    win_names.append(f"{bname}等{len(cms) + 1}家联合体" if cms else bname)
                    if not award_str:
                        award_str = _fmt_cny_summary(br.get("price"))
                if len(win_names) >= 2:
                    break
        if len(win_names) >= 2:
            break
    if win_names:
        parts.append(f"中标人：{'、'.join(win_names)}")
    if award_str:
        parts.append(f"成交金额{award_str}")

    if any(
        lot.get("sme_reserved") is True
        or (
            isinstance(lot.get("conditions"), dict)
            and isinstance(lot["conditions"].get("sme_policy"), dict)
            and _canon.classify_sme_reserved(lot["conditions"]["sme_policy"].get("value")) is True
        )
        for lot in lots
    ):
        parts.append("专门面向中小企业")
    if any(lot.get("authorization_required") is True for lot in lots):
        parts.append("需原厂授权")

    if not parts:
        return None
    prefix = f"{title_val}：" if title_val else ""
    summary = f"{prefix}{'；'.join(parts)}。"
    if len(summary) > 480:
        summary = summary[:477].rstrip("；， ") + "。"
    prov_src = (
        (fact.get("buyer") or {}).get("prov")
        or (fact.get("budget") or {}).get("prov")
        or (fact.get("award_amount") or {}).get("prov")
        or (title_obj.get("prov") if isinstance(title_obj, dict) else None)
    )
    if not isinstance(prov_src, dict):
        return None
    prov = {**prov_src, "method": "rule"}
    return {"summary": summary, "prov": prov}


@dataclass
class VerificationState:
    doc: Document
    ctx: ExtractionContext
    fact: dict
    warnings: list[dict]
    base_fact: dict | None = None
    base_evidence: dict[str, dict] | None = None


class VerificationRule(ABC):
    """Abstract verification invariant applied to an extracted procurement candidate fact."""

    name: str = "rule"

    @abstractmethod
    def apply(self, state: VerificationState) -> None:
        raise NotImplementedError


class VerbatimSpanRule(VerificationRule):
    """Ensure every referenced evidence_ref resolves to a valid non-empty document quote."""

    name = "verbatim_span"

    def apply(self, state: VerificationState) -> None:
        base_ev = state.base_evidence or {}
        for _, ref in evidence_links([state.fact]):
            ev = state.ctx.evidence.get(ref) or base_ev.get(ref)
            if not isinstance(ev, dict) or not isinstance(ev.get("locator"), dict):
                _warn(state.warnings, "UNVERIFIED_MODEL_QUOTE", "", f"缺失有效证据定位：{ref}")


_KV_TABLE_LOT_LABELS = frozenset(
    f"{p}{s}"
    for p in ("标段", "标包", "分包", "包件", "标项", "采购包", "包", "标段（包）", "标段(包)")
    for s in ("", "号", "名称", "编号")
)


def _is_kv_table_lot_label(lbl: str) -> bool:
    return lbl in _KV_TABLE_LOT_LABELS
_KV_CARD_ENTITY_LABELS = frozenset({
    "供应商名称",
    "投标人名称",
    "单位名称",
    "企业名称",
    "中标人名称",
    "中标单位名称",
    "中标供应商名称",
    "成交供应商名称",
    "成交人名称",
    "候选人名称",
    "中标候选人名称",
    "成交候选人名称",
    "名称",
})


_HORIZONTAL_LOT_TABLE_VALUE_HEADERS = (
    "预算", "最高限价", "限价", "控制价", "保证金", "文件费", "标书费", "采购内容",
    "设备名称", "货物名称", "产品名称", "服务名称", "标的", "数量", "单价", "品牌",
    "规格", "型号", "金额", "价格",
)


def _is_horizontal_lot_value_header(text: str) -> bool:
    compact = "".join(ch for ch in text if not ch.isspace())
    return any(tok in compact for tok in _HORIZONTAL_LOT_TABLE_VALUE_HEADERS)
_EXPLICIT_LOT_CELL_RE = re.compile(
    r"^(?:第\s*)?(?:采购包|标段|标包|分包|包件|标项|包)?\s*(?:[0-9]{1,3}|[一二三四五六七八九十]{1,3}|[A-Za-z]|[A-Za-z]{1,6}[-_]?\d{1,3}[A-Za-z]?)\s*(?:采购包|标段|标包|分包|包件|标项|包|标)?$"
)
_INLINE_PARA_LOT_RE = re.compile(
    r"^(?:第\s*([一二三四五六七八九十\d]+|[A-Za-z]{1,6}[-_]?\d{1,3}[A-Za-z]?)\s*(?:采购包|包件|标段|标包|分包|包|标)"
    r"|(?:采购包|包件|标段|标包|分包|包)\s*([一二三四五六七八九十\dA-Za-z]+))"
)


@dataclass(frozen=True)
class _HorizontalLotTableBinding:
    header_rows: tuple[int, ...]
    lot_col: int
    lot_name_col: int | None
    price_col: int | None
    is_descriptive_lot_col: bool

    @property
    def data_start_row(self) -> int:
        return self.header_rows[-1] + 1


class TableRowLocalityRule(VerificationRule):
    """Enforce 2D table-row / rowspan-group / vertical-KV-card & cross-lot locality across BidResult, lot fields, and items."""

    name = "table_row_locality"

    @staticmethod
    def _resolve_locator(state: VerificationState, prov_obj: object) -> dict | None:
        if not isinstance(prov_obj, dict):
            return None
        ref = prov_obj.get("evidence_ref")
        if not isinstance(ref, str):
            return None
        ev = state.ctx.evidence.get(ref) or (state.base_evidence or {}).get(ref)
        if not isinstance(ev, dict):
            return None
        loc = ev.get("locator")
        return loc if isinstance(loc, dict) else None

    @staticmethod
    def _cell_row_group(pgrid: ParsedTableGrid, row_idx: int, col_idx: int) -> tuple[int, int]:
        if not (0 <= row_idx < len(pgrid.rows)) or not (0 <= col_idx < len(pgrid.rows[row_idx])):
            return row_idx, row_idx + 1
        gc = pgrid.rows[row_idx][col_idx]
        r_start = gc.origin_row if gc else row_idx
        r_end = r_start + (gc.row_span if gc else 1)
        for lc in range(min(col_idx, len(pgrid.rows[row_idx]))):
            lcell = pgrid.rows[row_idx][lc]
            if lcell is not None and lcell.row_span >= 2:
                r_start = min(r_start, lcell.origin_row)
                r_end = max(r_end, lcell.origin_row + lcell.row_span)
        return r_start, r_end

    @classmethod
    def _same_table_logical_row(cls, pgrid: ParsedTableGrid, loc_a: dict, loc_b: dict) -> bool:
        ra, ca = loc_a.get("row"), loc_a.get("col")
        rb, cb = loc_b.get("row"), loc_b.get("col")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (ra, ca, rb, cb)):
            return True
        a_start, a_end = cls._cell_row_group(pgrid, ra, ca)
        b_start, b_end = cls._cell_row_group(pgrid, rb, cb)
        return max(a_start, b_start) < min(a_end, b_end)

    @staticmethod
    def _cell_col_group(pgrid: ParsedTableGrid, row_idx: int, col_idx: int) -> tuple[int, int]:
        if not (0 <= row_idx < len(pgrid.rows)) or not (0 <= col_idx < len(pgrid.rows[row_idx])):
            return col_idx, col_idx + 1
        gc = pgrid.rows[row_idx][col_idx]
        if gc is None:
            return col_idx, col_idx + 1
        return gc.origin_col, gc.origin_col + max(1, gc.col_span)

    @classmethod
    def _same_table_logical_col(cls, pgrid: ParsedTableGrid, loc_a: dict, loc_b: dict) -> bool:
        ra, ca = loc_a.get("row"), loc_a.get("col")
        rb, cb = loc_b.get("row"), loc_b.get("col")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (ra, ca, rb, cb)):
            return True
        a_start, a_end = cls._cell_col_group(pgrid, ra, ca)
        b_start, b_end = cls._cell_col_group(pgrid, rb, cb)
        return max(a_start, b_start) < min(a_end, b_end)

    @staticmethod
    def _horizontal_binding(pgrid: ParsedTableGrid):
        aw = AwardTableColumnStrategy.bind(pgrid)
        if aw is not None and not aw.is_kv:
            return aw
        cand = CandidateTableColumnStrategy.bind(pgrid)
        if cand is not None:
            h0 = cand.header_rows[0]
            row0 = pgrid.rows[h0] if 0 <= h0 < len(pgrid.rows) else ()
            all_th = bool(row0) and all(c.is_header for c in row0 if c is not None and c.text.strip())
            if not all_th:
                if (
                    cand.rank_col is None
                    and cand.price_col is None
                    and cand.uscc_col is None
                    and cand.lot_col is None
                ):
                    cand = None
                elif cand.name_col + 1 < len(row0) and row0[cand.name_col + 1] is not None:
                    adj = row0[cand.name_col + 1].text.strip()
                    if has_real_org_suffix(adj) or USCC_EXACT.fullmatch(adj):
                        cand = None
            if cand is not None:
                return cand
        # Fallback for horizontal tender/budget/item tables (no bidder/winner columns).
        for r in range(min(3, max(0, len(pgrid.rows) - 1))):
            row = pgrid.rows[r]
            texts = [c.text.strip() if c is not None else "" for c in row]
            non_empty = [t for t in texts if t]
            if len(non_empty) < 2:
                continue
            if any(len(t) > 28 or ":" in t or "：" in t for t in non_empty):
                continue
            lot_col, lot_name_col = _detect_lot_cols(texts)
            if lot_col is None:
                continue
            has_val_col = any(
                c_idx != lot_col and _is_horizontal_lot_value_header(t)
                for c_idx, t in enumerate(texts)
                if t
            )
            if has_val_col:
                return _HorizontalLotTableBinding(
                    header_rows=(r,),
                    lot_col=lot_col,
                    lot_name_col=lot_name_col,
                    price_col=None,
                    is_descriptive_lot_col=(lot_col == lot_name_col),
                )
        return None

    @staticmethod
    def _transposed_data_start(pgrid: ParsedTableGrid) -> int | None:
        for r in range(min(3, len(pgrid.rows))):
            row = pgrid.rows[r]
            record_cols = 0
            for c, cell in enumerate(row):
                if c < 1 or cell is None or cell.origin_row != r or cell.origin_col != c:
                    continue
                txt = cell.text.strip()
                if not txt:
                    continue
                if KV_CANDIDATE_LABEL.fullmatch(_clean_kv_label(txt)) or _PARA_LOT_HEAD_RE.match(txt):
                    record_cols += 1
            if record_cols >= 2:
                return r + 1
        return None

    @staticmethod
    def _extract_lot_keys_from_text(text: str, *, is_descriptive_col: bool = False) -> list[str]:
        raw = re.sub(r"\s+", "", text or "").rstrip("：:")
        if not raw or is_footnote_or_junk_lot_key(raw):
            return []
        if is_descriptive_col:
            if (m := _PARA_LOT_HEAD_RE.match(text.strip())) or (m := _INLINE_PARA_LOT_RE.match(text.strip())):
                tok = next((g for g in m.groups() if g), "")
                nk = normalize_lot_key(tok) if tok else ""
                return [nk] if nk and not is_footnote_or_junk_lot_key(nk) else []
            if _EXPLICIT_LOT_CELL_RE.fullmatch(raw):
                nk = normalize_lot_key(raw)
                return [nk] if nk and not is_footnote_or_junk_lot_key(nk) else []
            return []
        if (m := _PARA_LOT_HEAD_RE.match(text.strip())) or (m := _INLINE_PARA_LOT_RE.match(text.strip())):
            tok = next((g for g in m.groups() if g), "")
            if tok:
                nk = normalize_lot_key(tok)
                if nk and not is_footnote_or_junk_lot_key(nk):
                    return [nk]
        sp = Span(text=raw, block=0, char_start=0, char_end=len(raw))
        keys = [k for k in LotKeyCellSpec.extract_lot_keys(sp, fallback="") if k]
        return [k for k in keys if _EXPLICIT_LOT_CELL_RE.fullmatch(k) or ALPHANUM_LOT_CODE_RE.fullmatch(k.upper()) or k.isdigit()]

    @classmethod
    def _kv_card_info(
        cls, pgrid: ParsedTableGrid, *, stop_row: int | None = None
    ) -> tuple[list[int], list[list[str]]]:
        limit = len(pgrid.rows) if stop_row is None else min(max(stop_row, 0), len(pgrid.rows))
        card_ids: list[int] = []
        card_lots: list[list[str]] = []
        card_id = 0
        has_entity = False
        card_has_content = False
        current_lots: list[str] = []

        def _bump() -> None:
            nonlocal card_id, has_entity, card_has_content, current_lots
            card_id += 1
            has_entity = False
            card_has_content = False
            current_lots = []

        for r in range(limit):
            row = pgrid.rows[r]
            bumped_row = False
            unique_cells = [
                (c, cell)
                for c, cell in enumerate(row)
                if cell is not None and cell.origin_row == r and cell.col == cell.origin_col and cell.text.strip()
            ]
            if len(unique_cells) == 1:
                txt = unique_cells[0][1].text.strip()
                if _PARA_LOT_HEAD_RE.match(txt) or KV_CANDIDATE_LABEL.fullmatch(_clean_kv_label(txt)):
                    if card_has_content:
                        _bump()
                        bumped_row = True
                    if KV_CANDIDATE_LABEL.fullmatch(_clean_kv_label(txt)):
                        has_entity = True
                    if _PARA_LOT_HEAD_RE.match(txt):
                        banner_lots = cls._extract_lot_keys_from_text(txt, is_descriptive_col=True)
                        if banner_lots:
                            current_lots = banner_lots

            for c, cell in enumerate(row):
                if cell is None or cell.origin_row != r or cell.col != cell.origin_col:
                    continue
                c2 = c + 1
                while c2 < len(row) and row[c2] is not None and (row[c2].origin_row, row[c2].origin_col) == (cell.origin_row, cell.origin_col):
                    c2 += 1
                if c2 >= len(row) or row[c2] is None:
                    continue
                v_cell = row[c2]
                lbl = _clean_kv_label(cell.text)
                if not lbl:
                    continue
                if _KV_CONSORTIUM_MEMBER_RE.fullmatch(lbl) or "采购人" in lbl or "招标人" in lbl or "代理" in lbl:
                    continue
                if _is_kv_table_lot_label(lbl):
                    raw_lot = v_cell.text.strip()
                    lot_keys = cls._extract_lot_keys_from_text(
                        raw_lot, is_descriptive_col=lbl.endswith("名称"),
                    )
                    if not bumped_row and (
                        has_entity or (current_lots and lot_keys and lot_keys != current_lots)
                    ):
                        _bump()
                        bumped_row = True
                    if lot_keys:
                        current_lots = lot_keys
                elif KV_CANDIDATE_LABEL.fullmatch(lbl):
                    if card_has_content and not bumped_row:
                        _bump()
                        bumped_row = True
                    has_entity = True
                elif KV_AWARD_WINNER.fullmatch(lbl) or lbl in _KV_CARD_ENTITY_LABELS:
                    if has_entity and not bumped_row:
                        _bump()
                        bumped_row = True
                    has_entity = True

            card_ids.append(card_id)
            card_lots.append(list(current_lots))
            if unique_cells:
                card_has_content = True
        return card_ids, card_lots

    @classmethod
    def _kv_card_ids(cls, pgrid: ParsedTableGrid, *, stop_row: int | None = None) -> list[int]:
        card_ids, _ = cls._kv_card_info(pgrid, stop_row=stop_row)
        return card_ids

    @staticmethod
    def _has_intervening_lot_heading(doc: Document, block_a: int, block_b: int) -> bool:
        lo, hi = min(block_a, block_b), max(block_a, block_b)
        for b_idx in range(lo + 1, hi):
            blk = doc.blocks[b_idx] if 0 <= b_idx < len(doc.blocks) else None
            if not isinstance(blk, dict) or blk.get("kind") == "table":
                continue
            for line in str(blk.get("text") or "").splitlines():
                if _PARA_LOT_HEAD_RE.match(line.strip()):
                    return True
        return False

    @staticmethod
    def _has_intervening_table_lot_row(pgrid: ParsedTableGrid, row_start: int, row_end: int) -> bool:
        lo, hi = min(row_start, row_end), max(row_start, row_end)
        for r in range(lo + 1, hi):
            if not (0 <= r < len(pgrid.rows)):
                continue
            for c, cell in enumerate(pgrid.rows[r]):
                if cell is None or cell.origin_row != r or cell.col != cell.origin_col:
                    continue
                txt = cell.text.strip()
                if txt and (_PARA_LOT_HEAD_RE.match(txt) or _is_kv_table_lot_label(_clean_kv_label(txt))):
                    return True
        return False

    @staticmethod
    def _find_quote_in_row_group(
        pgrid: ParsedTableGrid,
        block_idx: int,
        row_start: int,
        row_end: int,
        quote_text: str,
    ) -> Span | None:
        if not quote_text:
            return None
        seen_origins: set[tuple[int, int]] = set()
        for r in range(max(0, row_start), min(row_end, len(pgrid.rows))):
            for c, cell in enumerate(pgrid.rows[r]):
                if cell is None:
                    continue
                ok = (cell.origin_row, cell.origin_col)
                if ok in seen_origins:
                    continue
                seen_origins.add(ok)
                off = cell.text.find(quote_text)
                if off >= 0:
                    return Span(
                        text=quote_text,
                        block=block_idx,
                        char_start=cell.span.char_start + off,
                        char_end=cell.span.char_start + off + len(quote_text),
                        row=cell.origin_row,
                        col=cell.origin_col,
                    )
        return None

    @staticmethod
    def _find_quote_in_col_group(
        pgrid: ParsedTableGrid,
        block_idx: int,
        data_start: int,
        col_start: int,
        col_end: int,
        quote_text: str,
    ) -> Span | None:
        if not quote_text:
            return None
        seen_origins: set[tuple[int, int]] = set()
        for r in range(max(0, data_start), len(pgrid.rows)):
            row = pgrid.rows[r]
            for c in range(max(0, col_start), min(col_end, len(row))):
                cell = row[c]
                if cell is None:
                    continue
                ok = (cell.origin_row, cell.origin_col)
                if ok in seen_origins:
                    continue
                seen_origins.add(ok)
                off = cell.text.find(quote_text)
                if off >= 0:
                    return Span(
                        text=quote_text,
                        block=block_idx,
                        char_start=cell.span.char_start + off,
                        char_end=cell.span.char_start + off + len(quote_text),
                        row=cell.origin_row,
                        col=cell.origin_col,
                    )
        return None

    def _reanchor_prov(
        self,
        state: VerificationState,
        prov_b: object,
        span: Span | None,
    ) -> tuple[bool, dict | None]:
        if span is None:
            return False, None
        conf = float((prov_b or {}).get("confidence", 0.85)) if isinstance(prov_b, dict) else 0.85
        method = str((prov_b or {}).get("method", "model")) if isinstance(prov_b, dict) else "model"
        return True, state.ctx.prov(span, confidence=conf, method=method)

    def _check_locality(
        self,
        state: VerificationState,
        grids: dict[int, ParsedTableGrid],
        bindings: dict[int, object],
        loc_a: dict,
        prov_b: object,
        *,
        raw_quote_fallback: str | None = None,
        field_kind: str = "",
    ) -> tuple[bool, dict | None]:
        """Return (is_ok, optional_reanchored_prov)."""
        loc_b = self._resolve_locator(state, prov_b)
        if loc_b is None:
            return True, None
        b_a, b_b = loc_a.get("block"), loc_b.get("block")
        if not isinstance(b_a, int) or not isinstance(b_b, int):
            return True, None
        blk_a = state.doc.blocks[b_a] if 0 <= b_a < len(state.doc.blocks) else None
        is_tbl_a = isinstance(blk_a, dict) and blk_a.get("kind") == "table"
        if b_a == b_b and is_tbl_a:
            pgrid = grids.setdefault(b_a, DOMTableGridParser.parse_block(state.doc, b_a))
            ra, ca = loc_a.get("row"), loc_a.get("col")
            rb, cb = loc_b.get("row"), loc_b.get("col")
            if not all(isinstance(v, int) and not isinstance(v, bool) for v in (ra, ca, rb, cb)):
                return True, None

            if b_a not in bindings:
                bindings[b_a] = self._horizontal_binding(pgrid)
            h_binding = bindings[b_a]
            q_text = raw_quote_fallback or (state.doc.quote(loc_b) or "")

            # Case 1: Both cells inside horizontal table data region -> strict logical row match.
            if h_binding is not None and ra >= h_binding.data_start_row and rb >= h_binding.data_start_row:
                if self._same_table_logical_row(pgrid, loc_a, loc_b):
                    return True, None
                r_start, r_end = self._cell_row_group(pgrid, ra, ca)
                return self._reanchor_prov(
                    state, prov_b, self._find_quote_in_row_group(pgrid, b_a, r_start, r_end, q_text),
                )

            # Case 2: Opposite sides of an embedded horizontal table header.
            if h_binding is not None and ((ra >= h_binding.data_start_row) != (rb >= h_binding.data_start_row)):
                if (
                    field_kind == "price"
                    and h_binding.price_col is None
                    and ra >= h_binding.data_start_row
                    and rb < h_binding.data_start_row
                    and not self._has_intervening_table_lot_row(pgrid, rb, h_binding.header_rows[0])
                ):
                    return True, None
                if ra >= h_binding.data_start_row:
                    r_start, r_end = self._cell_row_group(pgrid, ra, ca)
                    return self._reanchor_prov(
                        state, prov_b, self._find_quote_in_row_group(pgrid, b_a, r_start, r_end, q_text),
                    )
                return False, None

            # Case 3: Transposed column-per-record table -> strict logical column match.
            t_start = self._transposed_data_start(pgrid)
            if t_start is not None and ra >= t_start and rb >= t_start:
                if self._same_table_logical_col(pgrid, loc_a, loc_b):
                    return True, None
                c_start, c_end = self._cell_col_group(pgrid, ra, ca)
                return self._reanchor_prov(
                    state, prov_b, self._find_quote_in_col_group(pgrid, b_a, t_start, c_start, c_end, q_text),
                )

            # Case 4: Vertical KV card table (allow within same card, block across card/lot boundaries).
            stop_row = h_binding.header_rows[0] if h_binding is not None else None
            card_ids = self._kv_card_ids(pgrid, stop_row=stop_row)
            if 0 <= ra < len(card_ids) and 0 <= rb < len(card_ids):
                if card_ids[ra] == card_ids[rb]:
                    return True, None
                target_card = card_ids[ra]
                c_start = next((idx for idx, cid in enumerate(card_ids) if cid == target_card), ra)
                c_end = max((idx for idx, cid in enumerate(card_ids) if cid == target_card), default=ra) + 1
                return self._reanchor_prov(
                    state, prov_b, self._find_quote_in_row_group(pgrid, b_a, c_start, c_end, q_text),
                )
            return False, None
        if b_a != b_b and self._has_intervening_lot_heading(state.doc, b_a, b_b):
            return False, None
        return True, None

    def _row_lots_for_table_row(
        self,
        pgrid: ParsedTableGrid,
        h_binding,
        row_idx: int,
        col_idx: int,
        card_lots: list[list[str]] | None = None,
    ) -> tuple[list[str], bool]:
        if h_binding is not None and row_idx >= h_binding.data_start_row:
            lot_col = getattr(h_binding, "lot_col", None)
            if lot_col is None:
                return [], False
            r_start, r_end = self._cell_row_group(pgrid, row_idx, col_idx)
            is_desc = bool(
                getattr(h_binding, "is_descriptive_lot_col", False)
                or lot_col == getattr(h_binding, "lot_name_col", None)
            )
            collected: list[str] = []
            for rr in range(max(h_binding.data_start_row, r_start), min(r_end, len(pgrid.rows))):
                cell = pgrid.rows[rr][lot_col] if 0 <= lot_col < len(pgrid.rows[rr]) else None
                if cell is None or not cell.text.strip():
                    continue
                for lk in self._extract_lot_keys_from_text(cell.text, is_descriptive_col=is_desc):
                    if lk not in collected:
                        collected.append(lk)
            return collected, True
        if card_lots is not None and 0 <= row_idx < len(card_lots):
            return card_lots[row_idx], True
        return [], False

    @classmethod
    def _para_lot_keys_for_block(cls, doc: Document, block_idx: int) -> list[str]:
        if not (0 <= block_idx < len(doc.blocks)):
            return []
        for idx in range(block_idx, -1, -1):
            blk = doc.blocks[idx]
            if not isinstance(blk, dict):
                continue
            if blk.get("kind") == "table":
                break
            lines = [ln.strip() for ln in str(blk.get("text") or "").splitlines() if ln.strip()]
            for ln in reversed(lines) if idx == block_idx else lines:
                keys = cls._extract_lot_keys_from_text(ln, is_descriptive_col=True)
                if keys:
                    return keys
        return []

    def _locator_compatible_with_lot(
        self,
        state: VerificationState,
        grids: dict[int, ParsedTableGrid],
        bindings: dict[int, object],
        loc: dict | None,
        lot_key: str,
        *,
        total_lots: int,
    ) -> tuple[bool, bool]:
        """Return (is_compatible, has_explicit_row_lot) for loc against expected lot_key."""
        if loc is None:
            return True, False
        exp_key = normalize_lot_key(lot_key)
        b_idx = loc.get("block")
        if not isinstance(b_idx, int) or isinstance(b_idx, bool) or not (0 <= b_idx < len(state.doc.blocks)):
            return True, False
        blk = state.doc.blocks[b_idx]
        if isinstance(blk, dict) and blk.get("kind") == "table":
            r_idx, c_idx = loc.get("row"), loc.get("col")
            if not isinstance(r_idx, int) or not isinstance(c_idx, int):
                return True, False
            pgrid = grids.setdefault(b_idx, DOMTableGridParser.parse_block(state.doc, b_idx))
            if b_idx not in bindings:
                bindings[b_idx] = self._horizontal_binding(pgrid)
            h_binding = bindings[b_idx]
            stop_row = h_binding.header_rows[0] if h_binding is not None else None
            _, card_lots = self._kv_card_info(pgrid, stop_row=stop_row)
            row_lots, has_slot = self._row_lots_for_table_row(pgrid, h_binding, r_idx, c_idx, card_lots=card_lots)
            if row_lots:
                return (exp_key in row_lots), True
            return True, has_slot
        if total_lots >= 2:
            para_lots = self._para_lot_keys_for_block(state.doc, b_idx)
            if para_lots:
                return (exp_key in para_lots), True
        return True, False

    def _find_quote_in_matching_lot(
        self,
        state: VerificationState,
        grids: dict[int, ParsedTableGrid],
        bindings: dict[int, object],
        loc: dict,
        lot_key: str,
        quote_text: str,
        *,
        lot_anchor: dict | None = None,
    ) -> Span | None:
        if not quote_text:
            return None
        exp_key = normalize_lot_key(lot_key)
        b_idx = loc.get("block")
        if isinstance(lot_anchor, dict) and lot_anchor.get("block") == b_idx:
            blk = state.doc.blocks[b_idx] if isinstance(b_idx, int) and 0 <= b_idx < len(state.doc.blocks) else None
            if isinstance(blk, dict) and blk.get("kind") == "table":
                pgrid = grids.setdefault(b_idx, DOMTableGridParser.parse_block(state.doc, b_idx))
                ra, ca = lot_anchor.get("row"), lot_anchor.get("col")
                if isinstance(ra, int) and isinstance(ca, int):
                    if b_idx not in bindings:
                        bindings[b_idx] = self._horizontal_binding(pgrid)
                    h_binding = bindings[b_idx]
                    if h_binding is not None and ra >= h_binding.data_start_row:
                        r_start, r_end = self._cell_row_group(pgrid, ra, ca)
                        if (found := self._find_quote_in_row_group(pgrid, b_idx, r_start, r_end, quote_text)) is not None:
                            return found
        if isinstance(b_idx, int) and 0 <= b_idx < len(state.doc.blocks):
            blk = state.doc.blocks[b_idx]
            if isinstance(blk, dict) and blk.get("kind") == "table":
                pgrid = grids.setdefault(b_idx, DOMTableGridParser.parse_block(state.doc, b_idx))
                if b_idx not in bindings:
                    bindings[b_idx] = self._horizontal_binding(pgrid)
                h_binding = bindings[b_idx]
                stop_row = h_binding.header_rows[0] if h_binding is not None else None
                _, card_lots = self._kv_card_info(pgrid, stop_row=stop_row)
                for rr in range(len(pgrid.rows)):
                    row_lots, _ = self._row_lots_for_table_row(pgrid, h_binding, rr, 0, card_lots=card_lots)
                    if row_lots and exp_key in row_lots:
                        if (found := self._find_quote_in_row_group(pgrid, b_idx, rr, rr + 1, quote_text)) is not None:
                            return found
        return None

    def apply(self, state: VerificationState) -> None:
        grids: dict[int, ParsedTableGrid] = {}
        bindings: dict[int, object] = {}
        lots_list = [l for l in (state.fact.get("lots") or ()) if isinstance(l, dict)]
        total_lots = len(lots_list)
        explicit_slot_by_lot: dict[int, bool] = {}
        for lot_idx, lot in enumerate(state.fact.get("lots") or ()):
            if not isinstance(lot, dict):
                continue
            lot_key = str(lot.get("lot_key") or "1")
            lot_path = f"/lots/{lot_idx}"
            surviving_brs: list[dict] = []
            for br_idx, br in enumerate(lot.get("bid_results") or ()):
                if not isinstance(br, dict):
                    continue
                bidder = br.get("bidder")
                if not isinstance(bidder, dict):
                    surviving_brs.append(br)
                    continue
                loc_a = self._resolve_locator(state, bidder.get("prov"))
                br_path = f"{lot_path}/bid_results/{br_idx}"
                if loc_a is not None:
                    lot_ok, has_slot = self._locator_compatible_with_lot(
                        state, grids, bindings, loc_a, lot_key, total_lots=total_lots,
                    )
                    if lot_ok and has_slot:
                        explicit_slot_by_lot[lot_idx] = True
                    if not lot_ok:
                        re_span = self._find_quote_in_matching_lot(
                            state, grids, bindings, loc_a, lot_key, str(bidder.get("name_raw") or state.doc.quote(loc_a) or ""),
                        )
                        if re_span is not None:
                            _, new_b_prov = self._reanchor_prov(state, bidder.get("prov"), re_span)
                            if new_b_prov is not None:
                                bidder["prov"] = new_b_prov
                                loc_a = self._resolve_locator(state, new_b_prov)
                        else:
                            _warn(
                                state.warnings,
                                "TABLE_ROW_LOCALITY_CONFLICT",
                                f"{br_path}/bidder",
                                f"中标/候选人主体所属标段与 lot_key={lot_key!r} 冲突，已拦截",
                            )
                            continue
                if loc_a is None:
                    surviving_brs.append(br)
                    continue

                if "uscc_prov" in bidder:
                    ok, new_prov = self._check_locality(
                        state,
                        grids,
                        bindings,
                        loc_a,
                        bidder.get("uscc_prov"),
                        raw_quote_fallback=str(bidder.get("uscc") or ""),
                        field_kind="uscc",
                    )
                    if not ok:
                        bidder.pop("uscc", None)
                        bidder.pop("uscc_prov", None)
                        _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", f"{br_path}/bidder/uscc", "中标/候选人USCC与主体不在同一逻辑表行，已拦截")
                    elif new_prov is not None:
                        bidder["uscc_prov"] = new_prov

                if isinstance(br.get("price"), dict):
                    pr = br["price"]
                    ok, new_prov = self._check_locality(
                        state,
                        grids,
                        bindings,
                        loc_a,
                        pr.get("prov"),
                        raw_quote_fallback=str(pr.get("raw") or ""),
                        field_kind="price",
                    )
                    if not ok:
                        br.pop("price", None)
                        br.pop("price_kind", None)
                        br.pop("price_kind_prov", None)
                        _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", f"{br_path}/price", "报价与中标/候选人主体不在同一逻辑表行，已拦截")
                    elif new_prov is not None:
                        pr["prov"] = new_prov
                        if "price_kind_prov" in br:
                            br["price_kind_prov"] = new_prov

                if isinstance(br.get("consortium_members"), list):
                    kept_m: list[dict] = []
                    for m_idx, cm in enumerate(br["consortium_members"]):
                        if not isinstance(cm, dict):
                            continue
                        ok, new_prov = self._check_locality(
                            state,
                            grids,
                            bindings,
                            loc_a,
                            cm.get("prov"),
                            raw_quote_fallback=str(cm.get("name_raw") or ""),
                            field_kind="consortium_member",
                        )
                        if not ok:
                            _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", f"{br_path}/consortium_members/{m_idx}", "联合体成员与牵头人不在同一逻辑表行，已拦截")
                            continue
                        if new_prov is not None:
                            cm["prov"] = new_prov
                        kept_m.append(cm)
                    if kept_m:
                        br["consortium_members"] = kept_m
                    else:
                        br.pop("consortium_members", None)

                if isinstance(br.get("awarded_items"), list):
                    kept_ai: list[dict] = []
                    for ai_idx, ai in enumerate(br["awarded_items"]):
                        if not isinstance(ai, dict):
                            continue
                        anchor_ai = ai.get("name") if isinstance(ai.get("name"), dict) else None
                        anchor_prov = anchor_ai.get("prov") if anchor_ai else None
                        raw_q = str(anchor_ai.get("value") or "") if anchor_ai else None
                        if anchor_prov is None:
                            for fk in ("brand", "model", "unit_price"):
                                if isinstance(ai.get(fk), dict) and isinstance(ai[fk].get("prov"), dict):
                                    anchor_prov = ai[fk]["prov"]
                                    raw_q = str(ai[fk].get("value") or ai[fk].get("raw") or "")
                                    break
                        ok, new_prov = self._check_locality(
                            state,
                            grids,
                            bindings,
                            loc_a,
                            anchor_prov,
                            raw_quote_fallback=raw_q,
                            field_kind="awarded_item",
                        )
                        if not ok:
                            _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", f"{br_path}/awarded_items/{ai_idx}", "中标货物明细与中标人主体不在同一逻辑表行，已拦截")
                            continue
                        if new_prov is not None and anchor_ai is not None:
                            anchor_ai["prov"] = new_prov
                        kept_ai.append(ai)
                    if kept_ai:
                        br["awarded_items"] = kept_ai
                    else:
                        br.pop("awarded_items", None)

                surviving_brs.append(br)

            if isinstance(lot.get("bid_results"), list):
                if surviving_brs:
                    lot["bid_results"] = surviving_brs
                else:
                    lot.pop("bid_results", None)

            # Determine canonical lot anchor (first surviving compatible bidder or lot name).
            lot_anchor: dict | None = None
            for sbr in surviving_brs:
                if isinstance(sbr, dict) and isinstance(sbr.get("bidder"), dict):
                    cand_loc = self._resolve_locator(state, sbr["bidder"].get("prov"))
                    if cand_loc is not None:
                        lot_anchor = cand_loc
                        break
            if isinstance(lot.get("name"), dict):
                name_loc = self._resolve_locator(state, lot["name"].get("prov"))
                if name_loc is not None:
                    name_ok, _ = self._locator_compatible_with_lot(
                        state, grids, bindings, name_loc, lot_key, total_lots=total_lots,
                    )
                    if not name_ok:
                        re_sp = self._find_quote_in_matching_lot(
                            state, grids, bindings, name_loc, lot_key,
                            str(lot["name"].get("value") or state.doc.quote(name_loc) or ""),
                            lot_anchor=lot_anchor,
                        )
                        if re_sp is not None:
                            _, new_n_prov = self._reanchor_prov(state, lot["name"].get("prov"), re_sp)
                            if new_n_prov is not None:
                                lot["name"]["prov"] = new_n_prov
                                name_loc = self._resolve_locator(state, new_n_prov)
                        else:
                            lot.pop("name", None)
                            name_loc = None
                            _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", f"{lot_path}/name", f"标段名称所属标段与 lot_key={lot_key!r} 冲突，已拦截")
                    if lot_anchor is None and name_loc is not None:
                        lot_anchor = name_loc

            # Check lot-level monetary fields (budget, max_price, bid_bond, document_fee).
            for mf in ("budget", "max_price", "bid_bond", "document_fee"):
                mval = lot.get(mf)
                if not isinstance(mval, dict):
                    continue
                mloc = self._resolve_locator(state, mval.get("prov"))
                if mloc is None:
                    continue
                q_fb = str(mval.get("raw") or mval.get("value") or "")
                lot_ok, _ = self._locator_compatible_with_lot(
                    state, grids, bindings, mloc, lot_key, total_lots=total_lots,
                )
                if not lot_ok:
                    re_sp = self._find_quote_in_matching_lot(
                        state, grids, bindings, mloc, lot_key, q_fb, lot_anchor=lot_anchor,
                    )
                    if re_sp is not None:
                        _, new_m_prov = self._reanchor_prov(state, mval.get("prov"), re_sp)
                        if new_m_prov is not None:
                            mval["prov"] = new_m_prov
                            mloc = self._resolve_locator(state, new_m_prov)
                    else:
                        lot.pop(mf, None)
                        _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", f"{lot_path}/{mf}", f"标段字段 {mf} 所属标段与 lot_key={lot_key!r} 冲突，已拦截")
                        continue
                if lot_anchor is not None and mloc is not None:
                    ok, new_prov = self._check_locality(
                        state, grids, bindings, lot_anchor, mval.get("prov"), raw_quote_fallback=q_fb, field_kind=mf,
                    )
                    if not ok:
                        lot.pop(mf, None)
                        _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", f"{lot_path}/{mf}", f"标段字段 {mf} 与标段主体不在同一逻辑表行，已拦截")
                    elif new_prov is not None:
                        mval["prov"] = new_prov

            # Check lot items against lot_key, lot_anchor, and per-item row locality.
            if isinstance(lot.get("items"), list):
                kept_items: list[dict] = []
                for it_idx, it in enumerate(lot["items"]):
                    if not isinstance(it, dict):
                        continue
                    it_path = f"{lot_path}/items/{it_idx}"
                    it_anchor_obj = it.get("name") if isinstance(it.get("name"), dict) else None
                    it_anchor_prov = it_anchor_obj.get("prov") if it_anchor_obj else None
                    it_q_fb = str(it_anchor_obj.get("value") or "") if it_anchor_obj else ""
                    if it_anchor_prov is None:
                        for fk in ("brand_required", "model_required", "spec", "unit_price", "quantity"):
                            if isinstance(it.get(fk), dict) and isinstance(it[fk].get("prov"), dict):
                                it_anchor_prov = it[fk]["prov"]
                                it_q_fb = str(it[fk].get("value") or it[fk].get("raw") or "")
                                break
                    it_loc = self._resolve_locator(state, it_anchor_prov)
                    if it_loc is not None:
                        it_lot_ok, it_has_explicit = self._locator_compatible_with_lot(
                            state, grids, bindings, it_loc, lot_key, total_lots=total_lots,
                        )
                        if not it_lot_ok:
                            re_sp = self._find_quote_in_matching_lot(
                                state, grids, bindings, it_loc, lot_key, it_q_fb, lot_anchor=lot_anchor,
                            )
                            if re_sp is not None and it_anchor_obj is not None:
                                _, new_it_prov = self._reanchor_prov(state, it_anchor_prov, re_sp)
                                if new_it_prov is not None:
                                    it_anchor_obj["prov"] = new_it_prov
                                    it_anchor_prov = new_it_prov
                                    it_loc = self._resolve_locator(state, new_it_prov)
                            else:
                                _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", it_path, f"采购货物明细所属标段与 lot_key={lot_key!r} 冲突，已拦截")
                                continue
                        # Multi-item table sharing same explicit lot_col/KV-card lot is valid; check row locality only when lot column didn't explicitly bind multiple rows.
                        if lot_anchor is not None and it_loc is not None and not it_has_explicit:
                            ok_it, new_it_prov = self._check_locality(
                                state, grids, bindings, lot_anchor, it_anchor_prov, raw_quote_fallback=it_q_fb, field_kind="item",
                            )
                            if not ok_it:
                                _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", it_path, "采购货物明细与标段主体不在同一逻辑表行，已拦截")
                                continue
                            if new_it_prov is not None and it_anchor_obj is not None:
                                it_anchor_obj["prov"] = new_it_prov
                                it_loc = self._resolve_locator(state, new_it_prov)

                    # Intra-item subfield row locality against item.name
                    if it_loc is not None and it_anchor_obj is not None:
                        for sub_k in ("spec", "brand_required", "model_required", "quantity", "unit_price"):
                            sval = it.get(sub_k)
                            if not isinstance(sval, dict) or not isinstance(sval.get("prov"), dict):
                                continue
                            sub_q = str(sval.get("raw") or sval.get("value") or "")
                            ok_sub, new_sub_prov = self._check_locality(
                                state, grids, bindings, it_loc, sval.get("prov"), raw_quote_fallback=sub_q, field_kind=sub_k,
                            )
                            if not ok_sub:
                                it.pop(sub_k, None)
                                _warn(state.warnings, "TABLE_ROW_LOCALITY_CONFLICT", f"{it_path}/{sub_k}", f"品目属性 {sub_k} 与品目名称不在同一逻辑表行，已拦截")
                            elif new_sub_prov is not None:
                                sval["prov"] = new_sub_prov
                    kept_items.append(it)
                if kept_items:
                    lot["items"] = kept_items
                else:
                    lot.pop("items", None)

        # Cross-lot anti-cloning guard: reject identical (bidder, price, evidence_ref) cloned across distinct lots.
        if total_lots >= 2:
            _void_endings = frozenset({"voided", "failed_bid", "abandoned", "failed", "cancelled", "terminated"})
            _doc_void_re = re.compile(
                r"(?:第\s*([一二三四五六七八九十\d]+)\s*(?:包|标段|标包|分包|包件)"
                r"|(?:分包|标段|标包|包件|包)\s*([一二三四五六七八九十\d]+))"
                r"[^。；;\n]{0,40}?(?<![未不无])(?:废标|流标|终止采购|招标失败|采购失败)"
            )
            doc_voided_keys: set[str] = set()
            for u in state.doc.units():
                for m in _doc_void_re.finditer(u.text):
                    tok = m.group(1) or m.group(2)
                    if tok:
                        doc_voided_keys.add(normalize_lot_key(tok))
            all_lots = list(state.fact.get("lots") or ())
            lot_meta: dict[int, tuple[bool, bool]] = {}
            for li, lot in enumerate(all_lots):
                if not isinstance(lot, dict):
                    continue
                lot_end = lot.get("ending")
                has_ending_void = isinstance(lot_end, dict) and lot_end.get("ending_type") in _void_endings
                is_doc_void = normalize_lot_key(str(lot.get("lot_key") or "1")) in doc_voided_keys
                lot_meta[li] = (has_ending_void, is_doc_void)
            priority_order = sorted(
                lot_meta.keys(),
                key=lambda li: (
                    lot_meta[li][0] or lot_meta[li][1],
                    not explicit_slot_by_lot.get(li, False),
                    li,
                ),
            )
            seen_cross_lot_sigs: set[tuple[str, str, str]] = set()
            for lot_idx in priority_order:
                lot = all_lots[lot_idx]
                if not isinstance(lot.get("bid_results"), list):
                    continue
                has_ending_void, is_doc_void = lot_meta[lot_idx]
                kept_brs: list[dict] = []
                for br_idx, br in enumerate(lot["bid_results"]):
                    if not isinstance(br, dict):
                        continue
                    if has_ending_void:
                        _warn(
                            state.warnings,
                            "TABLE_ROW_LOCALITY_CONFLICT",
                            f"/lots/{lot_idx}/bid_results/{br_idx}",
                            "标段已废标/流标，已拦截克隆中标行",
                        )
                        continue
                    bidder_obj = br.get("bidder") if isinstance(br.get("bidder"), dict) else {}
                    price_obj = br.get("price") if isinstance(br.get("price"), dict) else {}
                    b_name = str(bidder_obj.get("name_raw") or "").strip().lower()
                    p_val = str(price_obj.get("value") or price_obj.get("raw") or "").strip()
                    p_ev = price_obj.get("prov")
                    ev_key = json.dumps(p_ev.get("locator") or p_ev, sort_keys=True, ensure_ascii=False) if isinstance(p_ev, dict) else ""
                    if b_name and p_val and ev_key:
                        csig = (b_name, p_val, ev_key)
                        if csig in seen_cross_lot_sigs:
                            _warn(
                                state.warnings,
                                "TABLE_ROW_LOCALITY_CONFLICT",
                                f"/lots/{lot_idx}/bid_results/{br_idx}",
                                f"跨标段重复引用同一报价证据 ({b_name}, {p_val})，已拦截克隆行",
                            )
                            continue
                        if not is_doc_void:
                            seen_cross_lot_sigs.add(csig)
                    kept_brs.append(br)
                if kept_brs:
                    lot["bid_results"] = kept_brs
                else:
                    lot.pop("bid_results", None)


class StageCompatibilityRule(VerificationRule):
    """Enforce notice_type <-> stage / is_winner invariants across all bid_results."""

    name = "stage_compatibility"

    def apply(self, state: VerificationState) -> None:
        nt = state.fact.get("notice_type")
        for lot in state.fact.get("lots") or ():
            if not isinstance(lot, dict):
                continue
            for br in lot.get("bid_results") or ():
                if not isinstance(br, dict):
                    continue
                if nt == "candidate":
                    br["stage"] = "candidate"
                    br.pop("is_winner", None)
                elif nt == "award":
                    br["stage"] = "award"
                if br.get("result_kind") == "framework_shortlist":
                    br["is_winner"] = False


class AmountPlausibilityRule(VerificationRule):
    """Guard against agency-fee hijacking on winner prices and implausible unit/total-investment amounts."""

    name = "amount_plausibility"

    def apply(self, state: VerificationState) -> None:
        title_obj = state.fact.get("title") or (state.base_fact or {}).get("title")
        title_val = str(title_obj.get("value") or "") if isinstance(title_obj, dict) else ""
        if isinstance(state.fact.get("max_price"), dict) and _is_implausible_unit_max_price(
            state.fact["max_price"], state.fact.get("budget") or (state.base_fact or {}).get("budget"),
        ):
            state.fact.pop("max_price", None)
            _warn(state.warnings, "UNVERIFIED_MODEL_UNIT_PRICE", "/max_price", "单价或异常小额数值不可写入最高限价")
        if _is_inflated_total_investment_budget(
            state.fact.get("budget"), state.fact.get("max_price") or (state.base_fact or {}).get("max_price"), title_val,
        ):
            state.fact.pop("budget", None)
            _warn(state.warnings, "UNVERIFIED_MODEL_TOTAL_INVESTMENT", "/budget", "母项目总投资额不可写入采购预算")

        for lot_idx, lot in enumerate(state.fact.get("lots") or ()):
            if not isinstance(lot, dict):
                continue
            for br_idx, br in enumerate(lot.get("bid_results") or ()):
                if not isinstance(br, dict) or not isinstance(br.get("price"), dict):
                    continue
                pr = br["price"]
                loc = TableRowLocalityRule._resolve_locator(state, pr.get("prov"))
                if loc is not None and _locator_is_agency_fee_context(state.doc, loc, str(pr.get("raw") or "")):
                    br.pop("price", None)
                    br.pop("price_kind", None)
                    br.pop("price_kind_prov", None)
                    _warn(state.warnings, "UNVERIFIED_MODEL_MONEY", f"/lots/{lot_idx}/bid_results/{br_idx}/price", "代理服务费/收费金额不可写入中标成交金额")


class DecisionBriefGroundingRule(VerificationRule):
    """Ensure model decision_brief carries valid verbatim evidence and zero fabricated claims."""

    name = "decision_brief_grounding"

    def apply(self, state: VerificationState) -> None:
        db = state.fact.get("decision_brief")
        if not isinstance(db, dict):
            return
        prov = db.get("prov") if isinstance(db.get("prov"), dict) else None
        if isinstance(prov, dict) and prov.get("method") == "rule":
            return
        summary = str(db.get("summary") or "")
        if not isinstance(prov, dict) or not isinstance(prov.get("evidence_ref"), str):
            state.fact.pop("decision_brief", None)
            _warn(state.warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "决策摘要缺少证据引用")
            return
        title_loc = _resolve_title_locator(
            state.doc,
            None,
            fact=state.fact,
            base_fact=state.base_fact,
            evidence=state.ctx.evidence,
            base_evidence=state.base_evidence,
        )
        db_loc = TableRowLocalityRule._resolve_locator(state, prov)
        if _doc_has_substantive_body(state.doc, title_loc) and _locator_is_title_only(db_loc, title_loc):
            state.fact.pop("decision_brief", None)
            _warn(state.warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", "存在正文块时禁止决策摘要仅锚定标题")
            return
        if (claim_err := _brief_claims_grounded(summary, state.doc, state.fact, state.base_fact)) is not None:
            state.fact.pop("decision_brief", None)
            _warn(state.warnings, "UNVERIFIED_MODEL_DECISION_BRIEF", "/decision_brief", claim_err)


class VerificationChain:
    """Sequential VerificationRule pipeline enforcing evidence grounding, 2D row locality, and plausibility."""

    def __init__(self, rules: tuple[VerificationRule, ...]) -> None:
        self._rules = rules

    @classmethod
    def default(cls) -> "VerificationChain":
        return cls((
            VerbatimSpanRule(),
            TableRowLocalityRule(),
            StageCompatibilityRule(),
            AmountPlausibilityRule(),
            DecisionBriefGroundingRule(),
        ))

    def run(self, state: VerificationState) -> VerificationState:
        for rule in self._rules:
            rule.apply(state)
        return state
