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
import math
import re
from collections.abc import Callable
from datetime import datetime

from miaoqia.sdk import Document, ExtractionContext, ExtractionResult, verify_quote_span
from miaoqia.sdk.validation import evidence_links

from ._common import MAX_ORG_NAME_BYTES

SUPPORTED_NOTICE_TYPES = (
    "tender",
    "award",
    "candidate",
    "contract",
    "intent",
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

SUBJECT_CATEGORY_SCHEME = "miaoqia:procurement-subject"
SUBJECT_CATEGORY_SCHEME_VERSION = "1.0.0"
SUBJECT_CATEGORY_CODES = (
    "construction_engineering",
    "municipal_infrastructure",
    "water_conservancy_agriculture",
    "electrical_power",
    "consulting_design",
    "property_service",
    "environmental_protection",
    "transport_logistics",
    "financial_legal_admin",
    "it_software",
    "security_weak_current",
    "medical_equipment",
    "industrial_equipment",
    "education_research",
    "building_materials",
    "office_supplies",
    "food_catering",
    "vehicles_fuel",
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


def _verify_money(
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
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选金额未在原文逐字命中：{quote!r}")
        return None
    if "%" in span.text or "％" in span.text:
        _warn(warnings, "UNVERIFIED_MODEL_MONEY", field_path, f"百分比或费率不可写入金额字段：{span.text!r}")
        return None
    money_obj = ctx.money(span, confidence=confidence, method="model")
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
) -> dict | None:
    quote, hb = _unwrap_quote(raw, hint_block)
    if quote is None:
        return None
    span = verify_quote_span(doc, quote, hint_block=hb)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选时间未在原文逐字命中：{quote!r}")
        return None
    parsed = ctx.instant(span, confidence=confidence, method="model")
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
    """核验公告主题品类：类目编码须在白名单内，且证据定位必须严格落于标题原文区间内。"""
    if not isinstance(raw_categories, list) or not title_text:
        return []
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
        quote, _ = _unwrap_quote(item.get("evidence_quote"), None)
        if not quote or not quote.strip():
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"/subject_categories/{idx}",
                  "模型候选主题品类缺少标题原文依据")
            continue
        if quote not in title_text:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"/subject_categories/{idx}",
                  f"模型候选主题品类依据不在公告标题内：{quote!r}")
            continue
        span = _locate_quote_in_title(doc, quote, title_text, title_locator)
        if span is None:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"/subject_categories/{idx}",
                  f"模型候选主题品类依据未在标题区间逐字命中：{quote!r}")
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
            "source_field": "/title/value",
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
        )
        if at is None:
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
            if (val := _verify_text(
                doc, ctx, item.get(quote_key), _hint_block(item, field_name),
                f"{item_path}/{field_name}", confidence, warnings,
            )) is not None:
                entry[field_name] = val

        qty_q, qty_hb = _unwrap_quote(item.get("quantity_quote"), _hint_block(item, "quantity"))
        if qty_q is not None:
            qty_span = verify_quote_span(doc, qty_q, hint_block=qty_hb)
            if qty_span is None:
                _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"{item_path}/quantity",
                      f"模型候选数量未在原文逐字命中：{qty_q!r}")
            elif not POSITIVE_DECIMAL_RE.fullmatch(qty_span.text.strip().replace(",", "")):
                _warn(warnings, "UNVERIFIED_MODEL_QUANTITY", f"{item_path}/quantity",
                      f"模型候选数量不是合法非负十进制数字：{qty_span.text!r}")
            else:
                unit_span = None
                unit_q, unit_hb = _unwrap_quote(item.get("unit_quote"), _hint_block(item, "unit"))
                if unit_q is not None:
                    unit_span = verify_quote_span(doc, unit_q, hint_block=unit_hb)
                if (qty_obj := ctx.quantity(qty_span, unit_span=unit_span, confidence=confidence, method="model")) is not None:
                    entry["quantity"] = qty_obj

        if (unit_price := _verify_money(
            doc, ctx, item.get("unit_price_quote"), _hint_block(item, "unit_price"),
            f"{item_path}/unit_price", confidence, warnings,
        )) is not None:
            entry["unit_price"] = unit_price

        out.append(entry)
    return out


