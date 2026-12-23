"""采购视图投影：A02 采购结果视图（tendering.bid_result）与 A01 商机视图（tendering.lot_opportunity）。

规则（与 packs/application_domains/tendering/policy/views.yaml 一致，不推断、不伪造）：
  - A02 tendering.bid_result：候选人公示的每名候选人、中标公告中 is_winner 为真且非框架入围的每家中标人；
    amount 只取 price_kind=total 的报价。
  - A01 tendering.lot_opportunity：处于 intent / announced / amended 阶段的未结束标包逐一投影；
    budget 严格区分于 max_price（不拿最高限价替代预算）；多包公告按各包自身标的/期限/品牌/授权独立投影，
    不跨包串污；miaoqia:procurement-subject 主题分类放入 display.subject_categories，不混入
    A01 策略与 SignalRow 使用的 industry CAT-* 编码。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from miaoqia.sdk import canon as _canon

from .project_lots import _LOT_ID_RE
from .notice_projection import (
    MAX_CNY_AMOUNT,
    _LOT1_OR_UNIT_RAW_RE,
    _TOTAL_INVEST_RAW_RE,
    _cny_decimal,
    _collect_brand_mask_orgs,
    _instant_dt,
    _is_inverted_deadline,
    _is_org_brand_keyword,
    _is_suppressed_noise_max_price,
    _mask_org_names,
    _raw_money_text,
    _owner_brands_exact_or_branch,
    _safe_buyer_name,
    _split_brands_safe,
    _text_value,
    derive_fallback_project_stage,
    extract_search_metadata_fields,
    sanitize_published_at,
)

FACT_TYPE = "tendering.bid_result"
EVENT = "tendering.result.published.v1"
LOT_OPPORTUNITY_FACT_TYPE = "tendering.lot_opportunity"
NOTICE_WATCH_FACT_TYPE = "tendering.notice"
DOMAIN = "INF-PROC"

_LIFECYCLE_WATCH_NOTICE_TYPES = frozenset({"contract", "termination", "failure", "acceptance"})

_CAT_CODE_RE = re.compile(r"^CAT-[A-Z0-9-]{1,60}$")
_PP_ID_RE = re.compile(r"^pp_[0-9A-HJKMNP-TV-Z]{26}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_AMOUNT_VAL_RE = re.compile(r"^[0-9]+(?:\.[0-9]{1,2})?$")


def _is_region_6(value: object) -> bool:
    if not isinstance(value, str):
        return False
    s = value.strip()
    return len(s) == 6 and s.isascii() and s.isdigit()

_OPPORTUNITY_NOTICE_MAP: dict[str, tuple[str, str]] = {
    "intent": ("intent", "tendering.notice.published.v1"),
    "plan": ("intent", "tendering.notice.published.v1"),
    "supplier_enrollment": ("intent", "tendering.notice.published.v1"),
    "tender": ("announced", "tendering.notice.published.v1"),
    "prequalification": ("announced", "tendering.notice.published.v1"),
    "inquiry": ("announced", "tendering.notice.published.v1"),
    "consultation": ("announced", "tendering.notice.published.v1"),
    "negotiation": ("announced", "tendering.notice.published.v1"),
    "single_source": ("announced", "tendering.notice.published.v1"),
    "framework": ("announced", "tendering.notice.published.v1"),
    "price_limit": ("announced", "tendering.notice.published.v1"),
    "amendment": ("amended", "tendering.notice.amended.v1"),
    "clarification": ("amended", "tendering.notice.amended.v1"),
}


def _safe_instant_dt(obj: object):
    try:
        return _instant_dt(obj)
    except (ValueError, TypeError):
        return None


def _category_evidence(cat: dict, cat_obj: dict, item: dict) -> dict:
    if isinstance(cat.get("prov"), dict):
        return _evidence_strict(cat.get("prov"))
    raw_conf = cat_obj.get("confidence")
    if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
        conf = min(1.0, max(0.0, float(raw_conf)))
        item_prov = item.get("name", {}).get("prov") if isinstance(item.get("name"), dict) else None
        raw_method = cat_obj.get("method")
        if not (isinstance(raw_method, str) and raw_method.strip()) and isinstance(item_prov, dict):
            raw_method = item_prov.get("method")
        method = raw_method.strip() if isinstance(raw_method, str) and raw_method.strip() else "rule"
        suspect = bool(item_prov.get("suspect", False)) if isinstance(item_prov, dict) else False
        return {"confidence": conf, "method": method, "suspect": suspect}
    return {"confidence": 0.0, "method": "unknown", "suspect": False}


def _evidence(prov: dict | None) -> dict | None:
    if not prov:
        return None
    return {"confidence": prov.get("confidence", 0), "method": prov.get("method", "rule"), "suspect": False}


def _evidence_strict(prov: dict | None) -> dict:
    """Explicit evidence metadata for present A01 fields (never omit key on missing prov)."""
    if not isinstance(prov, dict):
        return {"confidence": 0.0, "method": "unknown", "suspect": False}
    raw_conf = prov.get("confidence", 0.0)
    try:
        conf = float(raw_conf)
    except (TypeError, ValueError):
        conf = 0.0
    conf = min(1.0, max(0.0, conf))
    raw_method = prov.get("method")
    method = str(raw_method).strip() if isinstance(raw_method, str) and raw_method.strip() else "unknown"
    return {"confidence": conf, "method": method, "suspect": bool(prov.get("suspect", False))}


def _org(ref: dict) -> dict:
    out = {"name_raw": ref["name_raw"]}
    for key in ("org_id", "uscc"):
        if key in ref:
            out[key] = ref[key]
    return out


def _truncate_chars(text: str, max_chars: int) -> str:
    cleaned = " ".join(text.split()).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].strip()


def _cny(money: dict) -> int | None:
    value = _cny_decimal(money)
    if value is None:
        return None
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _format_money_display(money: dict | None) -> tuple[str | None, str | None, int | None]:
    if not isinstance(money, dict):
        return None, None, None
    currency = money.get("currency")
    if not isinstance(currency, str) or not _CURRENCY_RE.match(currency.strip()):
        return None, None, None
    currency = currency.strip()
    if currency == "CNY":
        val = _cny_decimal(money)
        if val is None:
            return None, None, None
        cny_int = int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    else:
        raw = money.get("value")
        if not isinstance(raw, str) or not raw.strip():
            return None, None, None
        try:
            val = Decimal(raw.strip())
        except InvalidOperation:
            return None, None, None
        if not val.is_finite() or val < Decimal(0):
            return None, None, None
        cny_int = None

    raw_str = str(money.get("value", "")).strip()
    if _AMOUNT_VAL_RE.match(raw_str):
        val_str = raw_str
    else:
        q = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        val_str = str(q.to_integral_value()) if q == q.to_integral_value() else f"{q:f}".rstrip("0").rstrip(".")
    return val_str, currency, cny_int


def _money_field(money: dict | None) -> dict | None:
    if not isinstance(money, dict):
        return None
    val = money.get("value")
    currency = money.get("currency")
    if not isinstance(val, str) or not val.strip() or not isinstance(currency, str) or not currency.strip():
        return None
    if currency.strip() == "CNY" and _cny_decimal(money) is None:
        return None
    return {"value": val.strip(), "currency": currency.strip()}


def _lot_brands(lot: dict, fact: dict, is_medical: bool) -> list[str]:
    brands: list[str] = []
    seen: set[str] = set()

    def add(b: str) -> None:
        if b and b not in seen and len(brands) < 8:
            seen.add(b)
            brands.append(b)

    org_mask_names = _collect_brand_mask_orgs(fact)
    title_str = _mask_org_names(_text_value(fact.get("title")) or "", org_mask_names)
    if title_str.strip():
        for parent in _canon.extract_brands_from_text(title_str, is_medical=is_medical, strong_only=True):
            add(parent)

    def _harvest_item(item: object) -> None:
        if not isinstance(item, dict):
            return
        brand_val = _text_value(item.get("brand_required")) or _text_value(item.get("brand"))
        mfr_obj = item.get("manufacturer")
        mfr_val = (mfr_obj.get("name_raw") or "").strip() if isinstance(mfr_obj, dict) else ""
        for raw_b in (brand_val, mfr_val):
            if not raw_b:
                continue
            for part in _split_brands_safe(raw_b):
                cls = _canon.classify_brand(part, is_medical=is_medical)
                if cls.tier == "A" and cls.canonical:
                    add(cls.canonical)
                elif cls.tier == "C" or part.strip().endswith(("公司", "厂")):
                    for parent in _canon.extract_brands_from_text(part, is_medical=is_medical, strong_only=False):
                        add(parent)
        iname = _text_value(item.get("name"))
        if iname:
            for parent in _canon.extract_brands_from_text(iname, is_medical=is_medical, strong_only=True):
                add(parent)
        mname = _text_value(item.get("model_required")) or _text_value(item.get("model"))
        if mname:
            for parent in _canon.extract_brands_from_text(mname, is_medical=is_medical, strong_only=True):
                add(parent)

    for item in lot.get("items") or []:
        _harvest_item(item)
    for br in lot.get("bid_results") or []:
        if isinstance(br, dict):
            for aitem in br.get("awarded_items") or []:
                _harvest_item(aitem)
            if br.get("stage") == "award" and br.get("is_winner", True):
                for parent in _owner_brands_exact_or_branch(br.get("bidder"), allow_branch_strip=False):
                    add(parent)
    for win in lot.get("winners") or []:
        if isinstance(win, dict):
            for aitem in win.get("awarded_items") or []:
                _harvest_item(aitem)
            for parent in _owner_brands_exact_or_branch(win.get("bidder"), allow_branch_strip=False):
                add(parent)
    for parent in _owner_brands_exact_or_branch(fact.get("single_source_supplier"), allow_branch_strip=True):
        add(parent)
    if isinstance(fact.get("contract"), dict):
        for parent in _owner_brands_exact_or_branch(fact["contract"].get("supplier"), allow_branch_strip=False):
            add(parent)

    return brands


def _explicit_subject_categories(fact: dict) -> list[str]:
    """Return subject category codes explicitly declared on the fact or mapped from gov catalog codes (no title fallback)."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(code: object) -> None:
        if isinstance(code, str):
            val = code.strip()
            if val and val not in seen:
                seen.add(val)
                out.append(val)

    for sc in fact.get("subject_categories") or ():
        if isinstance(sc, dict) and isinstance(sc.get("category"), dict):
            _add(sc["category"].get("code"))
    for lot in fact.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        item_lists = [lot.get("items") or ()]
        for br in lot.get("bid_results") or ():
            if isinstance(br, dict):
                item_lists.append(br.get("awarded_items") or ())
        for items in item_lists:
            for item in items:
                if not isinstance(item, dict):
                    continue
                for cat in item.get("categories") or ():
                    if isinstance(cat, dict) and cat.get("scheme") == "gov-procurement-catalog":
                        code_val = cat.get("code")
                        if isinstance(code_val, str):
                            _, subj_mapped = _canon.classify_catalog_code(code_val)
                            for sc_mapped in subj_mapped:
                                _add(sc_mapped)
    return out


