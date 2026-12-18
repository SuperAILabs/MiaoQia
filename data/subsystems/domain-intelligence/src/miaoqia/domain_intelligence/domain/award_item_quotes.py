"""Pure domain extraction, unit/model normalization, and zero-fabrication comparability for dom_award_item_quotes.

Zero SQLAlchemy, psycopg, or kernel imports (import-linter R5 safe).
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import re
import unicodedata
from typing import Any

from miaoqia.sdk import canon as _canon

from .award_lines import (
    _CROCKFORD32,
    _valid_ev_ref,
    canonical_lot_key,
)
from .notice_projection import (
    MAX_CNY_AMOUNT,
    _cny_decimal,
    _positive_decimal,
    _safe_org_names,
    _text_value,
    collect_canonical_brands_from_parts,
    extract_notice_current,
)

_DISCRETE_UNIT_ALIASES: dict[str, str] = {
    "台": "台",
    "套": "套",
    "件": "件",
    "个": "个",
    "pcs": "个",
    "盒": "盒",
    "支": "支",
    "瓶": "瓶",
    "包": "包",
    "箱": "箱",
    "条": "条",
    "张": "张",
    "块": "块",
    "把": "把",
    "辆": "辆",
    "架": "架",
    "艘": "艘",
    "只": "只",
    "副": "副",
    "双": "双",
    "对": "对",
    "份": "份",
    "组": "组",
    "根": "根",
    "节": "节",
    "孔": "孔",
    "片": "片",
    "米": "米",
    "m": "米",
    "千米": "千米",
    "km": "千米",
    "平方米": "平方米",
    "m2": "平方米",
    "㎡": "平方米",
    "立方米": "立方米",
    "m3": "立方米",
    "㎥": "立方米",
    "升": "升",
    "l": "升",
    "毫升": "毫升",
    "ml": "毫升",
    "克": "克",
    "g": "克",
    "千克": "千克",
    "公斤": "千克",
    "kg": "千克",
    "吨": "吨",
    "t": "吨",
}

_DISCRETE_UNIT_CANONICAL: frozenset[str] = frozenset(_DISCRETE_UNIT_ALIASES.values())
_CURRENCY_OR_RATE_TOKENS: frozenset[str] = frozenset({
    "元", "万元", "亿元", "人民币", "rmb", "cny", "%", "％", "折", "‰",
})
_NON_COMPARABLE_SERVICE_UNITS: frozenset[str] = frozenset({
    "批", "项", "宗", "包件", "标段", "分包", "次", "年", "月", "日", "天", "人天", "人月", "期", "户",
})
_BUNDLED_OR_SERVICE_RE = re.compile(r"一批|打包|整体|总承包|总价包干|配套设施|按实结算|暂估|预算|均摊|按比例|分摊")
_MODEL_WS_RE = re.compile(r"[\s\-_/]+")


def deterministic_quote_id(
    fact_id: str,
    fact_version: int,
    quote_source: str,
    row_ordinal: int,
    attachment_sha256: str | None = None,
) -> str:
    """Derive deterministic 'aiq_' ULID-shaped primary key."""
    key = f"miaoqia:award_item_quote:v1:{fact_id}:{fact_version}:{quote_source}:{attachment_sha256 or ''}:{row_ordinal}"
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return "aiq_" + "".join(_CROCKFORD32[b & 31] for b in digest[:26])


def normalize_unit(raw: str | None) -> str:
    """Normalize SKU measurement/pricing unit; return 'unknown' if empty or currency/rate noise."""
    if not isinstance(raw, str):
        return "unknown"
    txt = unicodedata.normalize("NFKC", raw).strip().lower()
    txt = re.sub(r"^(?:元|万元|亿元)\s*[/／]\s*", "", txt)
    txt = txt.strip("()（）[]【】 \t")
    if not txt or txt in _CURRENCY_OR_RATE_TOKENS:
        return "unknown"
    if txt in _DISCRETE_UNIT_ALIASES:
        return _DISCRETE_UNIT_ALIASES[txt]
    if txt in _NON_COMPARABLE_SERVICE_UNITS:
        return f"svc:{txt}"
    return txt[:24]


def is_discrete_unit(unit_norm: str) -> bool:
    return bool(unit_norm and unit_norm in _DISCRETE_UNIT_CANONICAL)


def normalize_model(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    txt = unicodedata.normalize("NFKC", raw).strip().upper()
    txt = _MODEL_WS_RE.sub("", txt)
    return txt[:64] if txt else None


def normalize_item_name(raw: str) -> str:
    txt = unicodedata.normalize("NFKC", raw or "").strip().lower()
    txt = re.sub(r"\s+", "", txt)
    return txt or "unknown"


def _dec_quant4(val: Decimal | None) -> Decimal | None:
    if val is None or val <= 0 or val > MAX_CNY_AMOUNT:
        return None
    try:
        return val.quantize(Decimal("0.0001"))
    except InvalidOperation:
        return None


def _qty_decimal(raw: object) -> tuple[Decimal | None, str | None]:
    if not isinstance(raw, dict):
        return None, None
    v_str = raw.get("value")
    if v_str is None:
        return None, None
    try:
        d = Decimal(str(v_str).replace(",", "").strip())
    except InvalidOperation:
        return None, None
    if not d.is_finite() or d <= 0:
        return None, None
    unit_raw = str(raw.get("unit_raw") or raw.get("unit") or "").strip() or None
    return d.quantize(Decimal("0.0001")), unit_raw


def evaluate_comparability(
    *,
    item_name: str,
    brand_canonical: str | None,
    model_norm: str | None,
    spec_raw: str | None,
    quantity_value: Decimal | None,
    quantity_unit_norm: str,
    raw_unit_price_cny: Decimal | None,
    unit_price_unit_norm: str,
    total_price_cny: Decimal | None,
    unit_price_evidence_ref: str | None,
    total_price_evidence_ref: str | None,
) -> dict[str, Any]:
    """Enforce zero-fabrication comparability rules (AGENTS.md Section 6).

    Never divides total_price by quantity when quantity != 1 or unit is bundled/unknown.
    """
    scope_blob = " ".join(x for x in (item_name, spec_raw or "") if x)
    is_bundled_text = bool(_BUNDLED_OR_SERVICE_RE.search(scope_blob))

    arithmetic_checked = False
    arithmetic_consistent: bool | None = None
    if (
        raw_unit_price_cny is not None
        and quantity_value is not None
        and total_price_cny is not None
        and total_price_cny > 0
    ):
        arithmetic_checked = True
        expected_total = quantity_value * raw_unit_price_cny
        tol = max(Decimal("1.0"), total_price_cny * Decimal("0.015"))
        arithmetic_consistent = abs(expected_total - total_price_cny) <= tol

    if raw_unit_price_cny is not None:
        if arithmetic_checked and arithmetic_consistent is False:
            return {
                "unit_price_cny": raw_unit_price_cny,
                "unit_price_unit_norm": unit_price_unit_norm,
                "unit_price_evidence_ref": unit_price_evidence_ref,
                "price_basis": "explicit_unit_price",
                "is_comparable_unit_price": False,
                "comparability_reason": "arithmetic_mismatch",
                "arithmetic_checked": True,
                "arithmetic_consistent": False,
            }
        if is_bundled_text:
            return {
                "unit_price_cny": raw_unit_price_cny,
                "unit_price_unit_norm": unit_price_unit_norm,
                "unit_price_evidence_ref": unit_price_evidence_ref,
                "price_basis": "explicit_unit_price",
                "is_comparable_unit_price": False,
                "comparability_reason": "bundled_or_pro_rata_scope",
                "arithmetic_checked": arithmetic_checked,
                "arithmetic_consistent": arithmetic_consistent,
            }
        if not is_discrete_unit(unit_price_unit_norm):
            return {
                "unit_price_cny": raw_unit_price_cny,
                "unit_price_unit_norm": unit_price_unit_norm,
                "unit_price_evidence_ref": unit_price_evidence_ref,
                "price_basis": "explicit_unit_price",
                "is_comparable_unit_price": False,
                "comparability_reason": "non_discrete_or_unknown_unit",
                "arithmetic_checked": arithmetic_checked,
                "arithmetic_consistent": arithmetic_consistent,
            }
        return {
            "unit_price_cny": raw_unit_price_cny,
            "unit_price_unit_norm": unit_price_unit_norm,
            "unit_price_evidence_ref": unit_price_evidence_ref,
            "price_basis": "explicit_unit_price",
            "is_comparable_unit_price": True,
            "comparability_reason": "explicit_discrete_unit_price",
            "arithmetic_checked": arithmetic_checked,
            "arithmetic_consistent": arithmetic_consistent,
        }

    if total_price_cny is not None:
        if (
            quantity_value is not None
            and quantity_value == Decimal("1")
            and is_discrete_unit(quantity_unit_norm)
            and (brand_canonical or model_norm)
            and not is_bundled_text
        ):
            return {
                "unit_price_cny": total_price_cny,
                "unit_price_unit_norm": quantity_unit_norm,
                "unit_price_evidence_ref": total_price_evidence_ref,
                "price_basis": "explicit_qty1_item_total",
                "is_comparable_unit_price": True,
                "comparability_reason": "verified_qty1_single_sku_total",
                "arithmetic_checked": True,
                "arithmetic_consistent": True,
            }
        return {
            "unit_price_cny": None,
            "unit_price_unit_norm": "unknown",
            "unit_price_evidence_ref": None,
            "price_basis": "line_total_only",
            "is_comparable_unit_price": False,
            "comparability_reason": "no_explicit_unit_price_never_divide",
            "arithmetic_checked": False,
            "arithmetic_consistent": None,
        }

    return {
        "unit_price_cny": None,
        "unit_price_unit_norm": "unknown",
        "unit_price_evidence_ref": None,
        "price_basis": "unpriced",
        "is_comparable_unit_price": False,
        "comparability_reason": "unpriced_item",
        "arithmetic_checked": False,
        "arithmetic_consistent": None,
    }


def _resolve_single_brand_canonical(
    *,
    brand_raw: str | None,
    item_name: str,
    model_raw: str | None,
    is_medical: bool,
) -> str | None:
    brands, _ = collect_canonical_brands_from_parts(
        raw_brand_parts=[brand_raw] if brand_raw else [],
        item_names=[item_name] if item_name else [],
        raw_model_parts=[model_raw] if model_raw else [],
        is_medical=is_medical,
    )
    if brands:
        return brands[0]
    if brand_raw and not _canon.is_junk_brand(brand_raw, is_medical=is_medical):
        norm = _canon.normalize_brand(brand_raw, is_medical=is_medical)
        return norm or brand_raw.strip()
    return None


def derive_province_code(region_code: str | None) -> str | None:
    """Derive 6-digit XX0000 province code from a 6-digit administrative region code."""
    if isinstance(region_code, str):
        rc = region_code.strip()
        if len(rc) == 6 and rc.isdigit():
            return f"{rc[:2]}0000"
    return None


def build_item_quote_row(
    *,
    fact_id: str,
    fact_version: int,
    snapshot_ref: str,
    revision_ref: str,
    source_id: str,
    notice_type: str,
    project_id: str | None,
    cluster_id: str | None,
    lot_key_norm: str,
    quote_source: str,
    row_ordinal: int,
    item_dict: dict[str, Any],
    winner_name: str | None,
    winner_org_id: str | None,
    winner_evidence_ref: str | None,
    buyer_name: str | None,
    buyer_org_id: str | None,
    region_code: str | None,
    province_code: str | None,
    categories: list[str],
    published_at: datetime | None,
    observed_at: datetime,
    is_medical: bool,
    is_stage_active: bool = True,
    is_project_active: bool = True,
    is_content_dup: bool = False,
    attachment_sha256: str | None = None,
    attachment_name: str | None = None,
    parser_version: str | None = None,
) -> dict[str, Any] | None:
    item_name = _text_value(item_dict.get("name"))
    if not item_name:
        return None
    brand_raw = _text_value(item_dict.get("brand"))
    model_raw = _text_value(item_dict.get("model"))
    spec_raw = _text_value(item_dict.get("spec"))
    model_norm = normalize_model(model_raw)
    brand_canonical = _resolve_single_brand_canonical(
        brand_raw=brand_raw,
        item_name=item_name,
        model_raw=model_raw,
        is_medical=is_medical,
    )

    mfr_obj = item_dict.get("manufacturer")
    mfr_name = None
    mfr_org_id = None
    if isinstance(mfr_obj, dict):
        mfr_name = (mfr_obj.get("name_raw") or "").strip() or None
        mfr_org_id = (mfr_obj.get("org_id") or "").strip() or None

    qty_val, qty_unit_raw = _qty_decimal(item_dict.get("quantity"))
    qty_unit_norm = normalize_unit(qty_unit_raw)

    up_cny = _dec_quant4(_positive_decimal(_cny_decimal(item_dict.get("unit_price"))))
    up_unit_raw = _text_value(item_dict.get("unit_price_unit"))
    up_unit_norm = normalize_unit(up_unit_raw) if up_cny is not None else "unknown"
    tp_cny = _dec_quant4(_positive_decimal(_cny_decimal(item_dict.get("total_price"))))

    up_ev = _valid_ev_ref(item_dict.get("unit_price"))
    tp_ev = _valid_ev_ref(item_dict.get("total_price"))
    comp = evaluate_comparability(
        item_name=item_name,
        brand_canonical=brand_canonical,
        model_norm=model_norm,
        spec_raw=spec_raw,
        quantity_value=qty_val,
        quantity_unit_norm=qty_unit_norm,
        raw_unit_price_cny=up_cny,
        unit_price_unit_norm=up_unit_norm,
        total_price_cny=tp_cny,
        unit_price_evidence_ref=up_ev,
        total_price_evidence_ref=tp_ev,
    )
    eff_up_unit_raw = up_unit_raw if comp["price_basis"] == "explicit_unit_price" else (
        qty_unit_raw if comp["price_basis"] == "explicit_qty1_item_total" else None
    )

    tax_reg = str(item_dict.get("tax_regime") or "unknown").strip()
    if tax_reg not in ("tax_included", "tax_excluded", "vat_rate_stated", "unknown"):
        tax_reg = "unknown"
    delivery_scope = _text_value(item_dict.get("delivery_scope"))

    return {
        "quote_id": deterministic_quote_id(
            fact_id, fact_version, quote_source, row_ordinal, attachment_sha256,
        ),
        "fact_id": fact_id,
        "fact_version": int(fact_version),
        "snapshot_ref": snapshot_ref,
        "revision_ref": revision_ref,
        "source_id": source_id,
        "notice_type": notice_type,
        "project_id": project_id,
        "cluster_id": cluster_id,
        "lot_key_norm": lot_key_norm,
        "quote_source": quote_source,
        "attachment_sha256": attachment_sha256,
        "attachment_name": attachment_name,
        "parser_version": parser_version,
        "row_ordinal": int(row_ordinal),
        "item_name": item_name,
        "item_name_norm": normalize_item_name(item_name),
        "brand_raw": brand_raw,
        "brand_canonical": brand_canonical,
        "model_raw": model_raw,
        "model_norm": model_norm,
        "spec_raw": spec_raw,
        "manufacturer_name": mfr_name,
        "manufacturer_org_id": mfr_org_id,
        "winner_name": winner_name,
        "winner_org_id": winner_org_id,
        "buyer_name": buyer_name,
        "buyer_org_id": buyer_org_id,
        "region_code": region_code,
        "province_code": (province_code.strip() if isinstance(province_code, str) and province_code.strip() else None)
        or derive_province_code(region_code),
        "categories": list(categories),
        "published_at": published_at,
        "observed_at": observed_at,
        "quantity_value": qty_val,
        "quantity_unit_raw": qty_unit_raw,
        "quantity_unit_norm": qty_unit_norm,
        "unit_price_cny": comp["unit_price_cny"],
        "unit_price_unit_raw": eff_up_unit_raw,
        "unit_price_unit_norm": comp["unit_price_unit_norm"],
        "total_price_cny": tp_cny,
        "tax_regime": tax_reg,
        "delivery_scope": delivery_scope,
        "price_basis": comp["price_basis"],
        "is_comparable_unit_price": bool(comp["is_comparable_unit_price"]),
        "comparability_reason": comp["comparability_reason"],
        "arithmetic_checked": bool(comp["arithmetic_checked"]),
        "arithmetic_consistent": comp["arithmetic_consistent"],
        "is_stage_active": bool(is_stage_active),
        "is_project_active": bool(is_project_active),
        "is_content_dup": bool(is_content_dup),
        "item_evidence_ref": _valid_ev_ref(item_dict.get("name")),
        "brand_evidence_ref": _valid_ev_ref(item_dict.get("brand")),
        "model_evidence_ref": _valid_ev_ref(item_dict.get("model")) or _valid_ev_ref(item_dict.get("spec")),
        "unit_price_evidence_ref": comp["unit_price_evidence_ref"],
        "total_price_evidence_ref": tp_ev,
        "winner_evidence_ref": winner_evidence_ref,
    }


def extract_body_item_quotes(
    fact: dict,
    *,
    source_id: str,
    fact_version: int,
    snapshot_ref: str,
    revision_ref: str,
    cluster_id: str | None = None,
    project_id: str | None = None,
    is_content_dup: bool = False,
    published_at_override: datetime | None = None,
    portal_published_on: object = None,
    first_observed_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Extract independent SKU quote rows from active `award` (`awarded_items`) and `contract` (`contract.items`) facts."""
    nt = str(fact.get("notice_type") or "").strip().lower()
    if nt not in ("award", "contract"):
        return []
    fact_id = str(fact["id"])
    proj_in = fact if fact.get("recorded_at") else {**fact, "recorded_at": fact.get("observed_at")}
    proj = extract_notice_current(
        proj_in,
        source_id=source_id,
        first_observed_at=first_observed_at,
        portal_published_on=portal_published_on,
    )
    pub_at = published_at_override if isinstance(published_at_override, datetime) else proj["published_at"]
    obs_at = proj["observed_at"] or datetime.now(timezone.utc)
    buyer_obj = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    buyer_name = (buyer_obj.get("name_raw") or "").strip() or proj.get("buyer_name")
    buyer_org_id = (buyer_obj.get("org_id") or "").strip() or None
    cats = list(proj.get("categories") or ())
    is_medical = "medical_equipment" in cats or "medical_consumables" in cats
    region_code = proj.get("region_code")
    province_code = proj.get("province_code") or derive_province_code(region_code)

    rows: list[dict[str, Any]] = []
    ordinal = 0

    if nt == "award":
        for lot in fact.get("lots") or ():
            if not isinstance(lot, dict):
                continue
            lk_norm = canonical_lot_key(lot.get("lot_key"))
            for key in ("bid_results", "winners"):
                for br in lot.get(key) or ():
                    if not isinstance(br, dict):
                        continue
                    if br.get("is_winner") is False or br.get("result_kind") == "framework_shortlist":
                        continue
                    if key == "bid_results" and br.get("stage") != "award":
                        continue
                    bidder_obj = br.get("bidder") if isinstance(br.get("bidder"), dict) else {}
                    w_names = _safe_org_names(bidder_obj)
                    w_name = w_names[0] if w_names else None
                    w_org_id = (bidder_obj.get("org_id") or "").strip() or None
                    w_ev = _valid_ev_ref(bidder_obj)
                    for aitem in br.get("awarded_items") or ():
                        if not isinstance(aitem, dict):
                            continue
                        row = build_item_quote_row(
                            fact_id=fact_id,
                            fact_version=fact_version,
                            snapshot_ref=snapshot_ref,
                            revision_ref=revision_ref,
                            source_id=source_id,
                            notice_type="award",
                            project_id=project_id,
                            cluster_id=cluster_id,
                            lot_key_norm=lk_norm,
                            quote_source="body_item",
                            row_ordinal=ordinal,
                            item_dict=aitem,
                            winner_name=w_name,
                            winner_org_id=w_org_id,
                            winner_evidence_ref=w_ev,
                            buyer_name=buyer_name,
                            buyer_org_id=buyer_org_id,
                            region_code=region_code,
                            province_code=province_code,
                            categories=cats,
                            published_at=pub_at,
                            observed_at=obs_at,
                            is_medical=is_medical,
                            is_content_dup=is_content_dup,
                        )
                        if row is not None:
                            rows.append(row)
                            ordinal += 1
    elif nt == "contract" and isinstance(fact.get("contract"), dict):
        ctr = fact["contract"]
        supp_obj = ctr.get("supplier") if isinstance(ctr.get("supplier"), dict) else {}
        s_names = _safe_org_names(supp_obj)
        s_name = s_names[0] if s_names else None
        s_org_id = (supp_obj.get("org_id") or "").strip() or None
        s_ev = _valid_ev_ref(supp_obj)
        lots = [l for l in (fact.get("lots") or ()) if isinstance(l, dict)]
        lk_norm = canonical_lot_key(lots[0].get("lot_key")) if len(lots) == 1 else "1"
        for citem in ctr.get("items") or ():
            if not isinstance(citem, dict):
                continue
            row = build_item_quote_row(
                fact_id=fact_id,
                fact_version=fact_version,
                snapshot_ref=snapshot_ref,
                revision_ref=revision_ref,
                source_id=source_id,
                notice_type="contract",
                project_id=project_id,
                cluster_id=cluster_id,
                lot_key_norm=lk_norm,
                quote_source="contract_item",
                row_ordinal=ordinal,
                item_dict=citem,
                winner_name=s_name,
                winner_org_id=s_org_id,
                winner_evidence_ref=s_ev,
                buyer_name=buyer_name,
                buyer_org_id=buyer_org_id,
                region_code=region_code,
                province_code=province_code,
                categories=cats,
                published_at=pub_at,
                observed_at=obs_at,
                is_medical=is_medical,
                is_content_dup=is_content_dup,
            )
            if row is not None:
                rows.append(row)
                ordinal += 1

    return rows