def _verify_lot_requirements(
    doc: Document,
    ctx: ExtractionContext,
    lot_key: str,
    raw_reqs: object,
    lot_path: str,
    confidence: float,
    warnings: list[dict],
) -> list[dict]:
    if not isinstance(raw_reqs, list):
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
        req_text = _verify_text(
            doc, ctx, item.get("text_quote"), _hint_block(item, "text"),
            f"{req_path}/text", confidence, warnings,
        )
        if req_text is None:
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
            if (val := _verify_text(
                doc, item_staged, item.get(quote_key), _hint_block(item, field_name),
                f"{item_path}/{field_name}", confidence, warnings,
            )) is not None:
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
            elif not POSITIVE_DECIMAL_RE.fullmatch(qty_span.text.strip().replace(",", "")):
                _warn(warnings, "UNVERIFIED_MODEL_QUANTITY", f"{item_path}/quantity",
                      f"模型候选成交数量不是合法非负十进制数字：{qty_span.text!r}")
            else:
                unit_span = None
                unit_q, unit_hb = _unwrap_quote(item.get("unit_quote"), _hint_block(item, "unit"))
                if unit_q is not None:
                    unit_span = verify_quote_span(doc, unit_q, hint_block=unit_hb)
                if (qty_obj := item_staged.quantity(qty_span, unit_span=unit_span, confidence=confidence, method="model")) is not None:
                    entry["quantity"] = qty_obj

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
) -> dict | None:
    if not isinstance(raw_cond, dict):
        return None
    cond: dict = {}
    for field_name in VALID_CONDITION_FIELDS:
        raw_val = raw_cond.get(f"{field_name}_quote")
        if raw_val is None:
            continue
        if (val := _verify_text(
            doc, ctx, raw_val, _hint_block(raw_cond, field_name),
            f"{lot_path}/conditions/{field_name}", confidence, warnings,
        )) is not None:
            cond[field_name] = val
    return cond or None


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
    if enrichment_mode:
        notice_type = base_fact["notice_type"]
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

    for field_name in ("budget", "max_price", "award_amount"):
        if (money := _verify_money(doc, staged, candidate.get(f"{field_name}_quote"),
                                   _hint_block(candidate, field_name),
                                   f"/{field_name}", confidence, warnings)) is not None:
            fact[field_name] = money

    if (parsed_pub := _verify_instant(
        doc, staged, candidate.get("published_at_quote"), _hint_block(candidate, "published_at"),
        "/published_at", confidence, warnings,
    )) is not None:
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

    proc_cat = candidate.get("procurement_category")
    if isinstance(proc_cat, str) and proc_cat in VALID_PROCUREMENT_CATEGORIES:
        fact["procurement_category"] = proc_cat

    trading_sys = candidate.get("trading_system")
    if isinstance(trading_sys, str) and trading_sys in VALID_TRADING_SYSTEMS:
        fact["trading_system"] = trading_sys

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
            lot_key = str(raw_key).strip() if raw_key is not None and str(raw_key).strip() else str(lot_idx + 1)
            if lot_key in seen_lot_keys:
                continue
            seen_lot_keys.add(lot_key)

            lot_obj: dict = {"lot_key": lot_key}
            lot_path = f"/lots/{len(lots)}"

            if (lot_name := _verify_text(
                doc, staged, raw_lot.get("name_quote"), _hint_block(raw_lot, "name"),
                f"{lot_path}/name", confidence, warnings,
            )) is not None:
                lot_obj["name"] = lot_name

            lot_cat = raw_lot.get("procurement_category")
            if isinstance(lot_cat, str) and lot_cat in VALID_PROCUREMENT_CATEGORIES:
                lot_obj["procurement_category"] = lot_cat

            for mf in ("budget", "max_price", "bid_bond", "document_fee"):
                if (mv := _verify_money(
                    doc, staged, raw_lot.get(f"{mf}_quote"), _hint_block(raw_lot, mf),
                    f"{lot_path}/{mf}", confidence, warnings,
                )) is not None:
                    lot_obj[mf] = mv

            eval_m = raw_lot.get("evaluation_method")
            if isinstance(eval_m, str) and eval_m in VALID_EVALUATION_METHODS:
                lot_obj["evaluation_method"] = eval_m

            if isinstance(raw_lot.get("consortium_allowed"), bool):
                lot_obj["consortium_allowed"] = raw_lot["consortium_allowed"]

            if isinstance(raw_lot.get("authorization_required"), bool):
                lot_obj["authorization_required"] = raw_lot["authorization_required"]

            if (deadlines := _verify_lot_deadlines(
                doc, staged, lot_key, raw_lot.get("deadlines"), lot_path, confidence, warnings
            )):
                lot_obj["deadlines"] = deadlines

            if (items := _verify_lot_items(
                doc, staged, lot_key, raw_lot.get("items"), lot_path, confidence, warnings
            )):
                lot_obj["items"] = items

            if (reqs := _verify_lot_requirements(
                doc, staged, lot_key, raw_lot.get("requirements"), lot_path, confidence, warnings
            )):
                lot_obj["requirements"] = reqs

            if (cond := _verify_lot_conditions(
                doc, staged, raw_lot.get("conditions"), lot_path, confidence, warnings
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
                        price = _verify_money(
                            doc, staged, raw_br.get("price_quote"), _hint_block(raw_br, "price"),
                            f"{br_path}/price", confidence, warnings,
                        )
                        if price is not None:
                            entry["price"] = price
                            price_kind = raw_br.get("price_kind")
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
                lot_obj["bid_results"] = bid_results
            lots.append(lot_obj)

    fact["lots"] = lots or [{"lot_key": "1"}]

    if not enrichment_mode:
        missing_required = False
        if "title" not in fact:
            missing_required = True
            _warn(warnings, "MISSING_REQUIRED_FIELD", "/title", "公告缺少通过逐字核验的标题，已丢弃该候选事实")
        if notice_type == "contract" and "contract" not in fact:
            missing_required = True
            _warn(warnings, "MISSING_REQUIRED_FIELD", "/contract", "合同公告缺少完整的已核验合同主体与金额，已丢弃该候选事实")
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
      - 绝不覆盖确定性规则已提取出的合法字段、标包元数据与 notice_type；
      - 仅在缺失时补充标量、组织、USCC、联系人、主题品类、标包元数据以及 award/candidate 的 bid_results；
      - 自动清除已被补齐的 NO_RESULT / MISSING_KEY_FIELD 告警；
      - 最终证据字典严格裁剪到合并后事实引用的 ev_ 集合，杜绝孤儿证据。
    """
    merged = copy.deepcopy(base_fact)
    fields_added: list[str] = []
    notice_type = merged.get("notice_type")

    for field in _MERGEABLE_SCALAR_FIELDS:
        if field not in merged and field in llm_fact:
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

    # Subject categories must anchor verbatim inside merged["title"]["value"] & its title locator.
    if not merged.get("subject_categories") and llm_fact.get("subject_categories"):
        title_obj = merged.get("title") if isinstance(merged.get("title"), dict) else None
        title_val = title_obj.get("value") if title_obj else None
        title_ev_id = (title_obj.get("prov") or {}).get("evidence_ref") if title_obj else None
        title_locator = (
            base_evidence[title_ev_id].get("locator")
            if isinstance(title_ev_id, str) and title_ev_id in base_evidence
            else None
        )
        if isinstance(title_val, str) and title_val:
            valid_cats: list[dict] = []
            seen_codes: set[tuple[str, str, str]] = set()
            for item in llm_fact["subject_categories"]:
                if not isinstance(item, dict):
                    continue
                cat = item.get("category")
                prov = item.get("prov")
                if not isinstance(cat, dict) or not isinstance(prov, dict):
                    continue
                key = (cat.get("scheme", ""), cat.get("scheme_version", ""), cat.get("code", ""))
                if key in seen_codes or cat.get("code") not in SUBJECT_CATEGORY_CODES:
                    continue
                ev_ref = prov.get("evidence_ref")
                ev_obj = llm_evidence.get(ev_ref) if isinstance(ev_ref, str) else None
                if ev_obj is None:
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
                seen_codes.add(key)
                valid_cats.append(copy.deepcopy(item))
            if valid_cats:
                merged["subject_categories"] = valid_cats
                fields_added.append("subject_categories")

    # Merge missing lot-level metadata (deadlines, items, requirements, conditions, lot budgets, etc.)
    # onto matching lot_key without overwriting any deterministic lot field or sub-field.
    base_lots = merged.get("lots") or []
    llm_lots = llm_fact.get("lots") or []
    base_by_key = {
        lot["lot_key"]: lot for lot in base_lots if isinstance(lot, dict) and "lot_key" in lot
    }
    lot_meta_added: set[str] = set()
    for llm_lot in llm_lots:
        if not isinstance(llm_lot, dict):
            continue
        lkey = llm_lot.get("lot_key")
        if lkey not in base_by_key:
            continue
        target_lot = base_by_key[lkey]
        for lf in _MERGEABLE_LOT_FIELDS:
            if lf not in llm_lot:
                continue
            if lf == "conditions":
                llm_cond = llm_lot["conditions"]
                if not isinstance(llm_cond, dict) or not llm_cond:
                    continue
                if "conditions" not in target_lot or not isinstance(target_lot["conditions"], dict):
                    target_lot["conditions"] = copy.deepcopy(llm_cond)
                    lot_meta_added.add("lots.conditions")
                else:
                    cond_added = False
                    for ck, cv in llm_cond.items():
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
            elif lf in ("items", "requirements"):
                llm_list = llm_lot[lf]
                if not isinstance(llm_list, list) or not llm_list:
                    continue
                if not target_lot.get(lf):
                    target_lot[lf] = copy.deepcopy(llm_list)
                    lot_meta_added.add(f"lots.{lf}")
            elif lf not in target_lot:
                target_lot[lf] = copy.deepcopy(llm_lot[lf])
                lot_meta_added.add(f"lots.{lf}")

        # Enrich missing awarded_items on existing deterministic bid_results matched by (stage, bidder.name_raw).
        if isinstance(target_lot.get("bid_results"), list) and isinstance(llm_lot.get("bid_results"), list):
            llm_items_by_bidder: dict[tuple[str, str], list[dict]] = {}
            for lbr in llm_lot["bid_results"]:
                if not isinstance(lbr, dict) or not lbr.get("awarded_items"):
                    continue
                bname = (lbr.get("bidder") or {}).get("name_raw") if isinstance(lbr.get("bidder"), dict) else None
                stage = lbr.get("stage")
                if isinstance(bname, str) and isinstance(stage, str):
                    llm_items_by_bidder.setdefault((stage, bname), lbr["awarded_items"])
            if llm_items_by_bidder:
                for tbr in target_lot["bid_results"]:
                    if not isinstance(tbr, dict) or tbr.get("awarded_items"):
                        continue
                    bname = (tbr.get("bidder") or {}).get("name_raw") if isinstance(tbr.get("bidder"), dict) else None
                    stage = tbr.get("stage")
                    if isinstance(bname, str) and isinstance(stage, str) and (stage, bname) in llm_items_by_bidder:
                        tbr["awarded_items"] = copy.deepcopy(llm_items_by_bidder[(stage, bname)])
                        lot_meta_added.add("lots.bid_results.awarded_items")
    for lf in sorted(lot_meta_added):
        fields_added.append(lf)

    # Fill bid_results / result_details_pending ONLY when base_fact lacks results on award/candidate notices,
    # while NEVER overwriting deterministic lot-level fields (ending, conditions, budget, deadlines, etc.).
    if notice_type in ("award", "candidate"):
        base_has_results = any(isinstance(lot, dict) and lot.get("bid_results") for lot in base_lots)
        llm_has_results = any(isinstance(lot, dict) and lot.get("bid_results") for lot in llm_lots)
        if not base_has_results:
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
                    if not base_lots or bare_placeholders:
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