def bid_result_units(fact: dict, topic_context: dict | None = None) -> list[dict]:
    notice_type = fact.get("notice_type")
    if notice_type not in ("award", "candidate"):
        return []
    search_meta = extract_search_metadata_fields(fact)
    subject_cats = [c for c in (search_meta.get("categories") or []) if isinstance(c, str) and c]
    explicit_subject_cats = _explicit_subject_categories(fact)
    all_results = [r for lot in fact.get("lots", []) for r in lot.get("bid_results", [])]
    topic = (topic_context if notice_type == "award" and len(fact.get("lots", [])) == 1 and len(all_results) == 1
             and all_results[0].get("stage") == "award" and all_results[0].get("is_winner") is True
             and all_results[0].get("result_kind", "contract_award") == "contract_award"
             and not fact.get("ending") and not fact.get("result_details_pending")
             and not any(lot.get("ending") for lot in fact.get("lots", [])) else None)
    units = []
    is_med = "medical_equipment" in subject_cats or "medical_consumables" in subject_cats
    for lot in fact.get("lots", []):
        for result in lot.get("bid_results", []):
            if notice_type == "award":
                if result.get("is_winner") is not True or result.get("result_kind", "contract_award") != "contract_award":
                    continue
            elif result.get("stage") != "candidate":
                continue
            fields: dict = {"result_type": "candidate_published" if notice_type == "candidate" else "awarded",
                            "winner": _org(result["bidder"])}
            evidence = {}
            if (e := _evidence(result["bidder"].get("prov"))) is not None:
                evidence["fact.winner"] = e
            display: dict = {"title": fact.get("title", {}).get("value", ""), "winner_name": result["bidder"]["name_raw"],
                             "lot_key": lot["lot_key"], "notice_type": notice_type}
            for key in ("brands", "search_keywords", "semantic_tags", "candidates"):
                if search_meta.get(key):
                    display[key] = list(search_meta[key])
            if search_meta.get("decision_brief"):
                display["decision_brief"] = search_meta["decision_brief"]
            if "authorization_required" in search_meta and isinstance(search_meta["authorization_required"], bool):
                display["authorization_required"] = search_meta["authorization_required"]
            if isinstance(lot.get("consortium_allowed"), bool):
                fields["consortium_allowed"] = lot["consortium_allowed"]
                display["consortium_allowed"] = lot["consortium_allowed"]
            if search_meta.get("procurement_category") in ("goods", "works", "services"):
                display["procurement_category"] = search_meta["procurement_category"]
            proj_stage = (
                (topic_context.get("project") or {}).get("stage")
                if isinstance(topic_context, dict) and isinstance(topic_context.get("project"), dict)
                else None
            ) or derive_fallback_project_stage(fact)
            if isinstance(proj_stage, str) and proj_stage.strip():
                display["project_stage"] = proj_stage.strip()
            if explicit_subject_cats:
                display["subject_categories"] = list(explicit_subject_cats)
            display_categories: list[str] = []
            if "org_id" in result["bidder"]:
                display["winner_org_id"] = result["bidder"]["org_id"]
            price = result.get("price")
            if price is not None and result.get("price_kind") == "total":
                fields["amount"] = {"value": price["value"], "currency": price["currency"]}
                if (e := _evidence(price.get("prov"))) is not None:
                    evidence["fact.amount"] = e
                val_str, cur_str, cny_int = _format_money_display(price)
                if val_str and cur_str:
                    display.update(amount_value=val_str, amount_currency=cur_str)
                else:
                    display.update(amount_value=price["value"], amount_currency=price["currency"])
                if cny_int is not None:
                    display["amount_cny"] = cny_int
            if "buyer" in fact:
                fields["buyer"] = _org(fact["buyer"])
                display["buyer_name"] = fact["buyer"]["name_raw"]
                if "org_id" in fact["buyer"]:
                    display["buyer_org_id"] = fact["buyer"]["org_id"]
            if "location" in fact:
                fields["location"] = fact["location"]["code"]
                display["location"] = fact["location"]["code"]
            if "project_id" in fact:
                fields["project_id"] = fact["project_id"]
                display["procurement_project_id"] = fact["project_id"]
            if result.get("awarded_items"):
                cleaned_aitems = []
                for ai in result["awarded_items"]:
                    if not isinstance(ai, dict):
                        continue
                    b_raw = _text_value(ai.get("brand"))
                    if "brand" in ai and _canon.is_junk_brand(b_raw, is_medical=is_med):
                        cleaned_aitems.append({k: v for k, v in ai.items() if k != "brand"})
                    else:
                        cleaned_aitems.append(ai)
                if cleaned_aitems:
                    fields["awarded_items"] = cleaned_aitems
            fields["candidates"] = [{"stage": r["stage"], "bidder": _org(r["bidder"]), **({"rank": r["rank"]} if "rank" in r else {})}
                                    for r in lot.get("bid_results", [])]
            org_ids = [o["org_id"] for o in [fact.get("buyer", {}), result["bidder"], *result.get("consortium_members", [])]
                       if o.get("org_id")]
            if org_ids:
                fields["org_ids"] = org_ids
            refs = [{"name": "fact", "id": fact["id"], "version": fact["version"], "domain": DOMAIN}]
            if topic and not lot.get("items") and not result.get("awarded_items"):
                categories = topic["categories"]
                topic_codes = [c["category"]["code"] for c in categories]
                fields["categories"] = topic_codes
                display_categories = list(dict.fromkeys(c for c in topic_codes if isinstance(c, str) and _CAT_CODE_RE.match(c)))
                fields["categories_scope"] = "notice_subject"
                evidence["fact.categories"] = {"confidence": min(c["prov"]["confidence"] for c in categories), "method": "rule", "suspect": False}
                project = topic["project"]
                fields["project_id"] = project["id"]
                display["procurement_project_id"] = project["id"]
                refs.append({"name": "project", "id": project["id"], "version": project["version"], "domain": DOMAIN})
            if display_categories:
                display["categories"] = display_categories
            units.append({
                "key": f"{FACT_TYPE}:{fact['id']}:{result['id']}", "fact_type": FACT_TYPE, "domain": DOMAIN,
                "subject": {"id": fact["id"], "version": fact["version"], "part_id": result["id"]}, "event": EVENT,
                "fields": fields, "items": {}, "item_domains": {}, "item_refs": refs, "evidence": evidence, "display": display,
            })
    return units


def lot_opportunity_units(fact: dict, project_context: dict | None = None) -> list[dict]:
    """A01 招标机会视图投影：未结束标包的商机状态投影，兼顾 A01 CEL 求值与 SavedSearchWatch 过滤。"""
    notice_type = fact.get("notice_type")
    mapped = _OPPORTUNITY_NOTICE_MAP.get(notice_type)
    if mapped is None:
        return []
    stage, event = mapped

    ending = fact.get("ending")
    ended_keys: set[str] = set()
    if ending:
        raw_ended_keys = ending.get("lot_keys") if isinstance(ending, dict) else None
        if isinstance(raw_ended_keys, list) and raw_ended_keys:
            ended_keys = {str(k).strip() for k in raw_ended_keys if k is not None and str(k).strip()}
        else:
            return []

    all_lots = [lot for lot in (fact.get("lots") or []) if isinstance(lot, dict)]
    if not all_lots:
        return []
    single_lot = len(all_lots) == 1

    search_meta = extract_search_metadata_fields(fact)
    subject_cats = [c for c in (search_meta.get("categories") or []) if isinstance(c, str) and c]
    is_medical = "medical_equipment" in subject_cats or "medical_consumables" in subject_cats

    published_at_raw = _safe_instant_dt(fact.get("published_at"))
    observed_at_raw = _safe_instant_dt(fact.get("observed_at"))
    published_at = sanitize_published_at(published_at_raw, observed_at_raw)

    notice_title = (_text_value(fact.get("title")) or "").strip()
    project_id = None
    if isinstance(project_context, dict) and isinstance(project_context.get("id"), str) and _PP_ID_RE.match(project_context["id"]):
        project_id = project_context["id"]
    elif isinstance(fact.get("project_id"), str) and _PP_ID_RE.match(fact["project_id"]):
        project_id = fact["project_id"]

    seen_lot_keys: dict[str, int] = {}
    units: list[dict] = []
    for idx, lot in enumerate(all_lots):
        if lot.get("ending"):
            continue
        raw_key = str(lot.get("lot_key") or "1").strip() or "1"
        if raw_key in ended_keys:
            continue

        occ = seen_lot_keys.get(raw_key, 0)
        seen_lot_keys[raw_key] = occ + 1
        disambig_key = raw_key if occ == 0 else f"{raw_key}#{idx}"

        raw_lot_id = lot.get("lot_id")
        lot_id = raw_lot_id if isinstance(raw_lot_id, str) and _LOT_ID_RE.match(raw_lot_id) else None
        subject = {"id": fact["id"], "version": fact["version"], **({"part_id": lot_id} if lot_id else {})}
        unit_key = f"{LOT_OPPORTUNITY_FACT_TYPE}:{fact['id']}:{lot_id or ('lot:' + disambig_key)}"

        fields: dict = {"stage": stage}
        if notice_title:
            fields["title"] = notice_title
        method = fact.get("method")
        if isinstance(method, str) and method.strip():
            fields["method"] = method.strip()
        loc_code = (fact.get("location") or {}).get("code") if isinstance(fact.get("location"), dict) else None
        if _is_region_6(loc_code):
            loc_code = loc_code.strip()
            fields["location"] = loc_code
        else:
            loc_code = None
        if project_id:
            fields["project_id"] = project_id
        if lot_id:
            fields["lot_id"] = lot_id

        evidence: dict = {}

        if isinstance(fact.get("buyer"), dict) and isinstance(fact["buyer"].get("name_raw"), str):
            fields["buyer"] = _org(fact["buyer"])
        if isinstance(fact.get("single_source_supplier"), dict) and isinstance(fact["single_source_supplier"].get("name_raw"), str):
            fields["single_source_supplier"] = _org(fact["single_source_supplier"])

        org_ids = list(dict.fromkeys(
            o["org_id"] for o in (fact.get("buyer") or {}, fact.get("agency") or {}, fact.get("single_source_supplier") or {})
            if isinstance(o, dict) and isinstance(o.get("org_id"), str) and o["org_id"]
        ))
        if org_ids:
            fields["org_ids"] = org_ids

        if isinstance(lot.get("consortium_allowed"), bool):
            fields["consortium_allowed"] = lot["consortium_allowed"]

        # Money: strictly separate fields.budget from fields.max_price (never substitute max_price into budget).
        raw_budget = lot.get("budget")
        if raw_budget is None and single_lot:
            raw_budget = fact.get("budget")
        budget_field = _money_field(raw_budget)
        b_dec = _cny_decimal(raw_budget, allow_multi_lot=True) if (budget_field and budget_field["currency"] == "CNY") else None
        if budget_field is not None and budget_field["currency"] == "CNY" and (b_dec is None or b_dec < Decimal("1000")):
            budget_field = None
            b_dec = None
        if budget_field is not None:
            fields["budget"] = budget_field
            evidence["fact.budget"] = _evidence_strict(raw_budget.get("prov") if isinstance(raw_budget, dict) else None)

        raw_max_price = lot.get("max_price")
        if raw_max_price is None and single_lot:
            raw_max_price = fact.get("max_price")
        max_price_field = _money_field(raw_max_price)
        m_dec = _cny_decimal(raw_max_price, allow_multi_lot=True) if (max_price_field and max_price_field["currency"] == "CNY") else None
        if max_price_field is not None:
            if _is_suppressed_noise_max_price(m_dec, b_dec):
                max_price_field = None
                m_dec = None
            else:
                fields["max_price"] = max_price_field

        # Bid submission deadline: latest valid non-inverted deadline on this lot.
        best_ddl_dt = None
        best_ddl_obj = None
        for ddl in lot.get("deadlines") or []:
            if not isinstance(ddl, dict) or ddl.get("type") != "bid_submission":
                continue
            at_obj = ddl.get("at")
            at_dt = _safe_instant_dt(at_obj)
            if at_dt is None or at_dt.tzinfo is None or _is_inverted_deadline(at_dt, published_at):
                continue
            if best_ddl_dt is None or at_dt > best_ddl_dt:
                best_ddl_dt = at_dt
                best_ddl_obj = at_obj
        if isinstance(best_ddl_obj, dict) and isinstance(best_ddl_obj.get("value"), str):
            fields["bid_deadline"] = best_ddl_obj["value"].strip()
            evidence["fact.bid_deadline"] = _evidence_strict(best_ddl_obj.get("prov"))

        # Items (preserving brand_required: {value: ...} shape expected by features.yaml; omitting junk brands) & industry categories.
        projected_items: list[dict] = []
        industry_cats: list[dict] = []
        seen_cat_pairs: set[tuple[str, str]] = set()
        display_cat_codes: list[str] = []
        seen_disp_cats: set[str] = set()
        cat_confs: list[float] = []
        cat_methods: list[str] = []
        cat_suspects: list[bool] = []
        for item in lot.get("items") or []:
            if not isinstance(item, dict):
                continue
            p_item: dict = {}
            if isinstance(item.get("name"), dict) and isinstance(item["name"].get("value"), str):
                p_item["name"] = {"value": item["name"]["value"]}
            raw_brand = _text_value(item.get("brand_required"))
            if raw_brand and not _canon.is_junk_brand(raw_brand, is_medical=is_medical):
                p_item["brand_required"] = {"value": _canon.normalize_brand(raw_brand, is_medical=is_medical) or raw_brand}
            if isinstance(item.get("model_required"), dict) and isinstance(item["model_required"].get("value"), str):
                cleaned_m = _canon.clean_model_surface(item["model_required"]["value"])
                if cleaned_m:
                    p_item["model_required"] = {"value": cleaned_m}
            if isinstance(item.get("spec"), dict) and isinstance(item["spec"].get("value"), str):
                p_item["spec"] = {"value": item["spec"]["value"]}
            if p_item:
                projected_items.append(p_item)

            for cat in item.get("categories") or []:
                if not isinstance(cat, dict):
                    continue
                cat_obj = cat.get("category") if isinstance(cat.get("category"), dict) else cat
                scheme = cat_obj.get("scheme")
                code = cat_obj.get("code")
                if not isinstance(scheme, str) or not scheme.startswith("industry:") or not isinstance(code, str) or not code.strip():
                    continue
                code = code.strip()
                if (scheme, code) not in seen_cat_pairs:
                    seen_cat_pairs.add((scheme, code))
                    industry_cats.append({"scheme": scheme, "code": code})
                    if _CAT_CODE_RE.match(code) and code not in seen_disp_cats:
                        seen_disp_cats.add(code)
                        display_cat_codes.append(code)
                    ev = _category_evidence(cat, cat_obj, item)
                    cat_confs.append(ev["confidence"])
                    cat_methods.append(ev["method"])
                    cat_suspects.append(bool(ev["suspect"]))

        if projected_items:
            fields["items"] = projected_items
        # Never emit empty [] into fields.categories; omit when absent so CEL evaluates to unknown -> review.
        if industry_cats:
            fields["categories"] = industry_cats
            eff_method = "model" if "model" in cat_methods else ("unknown" if "unknown" in cat_methods else "rule")
            evidence["fact.categories"] = {
                "confidence": min(cat_confs),
                "method": eff_method,
                "suspect": any(cat_suspects),
            }

        # Requirements: omit unmapped code or grade_required so qualification_gap stays unknown per views.yaml:11-14.
        projected_reqs: list[dict] = []
        for req in lot.get("requirements") or []:
            if not isinstance(req, dict):
                continue
            r_kind = req.get("kind")
            r_text = _text_value(req.get("text"))
            if not isinstance(r_kind, str) or not r_text:
                continue
            p_req: dict = {"kind": r_kind, "text": r_text}
            if req.get("code") and not req.get("grade_required") and isinstance(req["code"], str):
                p_req["code"] = req["code"].strip()
            projected_reqs.append(p_req)
        if projected_reqs:
            fields["requirements"] = projected_reqs

        # Display metadata (bounded lengths per detection/openapi.yaml, zero cross-lot bleed).
        disp_title = notice_title or fact["id"]
        if not single_lot:
            lot_label = (_text_value(lot.get("name")) or _text_value(lot.get("lot_name")) or "").strip() or raw_key
            disp_title = f"{disp_title}（{lot_label}）"
        disp_title = _truncate_chars(disp_title, 500)

        display: dict = {
            "title": disp_title,
            "lot_key": raw_key,
            "notice_type": notice_type,
            "stage": stage,
            "project_stage": (
                project_context.get("stage").strip()
                if isinstance(project_context, dict) and isinstance(project_context.get("stage"), str) and project_context.get("stage").strip()
                else stage
            ),
        }
        proc_cat = lot.get("procurement_category") if lot.get("procurement_category") in ("goods", "works", "services") else search_meta.get("procurement_category")
        if proc_cat in ("goods", "works", "services"):
            display["procurement_category"] = proc_cat
        if "method" in fields:
            display["method"] = fields["method"]
        if "bid_deadline" in fields:
            display["deadline_at"] = fields["bid_deadline"]
        if loc_code:
            display["location"] = loc_code
        if project_id:
            display["procurement_project_id"] = project_id

        safe_buyer = _safe_buyer_name(fact.get("buyer"))
        if safe_buyer:
            display["buyer_name"] = _truncate_chars(safe_buyer, 200)
        if isinstance(fact.get("buyer"), dict) and isinstance(fact["buyer"].get("org_id"), str) and fact["buyer"]["org_id"]:
            display["buyer_org_id"] = fact["buyer"]["org_id"]

        # Display amount: budget first, then max_price via shared SDK NoticeAmountSlotPolicy (without mutating fields.budget).
        from miaoqia.sdk.canon.amount_policy import should_prefer_max_price as _sdk_should_prefer_max_price

        prefer_max_price = (
            not _LOT1_OR_UNIT_RAW_RE.search(_raw_money_text(raw_max_price))
            and _sdk_should_prefer_max_price(
                b_dec,
                m_dec,
                budget_raw=_raw_money_text(raw_budget),
                mp_raw=_raw_money_text(raw_max_price),
                norm_proc_cat=proc_cat,
                total_lots=1 if single_lot else 2,
                max_price_is_full_project=single_lot or fact.get("max_price") is not None,
            )
        )
        disp_money = raw_max_price if prefer_max_price else (
            raw_budget if budget_field is not None else (raw_max_price if max_price_field is not None else None)
        )
        if disp_money is not None:
            val_str, cur_str, cny_int = _format_money_display(disp_money)
            if val_str and cur_str:
                display["amount_value"] = val_str
                display["amount_currency"] = cur_str
            if cny_int is not None:
                display["amount_cny"] = cny_int

        if display_cat_codes:
            display["categories"] = display_cat_codes
        if subject_cats:
            display["subject_categories"] = list(subject_cats)

        lot_brands = _lot_brands(lot, fact, is_medical)
        if lot_brands:
            display["brands"] = lot_brands
        if isinstance(lot.get("authorization_required"), bool):
            display["authorization_required"] = lot["authorization_required"]
        if isinstance(lot.get("consortium_allowed"), bool):
            display["consortium_allowed"] = lot["consortium_allowed"]
        for key in ("search_keywords", "semantic_tags"):
            if search_meta.get(key):
                display[key] = list(search_meta[key])
        if search_meta.get("decision_brief"):
            display["decision_brief"] = search_meta["decision_brief"]

        refs = [{"name": "fact", "id": fact["id"], "version": fact["version"], "domain": DOMAIN}]
        if isinstance(project_context, dict) and project_context.get("id") and project_context.get("version"):
            refs.append({"name": "project", "id": project_context["id"], "version": project_context["version"], "domain": DOMAIN})

        units.append({
            "key": unit_key,
            "fact_type": LOT_OPPORTUNITY_FACT_TYPE,
            "domain": DOMAIN,
            "subject": subject,
            "event": event,
            "fields": fields,
            "items": {},
            "item_domains": {},
            "item_refs": refs,
            "evidence": evidence,
            "display": display,
        })
    return units


def _lifecycle_stage(fact: dict) -> str:
    nt = fact.get("notice_type")
    if nt == "acceptance":
        acc = fact.get("acceptance")
        res = acc.get("result") if isinstance(acc, dict) else None
        if res == "failed":
            return "acceptance_failed"
        if res == "partial":
            return "partially_accepted"
        return "accepted"
    return {"contract": "contracted", "termination": "terminated", "failure": "failed"}.get(nt, "")


def _project_items_and_categories(
    raw_items: list[dict],
    *,
    is_medical: bool = False,
) -> tuple[list[dict], list[dict], list[str]]:
    projected_items: list[dict] = []
    industry_cats: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    display_cats: list[str] = []
    seen_disp: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        p_item: dict = {}
        if isinstance(item.get("name"), dict) and isinstance(item["name"].get("value"), str):
            p_item["name"] = {"value": item["name"]["value"]}
        raw_brand = _text_value(item.get("brand_required")) or _text_value(item.get("brand"))
        if raw_brand and not _canon.is_junk_brand(raw_brand, is_medical=is_medical):
            p_item["brand_required"] = {"value": raw_brand}
        if p_item:
            projected_items.append(p_item)
        for cat in item.get("categories") or []:
            if not isinstance(cat, dict):
                continue
            cat_obj = cat.get("category") if isinstance(cat.get("category"), dict) else cat
            scheme = cat_obj.get("scheme")
            code = cat_obj.get("code")
            if not isinstance(scheme, str) or not scheme.startswith("industry:") or not isinstance(code, str) or not code.strip():
                continue
            code = code.strip()
            if (scheme, code) not in seen_pairs:
                seen_pairs.add((scheme, code))
                industry_cats.append({"scheme": scheme, "code": code})
                if _CAT_CODE_RE.match(code) and code not in seen_disp:
                    seen_disp.add(code)
                    display_cats.append(code)
    return projected_items, industry_cats, display_cats


def notice_watch_units(fact: dict, project_context: dict | None = None) -> list[dict]:
    """SavedSearchWatch 轻量生命周期投影：覆盖 contract / termination / failure / acceptance 公告（不触发 A01/A02）。"""
    notice_type = fact.get("notice_type")
    if notice_type not in _LIFECYCLE_WATCH_NOTICE_TYPES:
        return []
    stage = _lifecycle_stage(fact)
    search_meta = extract_search_metadata_fields(fact)
    subject_cats = [c for c in (search_meta.get("categories") or []) if isinstance(c, str) and c]
    is_medical = "medical_equipment" in subject_cats or "medical_consumables" in subject_cats

    project_id = None
    if isinstance(project_context, dict) and isinstance(project_context.get("id"), str) and _PP_ID_RE.match(project_context["id"]):
        project_id = project_context["id"]
    elif isinstance(fact.get("project_id"), str) and _PP_ID_RE.match(fact["project_id"]):
        project_id = fact["project_id"]

    loc_code = (fact.get("location") or {}).get("code") if isinstance(fact.get("location"), dict) else None
    loc_code = loc_code.strip() if _is_region_6(loc_code) else None
    notice_title = (_text_value(fact.get("title")) or "").strip()

    fields: dict = {"notice_type": notice_type, "stage": stage}
    if notice_title:
        fields["title"] = notice_title
    if isinstance(fact.get("method"), str) and fact["method"].strip():
        fields["method"] = fact["method"].strip()
    if loc_code:
        fields["location"] = loc_code
    if project_id:
        fields["project_id"] = project_id
    if isinstance(fact.get("buyer"), dict) and isinstance(fact["buyer"].get("name_raw"), str):
        fields["buyer"] = _org(fact["buyer"])

    display: dict = {
        "title": _truncate_chars(notice_title or fact["id"], 500),
        "lot_key": "notice",
        "notice_type": notice_type,
        "stage": stage,
        "project_stage": (
            project_context.get("stage").strip()
            if isinstance(project_context, dict) and isinstance(project_context.get("stage"), str) and project_context.get("stage").strip()
            else stage
        ),
    }
    if search_meta.get("procurement_category") in ("goods", "works", "services"):
        display["procurement_category"] = search_meta["procurement_category"]
    if loc_code:
        display["location"] = loc_code
    if project_id:
        display["procurement_project_id"] = project_id
    safe_buyer = _safe_buyer_name(fact.get("buyer"))
    if safe_buyer:
        display["buyer_name"] = _truncate_chars(safe_buyer, 200)
    if isinstance(fact.get("buyer"), dict) and isinstance(fact["buyer"].get("org_id"), str) and fact["buyer"]["org_id"]:
        display["buyer_org_id"] = fact["buyer"]["org_id"]

    raw_items: list[dict] = []
    for lot in fact.get("lots") or []:
        if isinstance(lot, dict):
            raw_items.extend(it for it in (lot.get("items") or []) if isinstance(it, dict))

    summary_text = ""
    if notice_type == "contract" and isinstance(fact.get("contract"), dict):
        contract = fact["contract"]
        if isinstance(contract.get("supplier"), dict) and isinstance(contract["supplier"].get("name_raw"), str):
            supplier = _org(contract["supplier"])
            fields["winner"] = supplier
            display["winner_name"] = supplier["name_raw"]
            if supplier.get("org_id"):
                display["winner_org_id"] = supplier["org_id"]
        if contract.get("amount_kind") not in ("ceiling", "estimated"):
            raw_amt = contract.get("amount")
            amt_field = _money_field(raw_amt)
            if amt_field is not None:
                fields["amount"] = amt_field
                val_str, cur_str, cny_int = _format_money_display(raw_amt)
                if val_str and cur_str:
                    display["amount_value"] = val_str
                    display["amount_currency"] = cur_str
                if cny_int is not None:
                    display["amount_cny"] = cny_int
        for citem in contract.get("items") or []:
            if isinstance(citem, dict):
                raw_items.append(citem)
    elif notice_type in ("termination", "failure") and isinstance(fact.get("ending"), dict):
        summary_text = (_text_value(fact["ending"].get("reason")) or "").strip()
    elif notice_type == "acceptance" and isinstance(fact.get("acceptance"), dict):
        acc = fact["acceptance"]
        summary_text = (_text_value(acc.get("scope")) or "").strip()
        if isinstance(acc.get("result"), str) and acc["result"].strip():
            fields["acceptance_result"] = acc["result"].strip()

    if summary_text:
        fields["summary"] = summary_text

    projected_items, industry_cats, display_cats = _project_items_and_categories(raw_items, is_medical=is_medical)
    if projected_items:
        fields["items"] = projected_items
    if industry_cats:
        fields["categories"] = industry_cats
    if display_cats:
        display["categories"] = display_cats
    if subject_cats:
        display["subject_categories"] = list(subject_cats)

    brands = _lot_brands({"items": raw_items}, fact, is_medical)
    if brands:
        display["brands"] = brands
    for key in ("search_keywords", "semantic_tags"):
        if search_meta.get(key):
            display[key] = list(search_meta[key])
    lot_ca = next(
        (
            lot["consortium_allowed"]
            for lot in (fact.get("lots") or ())
            if isinstance(lot, dict) and isinstance(lot.get("consortium_allowed"), bool)
        ),
        None,
    )
    if lot_ca is not None:
        fields["consortium_allowed"] = lot_ca
        display["consortium_allowed"] = lot_ca
    if search_meta.get("decision_brief"):
        display["decision_brief"] = search_meta["decision_brief"]
    elif summary_text:
        display["decision_brief"] = _truncate_chars(summary_text, 500)

    refs = [{"name": "fact", "id": fact["id"], "version": fact["version"], "domain": DOMAIN}]
    if isinstance(project_context, dict) and project_context.get("id") and project_context.get("version"):
        refs.append({"name": "project", "id": project_context["id"], "version": project_context["version"], "domain": DOMAIN})

    return [{
        "key": f"{NOTICE_WATCH_FACT_TYPE}:{fact['id']}:notice",
        "fact_type": NOTICE_WATCH_FACT_TYPE,
        "domain": DOMAIN,
        "subject": {"id": fact["id"], "version": fact["version"]},
        "event": "tendering.notice.published.v1",
        "fields": fields,
        "items": {},
        "item_domains": {},
        "item_refs": refs,
        "evidence": {},
        "display": display,
    }]


def fact_units(fact: dict, *, topic_context: dict | None = None, project_context: dict | None = None) -> list[dict]:
    """Dispatch validated notice fact to A02 bid_result, A01 lot_opportunity, or lifecycle watch units."""
    notice_type = fact.get("notice_type")
    if notice_type in ("award", "candidate"):
        return bid_result_units(fact, topic_context)
    if notice_type in _OPPORTUNITY_NOTICE_MAP:
        return lot_opportunity_units(fact, project_context)
    if notice_type in _LIFECYCLE_WATCH_NOTICE_TYPES:
        return notice_watch_units(fact, project_context)
    return []
