"""Pure domain extraction and cluster supersession for normalized dom_award_lines rows.

Zero SQLAlchemy, psycopg, or kernel imports (import-linter R5 safe).
"""
from __future__ import annotations

from collections.abc import Set as AbstractSet
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
import hashlib
import re

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.canon.orgs import _USCC_KEY_RE as _USCC_RE
from miaoqia.sdk.fingerprint import extract_explicit_lot_key

from .bidder_merge import BidderMergePolicy
from .clustering import _FRAMEWORK_SHORTLIST_RE, _norm_lot_name
from .lifecycle import (
    MIN_VALID_PUBLISHED_AT,
    REBID_TITLE_RE,
    RESULT_AMEND_TITLE_RE,
    _FIRST_ROUND_TITLE_RE,
    is_award_amendment as _lc_is_award_amendment,
    is_higher_rebid_round,
)
from .notice_projection import (
    MAX_CNY_AMOUNT,
    _bid_entry_total_cny,
    _cny_decimal,
    _derive_max_price_cny,
    _extract_items_brands,
    _instant_dt,
    _is_budget_mismatch_tiny_amount,
    _is_implausible_small_facility_amount,
    _is_implausible_tiny_unit_rate,
    _owner_brands_exact_or_branch,
    _positive_decimal,
    _safe_org_names,
    _text_value,
    _works_bid_floor,
    derive_fallback_project_stage,
    extract_brand_entries,
    extract_fact_amounts_cny,
    extract_notice_current,
)
from .project_lots import LotKeyCanonicalizer
from .project_ledger_reducer import is_award_amendment

_CROCKFORD32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
EV_ID_RE = re.compile(r"^ev_[0-9A-HJKMNP-TV-Z]{26}$")
_HEADER_OR_EXPERT_NOISE_RE = re.compile(
    r"^(?:(?:评标|评审)?专家\s*\d+|招标人代表\s*\d+|综合评估得分|综合评标得分|职务|岗位|姓名|投标人名称|中标人名称|中标候选人名称)$"
)
_MAINTENANCE_SVC_RE = re.compile(r"维保|维修保养|维护保养|保修服务|运维服务")
_EXPLICIT_LOT1_NAME_RE = re.compile(
    r"(?:^|[\s(\[（【\-—_:：])(?:第?\s*0*[1一Ⅰ]\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)|(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)\s*0*[1一ⅠA](?![0-9A-Za-z]))"
)
_HYPHEN_LOT_KEY_RE = re.compile(
    r"(?:[A-Za-z]{1,12}[-_])0*([1-9]\d{0,2})\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项)"
)
_ALNUM_LOT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_-]*\d+[A-Z0-9_-]*$")

_TENDER_STAGE_NOTICE_TYPES = frozenset({
    "tender",
    "prequalification",
    "intent",
    "plan",
    "inquiry",
    "consultation",
    "negotiation",
    "single_source",
    "price_limit",
    "framework",
})


def canonical_lot_key(raw_key: object) -> str:
    """Normalize lot identifiers across stages and sources (delegated to LotKeyCanonicalizer SSOT)."""
    return LotKeyCanonicalizer.canonical_lot_key(raw_key)


def award_line_id_for(
    fact_id: str,
    lot_key_norm: str,
    br_idx: int,
    member_idx: int,
    item_idx: int,
    *,
    lot_idx: int = 0,
) -> str:
    """Derive deterministic 'awl_' ULID-shaped primary key for a notice line."""
    key = (
        f"miaoqia:award_line:v1:{fact_id}:{lot_key_norm}:{lot_idx}:{br_idx}:{member_idx}:{item_idx}"
        if lot_idx
        else f"miaoqia:award_line:v1:{fact_id}:{lot_key_norm}:{br_idx}:{member_idx}:{item_idx}"
    )
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return "awl_" + "".join(_CROCKFORD32[b & 31] for b in digest[:26])


def award_brand_line_id_for(fact_id: str, lot_key_norm: str, brand: str) -> str:
    """Derive deterministic 'abl_' ULID-shaped primary key for a lot-brand attribution row."""
    key = f"miaoqia:award_brand_line:v1:{fact_id}:{lot_key_norm}:{brand}"
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return "abl_" + "".join(_CROCKFORD32[b & 31] for b in digest[:26])


def _is_explicit_lot1_name(lot_name: object) -> bool:
    if not isinstance(lot_name, str) or not lot_name.strip():
        return False
    return bool(_EXPLICIT_LOT1_NAME_RE.search(_canon.to_halfwidth_ascii(lot_name.strip())))


def stage_for_notice_type(notice_type: str | None) -> tuple[str, int]:
    """Map notice_type into canonical dom_award_lines (stage, stage_rank)."""
    nt = (notice_type or "").strip().lower()
    if nt == "contract":
        return ("contract", 3)
    if nt == "award":
        return ("award", 2)
    if nt == "candidate":
        return ("candidate", 1)
    if nt in _TENDER_STAGE_NOTICE_TYPES:
        return ("tender", 0)
    return ("other", -1)


def _valid_ev_ref(raw: object) -> str | None:
    if isinstance(raw, dict):
        prov = raw.get("prov")
        if isinstance(prov, dict):
            raw = prov.get("evidence_ref")
        else:
            raw = raw.get("evidence_ref")
    if isinstance(raw, str) and EV_ID_RE.fullmatch(raw.strip()):
        return raw.strip()
    return None


def _clean_uscc(raw: object) -> str | None:
    if isinstance(raw, str):
        u = raw.strip().upper()
        if _USCC_RE.fullmatch(u):
            return u
    return None


def _safe_org_id(name_clean: str | None, uscc: str | None) -> str | None:
    pkey = _canon.org_profile_key(name_clean, uscc)
    if pkey is None:
        return None
    return _canon.public_org_id_for(pkey)


def _region_hierarchy(region_code: str | None) -> tuple[str | None, str | None, str | None]:
    if not isinstance(region_code, str) or len(region_code) != 6 or not region_code.isdigit():
        return None, None, None
    prov = region_code[:2] + "0000"
    city = (region_code[:4] + "00") if region_code[2:4] != "00" else None
    return region_code, prov, city


def _split_dec(total: Decimal, count: int) -> list[Decimal]:
    """Split Decimal into count pieces summing exact to total (lead element absorbs remainder)."""
    if count <= 1:
        return [total.quantize(Decimal("0.01"))]
    base = (total / Decimal(count)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    rem = total.quantize(Decimal("0.01")) - base * Decimal(count)
    return [base + rem, *(base for _ in range(count - 1))]


def _extract_member_list(org_obj: object, *, include_invalid: bool = False) -> list[tuple[str, str | None, str | None]]:
    """Return [(clean_name, uscc, ev_ref)] for an org dict."""
    if not isinstance(org_obj, dict):
        return []
    raw_name = org_obj.get("name_raw")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return []
    ev_ref = _valid_ev_ref(org_obj)
    parts = _canon.split_consortium_orgs(raw_name)
    raw_uscc = _clean_uscc(org_obj.get("uscc"))
    single_uscc = raw_uscc if len(parts) == 1 else None
    out: list[tuple[str, str | None, str | None]] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = _canon.clean_org_name(part)
        if (
            not cleaned
            or _canon.is_junk_org(cleaned)
            or _canon.is_bare_generic_org_suffix(cleaned)
            or _HEADER_OR_EXPERT_NOISE_RE.match(cleaned)
        ):
            if not include_invalid:
                continue
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append((cleaned, single_uscc, ev_ref))
    return out


def _collect_br_members(br: dict) -> list[tuple[str, str | None, str | None, bool]]:
    """Return [(clean_name, uscc, ev_ref, is_lead)] for a bid_result entry."""
    bidder = br.get("bidder") if isinstance(br.get("bidder"), dict) else None
    raw_members = [m for m in (br.get("consortium_members") or ()) if isinstance(m, dict)]

    member_tuples: list[tuple[str, str | None, str | None]] = []
    seen_names: set[str] = set()
    for m_obj in raw_members:
        for nm, us, ev in _extract_member_list(m_obj):
            if nm not in seen_names:
                seen_names.add(nm)
                member_tuples.append((nm, us, ev))

    skip_bidder_wrapper = False
    if bidder is not None and member_tuples:
        raw_b = bidder.get("name_raw")
        if isinstance(raw_b, str):
            rb = raw_b.strip()
            if (
                "联合体" in rb
                or len(_canon.split_consortium_orgs(rb)) > 1
                or any(rb != mn and mn in rb for mn, _, _ in member_tuples)
            ):
                skip_bidder_wrapper = True

    out: list[tuple[str, str | None, str | None, bool]] = []
    used: set[str] = set()
    if bidder is not None and not skip_bidder_wrapper:
        for idx, (nm, us, ev) in enumerate(_extract_member_list(bidder)):
            if nm not in used:
                used.add(nm)
                out.append((nm, us, ev, idx == 0 and len(out) == 0))
    for nm, us, ev in member_tuples:
        if nm not in used:
            used.add(nm)
            out.append((nm, us, ev, len(out) == 0))
    return out


def _explicit_item_price_cny(item: dict) -> tuple[Decimal | None, str | None]:
    tp = _cny_decimal(item.get("total_price"), allow_multi_lot=True)
    if tp is not None and tp > Decimal(0):
        return tp, _valid_ev_ref(item.get("total_price"))
    up = _cny_decimal(item.get("unit_price"), allow_multi_lot=True)
    qty = _positive_decimal(item.get("quantity"))
    if up is not None and qty is not None:
        tot = (up * qty).quantize(Decimal("0.01"))
        if tot > Decimal(0) and tot <= MAX_CNY_AMOUNT:
            ev = _valid_ev_ref(item.get("unit_price")) or _valid_ev_ref(item.get("quantity"))
            return tot, ev
    return None, None


def _item_brand_ev(item: dict, *, is_awarded: bool) -> str | None:
    bkey = "brand" if is_awarded else "brand_required"
    mkey = "model" if is_awarded else "model_required"
    for candidate in (item.get(bkey), item.get("manufacturer"), item.get("name"), item.get(mkey)):
        ev = _valid_ev_ref(candidate)
        if ev:
            return ev
    return None


def _single_hyphen_lot_key(text_val: str | None) -> str | None:
    if not isinstance(text_val, str) or not text_val:
        return None
    matches = _HYPHEN_LOT_KEY_RE.findall(text_val)
    uniq = sorted(set(matches))
    if len(uniq) == 1:
        return uniq[0]
    return None


def _effective_lot_key_for_notice(raw_lot_key: object, *, total_lots: int, title: str, project_code: str | None, lot_name: str | None) -> str:
    ckey = canonical_lot_key(raw_lot_key)
    if ckey != "1":
        return ckey
    if total_lots <= 1:
        exp = extract_explicit_lot_key(title, project_code, lot_name)
        if exp and not exp.startswith("phase:"):
            norm_exp = canonical_lot_key(exp)
            if norm_exp:
                return norm_exp
        hyphen_exp = _single_hyphen_lot_key(lot_name) or _single_hyphen_lot_key(title)
        if hyphen_exp:
            norm_h = canonical_lot_key(hyphen_exp)
            if norm_h:
                return norm_h
    return "1"


def extract_award_lines(
    fact: dict,
    *,
    source_id: str,
    cluster_id: str,
    project_id: str | None = None,
    project_stage: str | None = None,
    is_content_dup: bool = False,
    portal_published_on: object = None,
    first_observed_at: datetime | None = None,
    published_at_override: datetime | None = None,
) -> list[dict]:
    """Extract normalized dom_award_lines rows from one validated INF-PROC tendering.notice fact."""
    proj = extract_notice_current(
        fact,
        source_id=source_id,
        portal_published_on=portal_published_on,
        first_observed_at=first_observed_at,
    )
    fact_id = str(fact["id"])
    fact_version = int(fact["version"])
    notice_type = str(fact.get("notice_type") or "tender")
    stage, stage_rank = stage_for_notice_type(notice_type)
    raw_title = str((fact.get("title") or {}).get("value") or "") if isinstance(fact.get("title"), dict) else ""
    if notice_type in ("award", "contract") and _canon.is_non_award_rejection_title(raw_title):
        stage, stage_rank = ("other", -1)
    elif notice_type == "award" and re.search(r"流标|废标", raw_title) and not any(
        isinstance(br, dict) and (br.get("is_winner") is True or (br.get("stage") == "award" and br.get("is_winner") is not False))
        for lot in (fact.get("lots") or ())
        if isinstance(lot, dict)
        for br in (lot.get("bid_results") or ())
    ):
        stage, stage_rank = ("other", -1)
    elif notice_type == "amendment":
        amd_obj = fact.get("amendment") if isinstance(fact.get("amendment"), dict) else None
        if _lc_is_award_amendment(fact, title=raw_title) or is_award_amendment(raw_title, amd_obj.get("amended_stage") if amd_obj is not None else None):
            stage, stage_rank = stage_for_notice_type("award")
        elif any(
            isinstance(br, dict) and br.get("stage") == "candidate"
            for lot in (fact.get("lots") or ())
            if isinstance(lot, dict)
            for br in (lot.get("bid_results") or ())
        ):
            stage, stage_rank = stage_for_notice_type("candidate")
    title = str(proj.get("title") or "")
    project_code = proj.get("project_code")
    region_code, province_code, city_code = _region_hierarchy(proj.get("region_code"))
    pub_at = published_at_override if isinstance(published_at_override, datetime) else proj["published_at"]
    obs_at = proj["observed_at"]
    budget_cny = proj.get("budget_cny")
    max_price_cny = _derive_max_price_cny(fact)
    lots = [l for l in (fact.get("lots") or ()) if isinstance(l, dict)]
    if len(lots) == 1:
        _lb = _cny_decimal(lots[0].get("budget"))
        _lmp = _cny_decimal(lots[0].get("max_price"))
        if (
            _lmp is not None
            and budget_cny is not None
            and (
                (max_price_cny is not None and max_price_cny > budget_cny * Decimal("1.2") and _lmp <= budget_cny * Decimal("1.2"))
                or (_lb is not None and budget_cny == _lb)
            )
        ):
            max_price_cny = _lmp
    notice_award_cny = proj.get("award_amount_cny")
    buyer_name = proj.get("buyer_name")
    buyer_uscc = _clean_uscc(proj.get("buyer_uscc"))
    buyer_org_id = _safe_org_id(buyer_name, buyer_uscc)
    buyer_obj = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    owner_obj = fact.get("project_owner") if isinstance(fact.get("project_owner"), dict) else {}
    buyer_raw_parts = _safe_org_names(buyer_obj)
    if not buyer_raw_parts and buyer_name:
        buyer_raw_parts = [buyer_name]
    buyer_names_list: list[str] = []
    buyer_org_ids_list: list[str] = []
    seen_buyer_ids: set[str] = set()
    for bn in buyer_raw_parts:
        b_uscc_part = buyer_uscc if len(buyer_raw_parts) == 1 else None
        boid = _safe_org_id(bn, b_uscc_part)
        if boid and boid not in seen_buyer_ids:
            seen_buyer_ids.add(boid)
            buyer_names_list.append(bn)
            buyer_org_ids_list.append(boid)
    owner_uscc = _clean_uscc(owner_obj.get("uscc"))
    owner_parts = _safe_org_names(owner_obj)
    for oname in owner_parts:
        o_uscc_part = owner_uscc if len(owner_parts) == 1 else None
        ooid = _safe_org_id(oname, o_uscc_part)
        if ooid and ooid not in seen_buyer_ids:
            seen_buyer_ids.add(ooid)
            buyer_names_list.append(oname)
            buyer_org_ids_list.append(ooid)
    if buyer_org_id is None and buyer_org_ids_list:
        buyer_org_id = buyer_org_ids_list[0]
    agency_name = None
    if isinstance(fact.get("agency"), dict):
        ag_clean = _canon.clean_org_name(fact["agency"].get("name_raw"))
        agency_name = ag_clean or None
    proc_cat = proj.get("procurement_category")
    categories = list(proj.get("categories") or ())
    is_medical = "medical_equipment" in categories or "medical_consumables" in categories
    notice_brands = list(proj.get("brands") or ())
    rights_tags = list(fact.get("rights_tags") or (f"public:{source_id}",))
    eff_project_stage = project_stage or proj.get("project_stage") or derive_fallback_project_stage(fact) or None
    works_floor = _works_bid_floor(fact, title)
    award_ev_fallback = _valid_ev_ref(fact.get("award_amount"))
    budget_ev_fallback = _valid_ev_ref(fact.get("budget")) or _valid_ev_ref(fact.get("max_price"))
    title_ev_fallback = _valid_ev_ref(fact.get("title"))

    total_lots = len(lots)

    def _make_row(
        *,
        lot_key_norm: str,
        lot_name: str | None,
        lot_idx: int,
        br_idx: int,
        member_idx: int,
        item_idx: int,
        winner_name: str | None = None,
        winner_uscc: str | None = None,
        winner_org_id: str | None = None,
        winner_role: str | None = None,
        candidate_rank: int | None = None,
        consortium_size: int = 1,
        is_lead: bool = True,
        brands: list[str] | None = None,
        item_name: str | None = None,
        model_spec: str | None = None,
        row_budget_cny: Decimal | None = None,
        row_max_price_cny: Decimal | None = None,
        lot_amount_cny: Decimal | None = None,
        full_lot_award_cny: Decimal | None = None,
        pro_rata_amount_cny: Decimal | None = None,
        effective_amount_cny: Decimal | None = None,
        candidate_rank1_amount_cny: Decimal | None = None,
        allocation_method: str = "unallocated",
        is_budget_active: bool = False,
        winner_evidence_ref: str | None = None,
        amount_evidence_ref: str | None = None,
        brand_evidence_ref: str | None = None,
        stage_override: tuple[str, int] | None = None,
    ) -> dict:
        eff_stage, eff_stage_rank = stage_override if stage_override is not None else (stage, stage_rank)
        row_brands = list(brands) if brands is not None else list(notice_brands)
        primary_brand = row_brands[0] if row_brands else None
        eff_brand_ev = brand_evidence_ref
        if not row_brands:
            eff_brand_ev = None
        elif eff_brand_ev is None and notice_brands:
            eff_brand_ev = title_ev_fallback
        return {
            "line_id": award_line_id_for(fact_id, lot_key_norm, br_idx, member_idx, item_idx, lot_idx=lot_idx),
            "fact_id": fact_id,
            "fact_version": fact_version,
            "source_id": source_id,
            "notice_type": notice_type,
            "project_id": project_id,
            "cluster_id": cluster_id,
            "is_content_dup": bool(is_content_dup),
            "lot_key_norm": lot_key_norm,
            "lot_name": (lot_name.strip()[:512] if isinstance(lot_name, str) and lot_name.strip() and not _canon.is_junk_lot_name(lot_name.strip()) else None),
            "stage": eff_stage,
            "stage_rank": eff_stage_rank,
            "is_stage_active": not bool(is_content_dup),
            "is_project_active": not bool(is_content_dup),
            "is_budget_active": bool(is_budget_active) and not bool(is_content_dup),
            "superseded_by_line_id": None,
            "superseded_reason": "content_dup" if is_content_dup else None,
            "buyer_name": buyer_name,
            "buyer_uscc": buyer_uscc,
            "buyer_org_id": buyer_org_id,
            "buyer_names": buyer_names_list,
            "buyer_org_ids": buyer_org_ids_list,
            "agency_name": agency_name,
            "winner_name": winner_name,
            "winner_uscc": winner_uscc,
            "winner_org_id": winner_org_id,
            "winner_role": winner_role,
            "candidate_rank": candidate_rank,
            "consortium_size": max(1, int(consortium_size)),
            "is_lead": bool(is_lead),
            "brands": row_brands,
            "primary_brand": primary_brand,
            "item_name": item_name[:512] if isinstance(item_name, str) and item_name.strip() else None,
            "model_spec": model_spec[:512] if isinstance(model_spec, str) and model_spec.strip() else None,
            "procurement_category": proc_cat,
            "categories": categories,
            "region_code": region_code,
            "province_code": province_code,
            "city_code": city_code,
            "method": proj.get("method"),
            "trading_system": proj.get("trading_system"),
            "project_stage": eff_project_stage,
            "budget_cny": row_budget_cny,
            "max_price_cny": row_max_price_cny,
            "lot_amount_cny": lot_amount_cny,
            "full_lot_award_cny": full_lot_award_cny,
            "pro_rata_amount_cny": pro_rata_amount_cny,
            "effective_amount_cny": effective_amount_cny,
            "candidate_rank1_amount_cny": candidate_rank1_amount_cny,
            "allocation_method": allocation_method,
            "winner_evidence_ref": winner_evidence_ref,
            "amount_evidence_ref": amount_evidence_ref,
            "brand_evidence_ref": eff_brand_ev,
            "published_at": pub_at,
            "observed_at": obs_at,
            "rights_tags": rights_tags,
        }

    rows: list[dict] = []

    if stage == "award":
        winning_entries: list[tuple[int, str, str | None, int, dict, list[tuple[str, str | None, str | None, bool]], Decimal | None, str | None]] = []
        seen_lot_winners: dict[tuple[str, str, str], int] = {}
        seen_lot_entry_pos: dict[tuple[str, str, str], tuple[list, int]] = {}
        _VOIDED_ENDINGS = frozenset({"voided", "failed_bid", "abandoned", "failed", "cancelled", "terminated"})
        for lot_idx, lot in enumerate(lots):
            lot_ending = lot.get("ending")
            if isinstance(lot_ending, dict) and lot_ending.get("ending_type") in _VOIDED_ENDINGS:
                continue
            lot_name = _text_value(lot.get("name"))
            lkey = _effective_lot_key_for_notice(
                lot.get("lot_key"),
                total_lots=total_lots,
                title=title,
                project_code=project_code,
                lot_name=lot_name,
            )
            lot_entries: list[tuple[int, dict, list[tuple[str, str | None, str | None, bool]], Decimal | None, str | None]] = []

            def _item_sig(it: dict) -> tuple[str, str, str, str]:
                tp = it.get("total_price")
                up = it.get("unit_price")
                price_raw = (tp.get("raw") if isinstance(tp, dict) else None) or (
                    up.get("raw") if isinstance(up, dict) else None
                )
                return (
                    _text_value(it.get("name")) or "",
                    _text_value(it.get("brand")) or "",
                    _text_value(it.get("model")) or "",
                    str(price_raw or (_explicit_item_price_cny(it)[0] or "")),
                )

            def _record_lot_entry(
                raw_idx: int,
                raw_entry: dict,
                members: list[tuple[str, str | None, str | None, bool]],
            ) -> None:
                br_price = _bid_entry_total_cny(raw_entry, title, allow_emall=True, min_amount=works_floor)
                br_price_ev = _valid_ev_ref(raw_entry.get("price")) if br_price is not None else None
                dedup_k = (
                    lkey,
                    (_canon.clean_org_name(members[0][0]) or members[0][0]).strip().lower(),
                    str(br_price or ""),
                )
                existing_holder = seen_lot_entry_pos.get(dedup_k)
                if existing_holder is not None:
                    holder_list, existing_pos = existing_holder
                    new_items = [it for it in (raw_entry.get("awarded_items") or ()) if isinstance(it, dict)]
                    if new_items:
                        k_idx, k_entry, k_members, k_price, k_ev = holder_list[existing_pos]
                        old_items = [it for it in (k_entry.get("awarded_items") or ()) if isinstance(it, dict)]
                        seen_sigs = {_item_sig(it) for it in old_items}
                        extra_items = [it for it in new_items if _item_sig(it) not in seen_sigs]
                        if extra_items:
                            merged_entry = dict(k_entry)
                            merged_entry["awarded_items"] = old_items + extra_items
                            holder_list[existing_pos] = (k_idx, merged_entry, k_members, k_price, k_ev)
                    return
                seen_lot_winners[dedup_k] = len(lot_entries)
                seen_lot_entry_pos[dedup_k] = (lot_entries, len(lot_entries))
                lot_entries.append((raw_idx, raw_entry, members, br_price, br_price_ev))

            br_list = list(lot.get("bid_results") or ())
            raw_award_entries: list[tuple[int, dict]] = []
            has_explicit_contract_award = (
                any(isinstance(b, dict) and b.get("result_kind") == "contract_award" for b in br_list)
                and any(isinstance(b, dict) and b.get("result_kind") is None and b.get("rank") is not None for b in br_list)
            )
            for br_idx, br in enumerate(br_list):
                if not isinstance(br, dict):
                    continue
                if has_explicit_contract_award and br.get("result_kind") != "contract_award":
                    continue
                if not (
                    (br.get("stage") == "award" and br.get("is_winner") is not False and br.get("result_kind") != "framework_shortlist")
                    or br.get("is_winner") is True
                ):
                    continue
                raw_award_entries.append((br_idx, br))
            w_offset = len(br_list)
            for w_idx, w_entry in enumerate(lot.get("winners") or ()):
                if not isinstance(w_entry, dict) or w_entry.get("result_kind") == "framework_shortlist":
                    continue
                raw_award_entries.append((w_offset + w_idx, w_entry))

            lot_has_contract_pricing = isinstance((lot.get("conditions") or {}).get("contract_pricing"), dict)
            if total_lots == 1 and len(raw_award_entries) >= 2:
                lot_aw_raw = lot.get("award_amount") if isinstance(lot.get("award_amount"), dict) else None
                notice_aw_raw = fact.get("award_amount") if isinstance(fact.get("award_amount"), dict) else None
                folded = BidderMergePolicy.fold_single_lot_award_consortiums(
                    [e for _, e in raw_award_entries],
                    title=title,
                    procurement_category=proc_cat,
                    total_lots=total_lots,
                    notice_award_amount=lot_aw_raw or notice_aw_raw,
                    has_contract_pricing=lot_has_contract_pricing,
                )
                if len(folded) < len(raw_award_entries):
                    raw_award_entries = [(raw_award_entries[i][0], e) for i, e in enumerate(folded)]

            for raw_idx, raw_entry in raw_award_entries:
                members = _collect_br_members(raw_entry)
                if not members:
                    continue
                _record_lot_entry(raw_idx, raw_entry, members)

            if len(lot_entries) == 1 and lot_entries[0][3] is None:
                lot_aw = _cny_decimal(lot.get("award_amount"), allow_multi_lot=True)
                if lot_aw is not None and not (
                    _is_implausible_small_facility_amount(lot_aw, title)
                    or _is_implausible_tiny_unit_rate(lot_aw, title, allow_emall=True)
                ):
                    b_idx0, br0, mem0, _, _ = lot_entries[0]
                    lot_entries[0] = (b_idx0, br0, mem0, lot_aw, _valid_ev_ref(lot.get("award_amount")))

            for b_idx, br, members, br_price, br_price_ev in lot_entries:
                winning_entries.append((lot_idx, lkey, lot_name, b_idx, br, members, br_price, br_price_ev))

        if not winning_entries:
            non_voided_lots = [
                (i, l) for i, l in enumerate(lots)
                if not (isinstance(l.get("ending"), dict) and l["ending"].get("ending_type") in _VOIDED_ENDINGS)
            ]
            if lots and not non_voided_lots:
                void_lot = lots[0]
                void_name = _text_value(void_lot.get("name"))
                void_key = _effective_lot_key_for_notice(
                    void_lot.get("lot_key"),
                    total_lots=max(total_lots, 1),
                    title=title,
                    project_code=project_code,
                    lot_name=void_name,
                )
                rows.append(_make_row(
                    lot_key_norm=void_key,
                    lot_name=void_name,
                    lot_idx=0,
                    br_idx=0,
                    member_idx=0,
                    item_idx=0,
                    winner_name=None,
                    lot_amount_cny=None,
                    full_lot_award_cny=None,
                    pro_rata_amount_cny=None,
                    effective_amount_cny=None,
                    allocation_method="unallocated",
                    is_budget_active=False,
                    stage_override=("other", 0),
                ))
                return rows
            first_lot_idx, first_lot = non_voided_lots[0] if non_voided_lots else (0, {})
            first_name = _text_value(first_lot.get("name"))
            lkey = _effective_lot_key_for_notice(
                first_lot.get("lot_key"),
                total_lots=max(total_lots, 1),
                title=title,
                project_code=project_code,
                lot_name=first_name,
            )
            amt = notice_award_cny
            rows.append(_make_row(
                lot_key_norm=lkey,
                lot_name=first_name,
                lot_idx=first_lot_idx,
                br_idx=0,
                member_idx=0,
                item_idx=0,
                row_budget_cny=budget_cny,
                row_max_price_cny=max_price_cny,
                lot_amount_cny=amt,
                full_lot_award_cny=amt,
                pro_rata_amount_cny=amt,
                effective_amount_cny=amt or budget_cny or max_price_cny,
                allocation_method="lot_total" if amt is not None else ("budget_estimate" if (budget_cny or max_price_cny) is not None else "unallocated"),
                amount_evidence_ref=award_ev_fallback if amt is not None else budget_ev_fallback,
            ))
            return rows

        if notice_award_cny is not None and notice_award_cny > 0 and len(winning_entries) == 1:
            e0 = winning_entries[0]
            if e0[6] is not None and e0[6] > notice_award_cny * Decimal("1.05"):
                winning_entries = [(*e0[:6], notice_award_cny, award_ev_fallback or e0[7])]

        if notice_award_cny is not None and notice_award_cny > 0 and len(winning_entries) >= 2:
            def _norm_lead(entry: tuple) -> str:
                nm = entry[5][0][0]
                return (_canon.clean_org_name(nm) or nm).strip().lower()

            priced_sum = sum((e[6] for e in winning_entries if e[6] is not None), Decimal(0))
            if priced_sum > notice_award_cny * Decimal("1.05"):
                # Pass 1: Collapse cross-lot identical (winner, price) clones regardless of amount_evidence_ref.
                deduped_entries: list[tuple] = []
                clone_pos: dict[tuple[str, Decimal], int] = {}
                for e in winning_entries:
                    if e[6] is not None:
                        ck = (_norm_lead(e), e[6].quantize(Decimal("0.01")))
                        if ck in clone_pos:
                            kpos = clone_pos[ck]
                            kept = deduped_entries[kpos]
                            new_items = [it for it in (e[4].get("awarded_items") or ()) if isinstance(it, dict)]
                            if new_items:
                                old_items = [it for it in (kept[4].get("awarded_items") or ()) if isinstance(it, dict)]
                                seen_sigs = {_item_sig(it) for it in old_items}
                                extra = [it for it in new_items if _item_sig(it) not in seen_sigs]
                                if extra:
                                    merged_br = dict(kept[4])
                                    merged_br["awarded_items"] = old_items + extra
                                    deduped_entries[kpos] = (*kept[:4], merged_br, *kept[5:])
                            continue
                        clone_pos[ck] = len(deduped_entries)
                    deduped_entries.append(e)
                winning_entries = deduped_entries
                priced_sum = sum((e[6] for e in winning_entries if e[6] is not None), Decimal(0))

                # Pass 2: Single-lot multi-bidder/shortlist quote leak filter or equal-split conservation.
                if priced_sum > notice_award_cny * Decimal("1.05") and len({e[0] for e in winning_entries}) == 1:
                    tight_tol = max(Decimal("1.00"), notice_award_cny * Decimal("0.001"))
                    exact_matches = [
                        e for e in winning_entries
                        if e[6] is not None and abs(e[6] - notice_award_cny) <= tight_tol
                    ]
                    if not exact_matches:
                        wide_tol = max(Decimal("1.00"), notice_award_cny * Decimal("0.01"))
                        exact_matches = [
                            e for e in winning_entries
                            if e[6] is not None and abs(e[6] - notice_award_cny) <= wide_tol
                        ]
                    if len(exact_matches) == 1:
                        winning_entries = exact_matches
                    else:
                        winning_entries = [(*e[:6], None, None) for e in winning_entries]

        unpriced_entries = [e for e in winning_entries if e[6] is None]
        priced_sum = sum((e[6] for e in winning_entries if e[6] is not None), Decimal(0))
        equal_entry_shares: list[Decimal] | None = None
        equal_entry_idx = 0
        if unpriced_entries and len(unpriced_entries) == len(winning_entries) and notice_award_cny is not None:
            equal_entry_shares = _split_dec(notice_award_cny, len(unpriced_entries))
        elif unpriced_entries and notice_award_cny is not None and notice_award_cny > priced_sum:
            equal_entry_shares = _split_dec(notice_award_cny - priced_sum, len(unpriced_entries))

        lot_winner_counts: dict[int, int] = {}
        lot_name_counts: dict[str, int] = {}
        lots_by_idx: dict[int, dict] = {}
        for idx_l, lot_obj in enumerate(lots):
            if isinstance(lot_obj, dict):
                lots_by_idx[idx_l] = lot_obj
                ln = _text_value(lot_obj.get("name")) or ""
                if ln:
                    lot_name_counts[ln] = lot_name_counts.get(ln, 0) + 1
        for l_idx, *_rest in winning_entries:
            lot_winner_counts[l_idx] = lot_winner_counts.get(l_idx, 0) + 1
        is_maintenance_notice = bool(_MAINTENANCE_SVC_RE.search(title or ""))

        for lot_idx, lkey, lot_name, br_idx, br, members, br_price, br_price_ev in winning_entries:
            k_size = len(members)
            aw_items = [it for it in (br.get("awarded_items") or ()) if isinstance(it, dict)]
            priced_items: list[tuple[int, dict, Decimal, str | None]] = []
            for it_idx, it in enumerate(aw_items):
                ip, iev = _explicit_item_price_cny(it)
                if ip is not None:
                    priced_items.append((it_idx, it, ip, iev))

            use_explicit_items = False
            items_sum = Decimal(0)
            if len(priced_items) >= 2:
                items_sum = sum((p[2] for p in priced_items), Decimal(0))
                if br_price is not None:
                    tol = max(Decimal("1.00"), br_price * Decimal("0.005"))
                    use_explicit_items = abs(items_sum - br_price) <= tol
                elif br.get("price") is None and br.get("amount") is None:
                    use_explicit_items = items_sum <= MAX_CNY_AMOUNT

            own_br_brands = _extract_items_brands(aw_items, is_medical=is_medical, is_awarded=True)
            if len(winning_entries) > 1:
                oem_br_brands: list[str] = []
                if not is_maintenance_notice:
                    for b_cand in _owner_brands_exact_or_branch(br.get("bidder"), allow_branch_strip=False):
                        if b_cand not in oem_br_brands:
                            oem_br_brands.append(b_cand)
                    for cm in br.get("consortium_members") or ():
                        for b_cand in _owner_brands_exact_or_branch(cm, allow_branch_strip=False):
                            if b_cand not in oem_br_brands:
                                oem_br_brands.append(b_cand)
                lot_brands: list[str] = []
                if lot_winner_counts.get(lot_idx, 0) == 1:
                    lot_obj = lots_by_idx.get(lot_idx) or {}
                    lot_items = [it for it in (lot_obj.get("items") or ()) if isinstance(it, dict)]
                    lot_brands.extend(_extract_items_brands(lot_items, is_medical=is_medical, is_awarded=False))
                    if lot_name and lot_name_counts.get(lot_name, 0) == 1:
                        for b_cand in _canon.extract_brands_from_text(lot_name, strong_only=True, is_medical=is_medical):
                            if b_cand not in lot_brands:
                                lot_brands.append(b_cand)
                br_brands = list(dict.fromkeys([*own_br_brands, *oem_br_brands, *lot_brands]))
            else:
                br_brands = _canon.filter_oem_single_winner_brands(
                    own_br_brands or notice_brands,
                    winner_names=[m[0] for m in members],
                    awarded_item_brands=own_br_brands,
                    is_maintenance=is_maintenance_notice,
                )
            first_aw_name = _text_value(aw_items[0].get("name")) if aw_items else None
            first_aw_model = (_text_value(aw_items[0].get("model")) or _text_value(aw_items[0].get("spec"))) if aw_items else None
            br_brand_ev = _item_brand_ev(aw_items[0], is_awarded=True) if aw_items else None
            if br_brand_ev is None and br_brands and len(winning_entries) > 1:
                lot_obj = lots_by_idx.get(lot_idx) or {}
                br_brand_ev = _valid_ev_ref(lot_obj.get("name")) or _valid_ev_ref(br.get("bidder")) or title_ev_fallback

            if use_explicit_items:
                authoritative_amt = br_price if br_price is not None else items_sum
                shares = _split_dec(authoritative_amt, k_size)
                alloc = "consortium_pro_rata" if k_size > 1 else "explicit_line_price"
                lot_amt_val: Decimal | None = authoritative_amt
                amt_ev = (br_price_ev if br_price is not None else None) or priced_items[0][3] or award_ev_fallback
            elif br_price is not None:
                shares = _split_dec(br_price, k_size)
                alloc = "consortium_pro_rata" if k_size > 1 else "lot_total"
                lot_amt_val = br_price
                amt_ev = br_price_ev or award_ev_fallback
            elif equal_entry_shares is not None:
                entry_share = equal_entry_shares[equal_entry_idx]
                equal_entry_idx += 1
                shares = _split_dec(entry_share, k_size)
                is_solo_single_notice = len(winning_entries) == 1
                alloc = ("consortium_pro_rata" if k_size > 1 else "lot_total") if is_solo_single_notice else "equal_split"
                lot_amt_val = notice_award_cny if is_solo_single_notice else entry_share
                amt_ev = award_ev_fallback
            else:
                shares = []
                alloc = "unallocated"
                lot_amt_val = None
                amt_ev = None

            for m_idx, (w_name, w_uscc, w_ev, is_lead) in enumerate(members):
                pr_amt = shares[m_idx] if m_idx < len(shares) else None
                is_first = not rows
                rows.append(_make_row(
                    lot_key_norm=lkey,
                    lot_name=lot_name,
                    lot_idx=lot_idx,
                    br_idx=br_idx,
                    member_idx=m_idx,
                    item_idx=0,
                    winner_name=w_name,
                    winner_uscc=w_uscc,
                    winner_org_id=_safe_org_id(w_name, w_uscc),
                    winner_role="winner" if is_lead else "consortium_member",
                    consortium_size=k_size,
                    is_lead=is_lead,
                    brands=br_brands,
                    item_name=first_aw_name,
                    model_spec=first_aw_model,
                    row_budget_cny=budget_cny if is_first else None,
                    row_max_price_cny=max_price_cny if is_first else None,
                    lot_amount_cny=lot_amt_val,
                    full_lot_award_cny=lot_amt_val,
                    pro_rata_amount_cny=pr_amt,
                    effective_amount_cny=pr_amt,
                    allocation_method=alloc,
                    winner_evidence_ref=w_ev,
                    amount_evidence_ref=amt_ev,
                    brand_evidence_ref=br_brand_ev,
                ))
        return rows

    if stage == "contract":
        contract = fact.get("contract") if isinstance(fact.get("contract"), dict) else {}
        first_lot = lots[0] if lots else {}
        first_name = _text_value(first_lot.get("name"))
        lkey = _effective_lot_key_for_notice(
            first_lot.get("lot_key"),
            total_lots=max(total_lots, 1),
            title=title,
            project_code=project_code,
            lot_name=first_name,
        )
        members_raw = _extract_member_list(contract.get("supplier"))
        members: list[tuple[str, str | None, str | None, bool]] = [
            (nm, us, ev, idx == 0) for idx, (nm, us, ev) in enumerate(members_raw)
        ]
        c_kind = str(contract.get("amount_kind") or "").strip().lower()
        c_raw_amt = None if c_kind in ("ceiling", "estimated") else _cny_decimal(contract.get("amount"))
        if notice_award_cny is not None:
            c_amt = notice_award_cny
            c_amt_ev = award_ev_fallback or _valid_ev_ref(contract.get("amount"))
        else:
            c_amt = c_raw_amt
            c_amt_ev = _valid_ev_ref(contract.get("amount")) or award_ev_fallback
        if c_amt is not None and (_is_implausible_small_facility_amount(c_amt, title) or _is_implausible_tiny_unit_rate(c_amt, title, allow_emall=True)):
            c_amt = None
            c_amt_ev = None

        c_items = [it for it in (contract.get("items") or ()) if isinstance(it, dict)]
        priced_items: list[tuple[int, dict, Decimal, str | None]] = []
        for it_idx, it in enumerate(c_items):
            ip, iev = _explicit_item_price_cny(it)
            if ip is not None:
                priced_items.append((it_idx, it, ip, iev))

        use_explicit_items = False
        items_sum = Decimal(0)
        if len(priced_items) >= 2:
            items_sum = sum((p[2] for p in priced_items), Decimal(0))
            if c_amt is not None:
                tol = max(Decimal("1.00"), c_amt * Decimal("0.005"))
                use_explicit_items = abs(items_sum - c_amt) <= tol
            else:
                use_explicit_items = items_sum <= MAX_CNY_AMOUNT

        own_c_brands = _extract_items_brands(c_items, is_medical=is_medical, is_awarded=True)
        is_maintenance_notice = bool(_MAINTENANCE_SVC_RE.search(title or ""))
        c_brands = _canon.filter_oem_single_winner_brands(
            own_c_brands or notice_brands,
            winner_names=[m[0] for m in members],
            awarded_item_brands=own_c_brands,
            is_maintenance=is_maintenance_notice,
        )

        if not members:
            rows.append(_make_row(
                lot_key_norm=lkey,
                lot_name=first_name,
                lot_idx=0,
                br_idx=0,
                member_idx=0,
                item_idx=0,
                brands=c_brands,
                row_budget_cny=budget_cny,
                row_max_price_cny=max_price_cny,
                lot_amount_cny=c_amt,
                full_lot_award_cny=c_amt,
                pro_rata_amount_cny=c_amt,
                effective_amount_cny=c_amt,
                allocation_method="lot_total" if c_amt is not None else "unallocated",
                amount_evidence_ref=c_amt_ev,
            ))
            return rows

        k_size = len(members)
        first_it_name = _text_value(c_items[0].get("name")) if c_items else None
        first_it_model = (_text_value(c_items[0].get("model")) or _text_value(c_items[0].get("spec"))) if c_items else None
        c_brand_ev = _item_brand_ev(c_items[0], is_awarded=True) if c_items else None
        if use_explicit_items:
            authoritative_c_amt = c_amt if c_amt is not None else items_sum
            shares = _split_dec(authoritative_c_amt, k_size)
            alloc = "consortium_pro_rata" if k_size > 1 else "explicit_line_price"
            c_lot_val: Decimal | None = authoritative_c_amt
            c_ev_final = (c_amt_ev if c_amt is not None else None) or priced_items[0][3]
        elif c_amt is not None:
            shares = _split_dec(c_amt, k_size)
            alloc = "consortium_pro_rata" if k_size > 1 else "lot_total"
            c_lot_val = c_amt
            c_ev_final = c_amt_ev
        else:
            shares = []
            alloc = "unallocated"
            c_lot_val = None
            c_ev_final = None
        for m_idx, (w_name, w_uscc, w_ev, is_lead) in enumerate(members):
            pr_amt = shares[m_idx] if m_idx < len(shares) else None
            is_first = not rows
            rows.append(_make_row(
                lot_key_norm=lkey,
                lot_name=first_name,
                lot_idx=0,
                br_idx=0,
                member_idx=m_idx,
                item_idx=0,
                winner_name=w_name,
                winner_uscc=w_uscc,
                winner_org_id=_safe_org_id(w_name, w_uscc),
                winner_role="supplier" if is_lead else "consortium_member",
                consortium_size=k_size,
                is_lead=is_lead,
                brands=c_brands,
                item_name=first_it_name,
                model_spec=first_it_model,
                row_budget_cny=budget_cny if is_first else None,
                row_max_price_cny=max_price_cny if is_first else None,
                lot_amount_cny=c_lot_val,
                full_lot_award_cny=c_lot_val,
                pro_rata_amount_cny=pr_amt,
                effective_amount_cny=pr_amt,
                allocation_method=alloc,
                winner_evidence_ref=w_ev,
                amount_evidence_ref=c_ev_final,
                brand_evidence_ref=c_brand_ev,
            ))
        return rows

    if stage == "candidate":
        # Merge repeated candidate bid_results across duplicate HTML tables by (lot_key_norm, lead_org_key)
        # while keeping the lowest rank, first non-None price, and deduplicated consortium members.
        merged_cands: dict[tuple[str, str], dict] = {}
        cand_order: list[tuple[str, str]] = []
        for lot_idx, lot in enumerate(lots):
            if isinstance(lot.get("ending"), dict):
                continue
            lot_name = _text_value(lot.get("name"))
            lkey = _effective_lot_key_for_notice(
                lot.get("lot_key"),
                total_lots=total_lots,
                title=title,
                project_code=project_code,
                lot_name=lot_name,
            )
            lot_cand_idx = 0
            for br_idx, br in enumerate(lot.get("bid_results") or ()):
                if not isinstance(br, dict) or br.get("stage") != "candidate":
                    continue
                if br.get("is_disqualified") is True or br.get("disqualification_reason"):
                    continue
                rank_raw = br.get("rank")
                if isinstance(rank_raw, int) and rank_raw > 0:
                    eff_rank = rank_raw
                    lot_cand_idx = max(lot_cand_idx, rank_raw)
                else:
                    lot_cand_idx += 1
                    eff_rank = lot_cand_idx
                members = _collect_br_members(br)
                if not members:
                    continue
                cand_price = _bid_entry_total_cny(br, title, allow_emall=False, min_amount=works_floor)
                if cand_price is not None and _is_budget_mismatch_tiny_amount(cand_price, fact):
                    cand_price = None
                cand_ev = _valid_ev_ref(br.get("price")) if cand_price is not None else None

                lead_key = (_canon.clean_org_name(members[0][0]) or members[0][0]).strip().lower()
                cand_key = (lkey, lead_key)
                existing = merged_cands.get(cand_key)
                if existing is None:
                    uniq_members: list[tuple[str, str | None, str | None, bool]] = []
                    seen_m: dict[str, int] = {}
                    for m_name, m_uscc, m_ev, m_lead in members:
                        m_key = (_canon.clean_org_name(m_name) or m_name).strip().lower()
                        if m_key not in seen_m:
                            seen_m[m_key] = len(uniq_members)
                            uniq_members.append((m_name, m_uscc, m_ev, bool(m_lead and not uniq_members)))
                    merged_cands[cand_key] = {
                        "lot_idx": lot_idx,
                        "lkey": lkey,
                        "lot_name": lot_name,
                        "br_idx": br_idx,
                        "eff_rank": eff_rank,
                        "members": uniq_members,
                        "seen_m": seen_m,
                        "cand_price": cand_price,
                        "cand_ev": cand_ev,
                    }
                    cand_order.append(cand_key)
                else:
                    existing["eff_rank"] = min(existing["eff_rank"], eff_rank)
                    if existing["cand_price"] is None and cand_price is not None:
                        existing["cand_price"] = cand_price
                        existing["cand_ev"] = cand_ev
                    seen_m = existing["seen_m"]
                    uniq_members = existing["members"]
                    for m_name, m_uscc, m_ev, _ in members:
                        m_key = (_canon.clean_org_name(m_name) or m_name).strip().lower()
                        pos = seen_m.get(m_key)
                        if pos is None:
                            seen_m[m_key] = len(uniq_members)
                            uniq_members.append((m_name, m_uscc, m_ev, False))
                        else:
                            cur_n, cur_u, cur_e, cur_l = uniq_members[pos]
                            if (not cur_u and m_uscc) or (not cur_e and m_ev):
                                uniq_members[pos] = (cur_n, cur_u or m_uscc, cur_e or m_ev, cur_l)

        seen_member_by_lot: dict[str, set[str]] = {}
        rank1_priced_by_lot: set[str] = set()
        for cand_key in cand_order:
            entry = merged_cands[cand_key]
            lkey = entry["lkey"]
            lot_seen = seen_member_by_lot.setdefault(lkey, set())
            emitted_members = []
            for m_name, m_uscc, m_ev, m_lead in entry["members"]:
                m_key = (_canon.clean_org_name(m_name) or m_name).strip().lower()
                if m_key in lot_seen:
                    continue
                lot_seen.add(m_key)
                emitted_members.append((m_name, m_uscc, m_ev, m_lead))
            if not emitted_members:
                continue

            eff_rank = entry["eff_rank"]
            cand_price = entry["cand_price"]
            cand_ev = entry["cand_ev"]
            k_size = len(emitted_members)

            # Mathematical invariant: ONLY first Rank-1 winner per lot contributes to candidate_rank1 / pro_rata sums.
            if eff_rank == 1 and lkey not in rank1_priced_by_lot and cand_price is not None:
                rank1_priced_by_lot.add(lkey)
                shares = _split_dec(cand_price, k_size)
                alloc = "consortium_pro_rata" if k_size > 1 else "lot_total"
                row_lot_amt: Decimal | None = cand_price
                row_amt_ev = cand_ev
            else:
                shares = []
                alloc = "unallocated"
                row_lot_amt = None
                row_amt_ev = None

            for m_idx, (c_name, c_uscc, c_ev, is_lead) in enumerate(emitted_members):
                pr_amt = shares[m_idx] if m_idx < len(shares) else None
                is_first = not rows
                rows.append(_make_row(
                    lot_key_norm=lkey,
                    lot_name=entry["lot_name"],
                    lot_idx=entry["lot_idx"],
                    br_idx=entry["br_idx"],
                    member_idx=m_idx,
                    item_idx=0,
                    winner_name=c_name,
                    winner_uscc=c_uscc,
                    winner_org_id=_safe_org_id(c_name, c_uscc),
                    winner_role="candidate",
                    candidate_rank=eff_rank,
                    consortium_size=k_size,
                    is_lead=is_lead,
                    row_budget_cny=budget_cny if is_first else None,
                    row_max_price_cny=max_price_cny if is_first else None,
                    lot_amount_cny=row_lot_amt,
                    pro_rata_amount_cny=pr_amt,
                    effective_amount_cny=pr_amt,
                    candidate_rank1_amount_cny=pr_amt,
                    allocation_method=alloc,
                    winner_evidence_ref=c_ev,
                    amount_evidence_ref=row_amt_ev,
                ))

        if not rows:
            first_lot = lots[0] if lots else {}
            first_name = _text_value(first_lot.get("name"))
            lkey = _effective_lot_key_for_notice(
                first_lot.get("lot_key"),
                total_lots=max(total_lots, 1),
                title=title,
                project_code=project_code,
                lot_name=first_name,
            )
            c_r1 = proj.get("candidate_rank1_amount_cny")
            rows.append(_make_row(
                lot_key_norm=lkey,
                lot_name=first_name,
                lot_idx=0,
                br_idx=0,
                member_idx=0,
                item_idx=0,
                row_budget_cny=budget_cny,
                row_max_price_cny=max_price_cny,
                lot_amount_cny=c_r1,
                pro_rata_amount_cny=c_r1,
                effective_amount_cny=c_r1 or budget_cny or max_price_cny,
                candidate_rank1_amount_cny=c_r1,
                allocation_method="lot_total" if c_r1 is not None else ("budget_estimate" if (budget_cny or max_price_cny) is not None else "unallocated"),
                amount_evidence_ref=budget_ev_fallback,
            ))
        return rows

    if stage == "tender":
        lot_budgets: list[tuple[int, str, str | None, Decimal | None, str | None, Decimal | None, list[str]]] = []
        for lot_idx, lot in enumerate(lots):
            lot_name = _text_value(lot.get("name"))
            lkey = _effective_lot_key_for_notice(
                lot.get("lot_key"),
                total_lots=total_lots,
                title=title,
                project_code=project_code,
                lot_name=lot_name,
            )
            lb = _cny_decimal(lot.get("budget"))
            lb_ev = _valid_ev_ref(lot.get("budget"))
            lmp = _cny_decimal(lot.get("max_price"))
            if lb is not None and (
                lb < Decimal("1000")
                or _is_implausible_small_facility_amount(lb, title)
                or _is_implausible_tiny_unit_rate(lb, title)
            ):
                lb = None
            if lmp is not None and (
                lmp < Decimal("1000")
                or _is_implausible_small_facility_amount(lmp, title)
                or _is_implausible_tiny_unit_rate(lmp, title)
                or _is_budget_mismatch_tiny_amount(lmp, fact)
            ):
                lmp = None
            l_brands = _extract_items_brands(lot.get("items"), is_medical=is_medical, is_awarded=False) or notice_brands
            lot_budgets.append((lot_idx, lkey, lot_name, lb, lb_ev, lmp, l_brands))

        priced_lots = [x for x in lot_budgets if x[3] is not None]
        use_lot_budgets = False
        if len(lots) >= 2 and len(priced_lots) == len(lot_budgets) and len({x[1] for x in priced_lots}) >= 2:
            sum_lb = sum((x[3] for x in priced_lots if x[3] is not None), Decimal(0))
            if budget_cny is None or sum_lb <= budget_cny * Decimal("1.05"):
                use_lot_budgets = True

        if use_lot_budgets:
            for lot_idx, lkey, lot_name, lb, lb_ev, lmp, l_brands in lot_budgets:
                eff = lb or lmp
                rows.append(_make_row(
                    lot_key_norm=lkey,
                    lot_name=lot_name,
                    lot_idx=lot_idx,
                    br_idx=0,
                    member_idx=0,
                    item_idx=0,
                    brands=l_brands,
                    row_budget_cny=lb,
                    row_max_price_cny=lmp,
                    lot_amount_cny=eff,
                    pro_rata_amount_cny=eff,
                    effective_amount_cny=eff,
                    allocation_method="budget_estimate" if eff is not None else "unallocated",
                    is_budget_active=(lb is not None or lmp is not None),
                    amount_evidence_ref=lb_ev or budget_ev_fallback,
                ))
            return rows

    # Notice-level fallback for single/summary tender and 'other' notices
    ending_obj = fact.get("ending") if isinstance(fact.get("ending"), dict) else None
    if notice_type in ("termination", "failure") and ending_obj is not None:
        raw_end_lots = [str(k).strip() for k in (ending_obj.get("lot_keys") or ()) if str(k).strip()]
        end_reason_txt = _text_value(ending_obj.get("reason")) or ""
        if not raw_end_lots and end_reason_txt:
            exp_r = extract_explicit_lot_key(end_reason_txt, project_code, None)
            if exp_r and not exp_r.startswith("phase:"):
                raw_end_lots = [exp_r]
        if raw_end_lots:
            eff_end_lots = sorted({canonical_lot_key(k) for k in raw_end_lots if canonical_lot_key(k)})
            for e_idx, e_lk in enumerate(eff_end_lots):
                rows.append(_make_row(
                    lot_key_norm=e_lk,
                    lot_name=None,
                    lot_idx=e_idx,
                    br_idx=0,
                    member_idx=0,
                    item_idx=0,
                    row_budget_cny=budget_cny if e_idx == 0 else None,
                    row_max_price_cny=max_price_cny if e_idx == 0 else None,
                    lot_amount_cny=None,
                    pro_rata_amount_cny=None,
                    effective_amount_cny=None,
                    allocation_method="unallocated",
                    is_budget_active=False,
                    amount_evidence_ref=None,
                ))
            return rows
    first_lot = lots[0] if lots else {}
    first_name = _text_value(first_lot.get("name"))
    lkey = _effective_lot_key_for_notice(
        first_lot.get("lot_key"),
        total_lots=max(total_lots, 1),
        title=title,
        project_code=project_code,
        lot_name=first_name,
    )
    eff_amts_ssot = extract_fact_amounts_cny(fact, norm_proc_cat=proc_cat)
    eff_raw = eff_amts_ssot.get("effective_amount_cny")
    if eff_raw is not None:
        eff = Decimal(str(eff_raw))
    else:
        eff = budget_cny if budget_cny is not None else (max_price_cny if max_price_cny is not None else notice_award_cny)
    if eff is not None and (eff <= Decimal(0) or (budget_cny is not None and eff == budget_cny and eff < Decimal("1000"))):
        eff = None
    alloc = "budget_estimate" if eff is not None else "unallocated"
    rows.append(_make_row(
        lot_key_norm=lkey,
        lot_name=first_name,
        lot_idx=0,
        br_idx=0,
        member_idx=0,
        item_idx=0,
        row_budget_cny=budget_cny,
        row_max_price_cny=max_price_cny,
        lot_amount_cny=notice_award_cny,
        full_lot_award_cny=notice_award_cny if stage in ("award", "contract") else None,
        pro_rata_amount_cny=eff,
        effective_amount_cny=eff,
        allocation_method=alloc,
        is_budget_active=(stage == "tender" and (budget_cny is not None or max_price_cny is not None)),
        amount_evidence_ref=budget_ev_fallback or award_ev_fallback,
    ))
    return rows


def _brand_evidence_lookup(fact: dict, *, is_medical: bool, title_ev: str | None) -> dict[str, str]:
    ev_by_brand: dict[str, str] = {}

    def _scan_items(items: object, *, is_awarded: bool) -> None:
        if not isinstance(items, list):
            return
        for it in items:
            if not isinstance(it, dict):
                continue
            ev = _item_brand_ev(it, is_awarded=is_awarded)
            if not ev:
                continue
            for b in _extract_items_brands([it], is_medical=is_medical, is_awarded=is_awarded):
                ev_by_brand.setdefault(b, ev)

    contract = fact.get("contract")
    if isinstance(contract, dict):
        _scan_items(contract.get("items"), is_awarded=True)
    for lot in fact.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        for k in ("bid_results", "winners"):
            for br in lot.get(k) or ():
                if isinstance(br, dict):
                    _scan_items(br.get("awarded_items"), is_awarded=True)
        _scan_items(lot.get("items"), is_awarded=False)
    if title_ev:
        ev_by_brand["__default__"] = title_ev
    return ev_by_brand


def _dec_or_none(val: object) -> Decimal | None:
    if val is None:
        return None
    try:
        return Decimal(str(val)).quantize(Decimal("0.01"))
    except Exception:
        return None


def extract_award_brand_lines(
    fact: dict,
    *,
    source_id: str,
    cluster_id: str,
    project_id: str | None = None,
    is_content_dup: bool = False,
    outcome_rows: list[dict] | None = None,
    portal_published_on: object = None,
    first_observed_at: datetime | None = None,
    published_at_override: datetime | None = None,
) -> list[dict]:
    """Extract normalized Lot-Brand grain rows (decoupled from consortium size K) for dom_award_brand_lines."""
    proj = extract_notice_current(
        fact,
        source_id=source_id,
        portal_published_on=portal_published_on,
        first_observed_at=first_observed_at,
    )
    brands = list(proj.get("brands") or ())
    if not brands:
        return []

    fact_id = str(fact["id"])
    fact_version = int(fact["version"])
    notice_type = str(fact.get("notice_type") or "tender")
    stage, stage_rank = stage_for_notice_type(notice_type)
    raw_title = str((fact.get("title") or {}).get("value") or "") if isinstance(fact.get("title"), dict) else ""
    if notice_type in ("award", "contract") and _canon.is_non_award_rejection_title(raw_title):
        stage, stage_rank = ("other", -1)
    elif notice_type == "award" and re.search(r"流标|废标", raw_title) and not any(
        isinstance(br, dict) and (br.get("is_winner") is True or (br.get("stage") == "award" and br.get("is_winner") is not False))
        for lot in (fact.get("lots") or ())
        if isinstance(lot, dict)
        for br in (lot.get("bid_results") or ())
    ):
        stage, stage_rank = ("other", -1)
    elif notice_type == "amendment":
        amd_obj = fact.get("amendment") if isinstance(fact.get("amendment"), dict) else None
        if _lc_is_award_amendment(fact, title=raw_title) or is_award_amendment(raw_title, amd_obj.get("amended_stage") if amd_obj is not None else None):
            stage, stage_rank = stage_for_notice_type("award")
        elif any(
            isinstance(br, dict) and br.get("stage") == "candidate"
            for lot in (fact.get("lots") or ())
            if isinstance(lot, dict)
            for br in (lot.get("bid_results") or ())
        ):
            stage, stage_rank = stage_for_notice_type("candidate")
    title = str(proj.get("title") or "")
    project_code = proj.get("project_code")
    lots = [l for l in (fact.get("lots") or ()) if isinstance(l, dict)]
    first_lot = lots[0] if lots else {}
    first_name = _text_value(first_lot.get("name"))
    lkey = _effective_lot_key_for_notice(
        first_lot.get("lot_key"),
        total_lots=max(len(lots), 1),
        title=title,
        project_code=project_code,
        lot_name=first_name,
    )
    categories = list(proj.get("categories") or ())
    is_medical = "medical_equipment" in categories or "medical_consumables" in categories
    budget_cny = proj.get("budget_cny")
    max_price_cny = _derive_max_price_cny(fact)
    award_cny = proj.get("award_amount_cny")
    cand_r1_cny = proj.get("candidate_rank1_amount_cny")
    eff_cny = award_cny if stage in ("award", "contract") and award_cny is not None else (
        cand_r1_cny if cand_r1_cny is not None else (budget_cny if budget_cny is not None else max_price_cny)
    )

    entries = extract_brand_entries(
        fact,
        brands=brands,
        is_medical=is_medical,
        budget_val=float(budget_cny) if budget_cny is not None else None,
        max_price_val=float(max_price_cny) if max_price_cny is not None else None,
        award_val=float(award_cny) if award_cny is not None else None,
        effective_val=float(eff_cny) if eff_cny is not None else None,
        cand_rank1_val=float(cand_r1_cny) if cand_r1_cny is not None else None,
    )
    if not entries:
        return []

    outcomes = outcome_rows if outcome_rows is not None else extract_award_lines(
        fact,
        source_id=source_id,
        cluster_id=cluster_id,
        project_id=project_id,
        is_content_dup=is_content_dup,
        portal_published_on=portal_published_on,
        first_observed_at=first_observed_at,
        published_at_override=published_at_override,
    )
    buyer_org_id = _safe_org_id(proj.get("buyer_name"), _clean_uscc(proj.get("buyer_uscc")))
    all_winner_org_ids: set[str] = set()
    winners_by_brand: dict[str, set[str]] = {}
    winners_by_lot: dict[str, set[str]] = {}
    winners_by_brand_lot: dict[tuple[str, str], set[str]] = {}
    brands_by_lot: dict[str, set[str]] = {}
    lots_by_brand: dict[str, list[str]] = {}
    amount_by_lot: dict[str, Decimal] = {}
    amount_by_brand_lot: dict[tuple[str, str], Decimal] = {}

    def _add_brand_lot(brand_val: str, lk_val: str) -> None:
        lst = lots_by_brand.setdefault(brand_val, [])
        if lk_val not in lst:
            lst.append(lk_val)

    for r in outcomes:
        woid = r.get("winner_org_id")
        rk = str(r.get("lot_key_norm") or "")
        row_amt = _dec_or_none(r.get("pro_rata_amount_cny")) or _dec_or_none(r.get("effective_amount_cny")) or _dec_or_none(r.get("award_amount_cny"))
        if rk and row_amt is not None and row_amt > 0:
            amount_by_lot[rk] = amount_by_lot.get(rk, Decimal(0)) + row_amt
        if isinstance(woid, str) and woid:
            all_winner_org_ids.add(woid)
            if rk:
                winners_by_lot.setdefault(rk, set()).add(woid)
        for rb in r.get("brands") or ():
            if isinstance(rb, str) and rb:
                if isinstance(woid, str) and woid:
                    winners_by_brand.setdefault(rb, set()).add(woid)
                    if rk:
                        winners_by_brand_lot.setdefault((rb, rk), set()).add(woid)
                if rk:
                    _add_brand_lot(rb, rk)
                    if row_amt is not None and row_amt > 0:
                        amount_by_brand_lot[(rb, rk)] = amount_by_brand_lot.get((rb, rk), Decimal(0)) + row_amt
    for lot in lots:
        lk_i = _effective_lot_key_for_notice(
            lot.get("lot_key"),
            total_lots=max(len(lots), 1),
            title=title,
            project_code=project_code,
            lot_name=_text_value(lot.get("name")),
        )
        if lk_i not in amount_by_lot:
            for field_cand in ("award_amount", "budget", "max_price"):
                fdec = _cny_decimal(lot.get(field_cand), allow_multi_lot=True)
                if fdec is not None and fdec > 0:
                    amount_by_lot[lk_i] = fdec
                    break
        if lname_i := _text_value(lot.get("name")):
            for lb in _canon.extract_brands_from_text(lname_i, is_medical=is_medical, strong_only=True):
                brands_by_lot.setdefault(lk_i, set()).add(lb)
                _add_brand_lot(lb, lk_i)
        for item_obj in lot.get("items") or ():
            if isinstance(item_obj, dict):
                for lb in _extract_items_brands([item_obj], is_medical=is_medical, is_awarded=False):
                    brands_by_lot.setdefault(lk_i, set()).add(lb)
                    _add_brand_lot(lb, lk_i)
        for k in ("bid_results", "winners"):
            for br in lot.get(k) or ():
                if not isinstance(br, dict):
                    continue
                if br.get("is_winner") is False or br.get("result_kind") == "framework_shortlist":
                    continue
                for lb in _extract_items_brands(br.get("awarded_items"), is_medical=is_medical, is_awarded=True):
                    brands_by_lot.setdefault(lk_i, set()).add(lb)
                    _add_brand_lot(lb, lk_i)
    winner_org_ids = sorted(all_winner_org_ids)
    multi_winner = len(all_winner_org_ids) > 1
    pub_at = published_at_override if isinstance(published_at_override, datetime) else proj["published_at"]
    obs_at = proj["observed_at"]
    rights_tags = list(fact.get("rights_tags") or (f"public:{source_id}",))
    ev_map = _brand_evidence_lookup(fact, is_medical=is_medical, title_ev=_valid_ev_ref(fact.get("title")))
    default_ev = ev_map.get("__default__")
    has_budget = stage == "tender" and not is_content_dup and (budget_cny is not None or max_price_cny is not None)

    def _split_dec_weights(total: Decimal | None, weights: list[Decimal]) -> list[Decimal | None]:
        if total is None:
            return [None] * len(weights)
        wsum = sum(weights, Decimal(0))
        if wsum <= 0:
            return [None] * len(weights)
        parts: list[Decimal | None] = []
        acc = Decimal(0)
        for idx, w in enumerate(weights):
            if idx == len(weights) - 1:
                parts.append(max(Decimal(0), total - acc).quantize(Decimal("0.01")))
            else:
                share = (total * w / wsum).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                acc += share
                parts.append(share)
        return parts

    def _winner_ids_for(brand_name: str, lk_target: str | None = None) -> list[str]:
        if not multi_winner:
            return winner_org_ids
        if lk_target is not None:
            if (brand_name, lk_target) in winners_by_brand_lot:
                return sorted(winners_by_brand_lot[(brand_name, lk_target)])
            if lk_target in winners_by_lot:
                return sorted(winners_by_lot[lk_target])
        if brand_name in winners_by_brand:
            return sorted(winners_by_brand[brand_name])
        matching_lots = [
            lk_m
            for lk_m, bs in brands_by_lot.items()
            if brand_name in bs and len(winners_by_lot.get(lk_m, ())) == 1
        ]
        return (
            sorted({w for lk_m in matching_lots for w in winners_by_lot[lk_m]})
            if len(matching_lots) == 1
            else []
        )

    brand_rows: list[dict] = []
    for ent in entries:
        b = str(ent["brand"])
        b_lots = lots_by_brand.get(b, [])
        weights: list[Decimal] = []
        if len(b_lots) >= 2:
            weights = [
                amount_by_brand_lot.get((b, lk_m)) or amount_by_lot.get(lk_m) or Decimal(0)
                for lk_m in b_lots
            ]
        if len(b_lots) >= 2 and all(w > 0 for w in weights):
            b_splits = _split_dec_weights(_dec_or_none(ent.get("budget_cny")), weights)
            mp_splits = _split_dec_weights(_dec_or_none(ent.get("max_price_cny")), weights)
            aw_splits = _split_dec_weights(_dec_or_none(ent.get("award_amount_cny")), weights)
            eff_splits = _split_dec_weights(_dec_or_none(ent.get("effective_amount_cny")), weights)
            cr1_splits = _split_dec_weights(_dec_or_none(ent.get("candidate_rank1_amount_cny")), weights)
            for idx, lk_m in enumerate(b_lots):
                brand_rows.append({
                    "line_id": award_brand_line_id_for(fact_id, lk_m, b),
                    "fact_id": fact_id,
                    "fact_version": fact_version,
                    "source_id": source_id,
                    "notice_type": notice_type,
                    "project_id": project_id,
                    "cluster_id": cluster_id,
                    "is_content_dup": bool(is_content_dup),
                    "lot_key_norm": lk_m,
                    "stage": stage,
                    "stage_rank": stage_rank,
                    "is_stage_active": not bool(is_content_dup),
                    "is_project_active": not bool(is_content_dup),
                    "is_budget_active": has_budget,
                    "brand": b,
                    "attribution_basis": str(ent.get("attribution_basis") or "equal_split"),
                    "buyer_org_id": buyer_org_id,
                    "winner_org_ids": _winner_ids_for(b, lk_m),
                    "budget_cny": b_splits[idx],
                    "max_price_cny": mp_splits[idx],
                    "award_amount_cny": aw_splits[idx],
                    "effective_amount_cny": eff_splits[idx],
                    "candidate_rank1_amount_cny": cr1_splits[idx],
                    "brand_evidence_ref": ev_map.get(b) or default_ev,
                    "published_at": pub_at,
                    "observed_at": obs_at,
                    "rights_tags": rights_tags,
                })
            continue

        row_lkey = b_lots[0] if len(b_lots) >= 1 else lkey
        row_winner_org_ids = _winner_ids_for(b, b_lots[0] if len(b_lots) == 1 else None)
        brand_rows.append({
            "line_id": award_brand_line_id_for(fact_id, row_lkey, b),
            "fact_id": fact_id,
            "fact_version": fact_version,
            "source_id": source_id,
            "notice_type": notice_type,
            "project_id": project_id,
            "cluster_id": cluster_id,
            "is_content_dup": bool(is_content_dup),
            "lot_key_norm": row_lkey,
            "stage": stage,
            "stage_rank": stage_rank,
            "is_stage_active": not bool(is_content_dup),
            "is_project_active": not bool(is_content_dup),
            "is_budget_active": has_budget,
            "brand": b,
            "attribution_basis": str(ent.get("attribution_basis") or "equal_split"),
            "buyer_org_id": buyer_org_id,
            "winner_org_ids": row_winner_org_ids,
            "budget_cny": _dec_or_none(ent.get("budget_cny")),
            "max_price_cny": _dec_or_none(ent.get("max_price_cny")),
            "award_amount_cny": _dec_or_none(ent.get("award_amount_cny")),
            "effective_amount_cny": _dec_or_none(ent.get("effective_amount_cny")),
            "candidate_rank1_amount_cny": _dec_or_none(ent.get("candidate_rank1_amount_cny")),
            "brand_evidence_ref": ev_map.get(b) or default_ev,
            "published_at": pub_at,
            "observed_at": obs_at,
            "rights_tags": rights_tags,
        })
    return brand_rows


def _to_dec(val: object) -> Decimal:
    if isinstance(val, Decimal):
        return val
    if val is None:
        return Decimal(0)
    try:
        return Decimal(str(val))
    except Exception:
        return Decimal(0)


def _pub_epoch(val: object) -> float:
    if isinstance(val, datetime):
        return (val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)).timestamp()
    if isinstance(val, str) and val.strip():
        dt = _instant_dt(val)
        if dt is not None:
            return dt.timestamp()
    return 0.0


def _fact_group_score(grp: list[dict]) -> tuple:
    has_winner = 1 if any(r.get("winner_name") for r in grp) else 0
    has_price = 1 if any(_to_dec(r.get("effective_amount_cny")) > 0 or _to_dec(r.get("lot_amount_cny")) > 0 for r in grp) else 0
    line_cnt = len(grp)
    pub_ts = max(_pub_epoch(r.get("published_at")) for r in grp)
    fid = str(grp[0]["fact_id"])
    return (has_winner, has_price, line_cnt, pub_ts, fid)


def _best_fact_id(fact_groups: dict[str, list[dict]]) -> str:
    # A newer candidate amendment legally supersedes earlier candidate notices even without rank-1 price.
    cand_amends = [
        fid for fid, grp in fact_groups.items()
        if str(grp[0].get("stage") or "") == "candidate"
        and str(grp[0].get("notice_type") or "") == "amendment"
        and any(r.get("winner_name") for r in grp)
    ]
    if cand_amends:
        max_non_amend_ts = max(
            (
                max(_pub_epoch(r.get("published_at")) for r in grp)
                for fid, grp in fact_groups.items()
                if fid not in cand_amends
            ),
            default=0.0,
        )
        newer_amends = {
            fid: fact_groups[fid]
            for fid in cand_amends
            if max(_pub_epoch(r.get("published_at")) for r in fact_groups[fid]) >= max_non_amend_ts
        }
        if newer_amends:
            fact_groups = newer_amends
    return max(
        fact_groups.keys(),
        key=lambda fid: (
            *_fact_group_score(fact_groups[fid])[:-1],
            tuple(-ord(ch) for ch in fid),
        ),
    )


_CORRECTION_TITLE_TOKENS = ("更正", "变更", "废标", "重招", "重新招标", "重新采购", "质疑", "投诉")


def _norm_winner_token(val: object) -> str:
    raw = str(val or "").strip()
    if not raw:
        return ""
    cleaned = (_canon.clean_org_name(raw) or raw).strip()
    for ch in (" ", "\t", "\n", "\r", "\u3000", "(", ")", "（", "）"):
        cleaned = cleaned.replace(ch, "")
    return cleaned.lower()


def _intra_stage_lot_buckets(
    stage_lines: list[dict],
    *,
    block_winner_subbuckets: bool = False,
) -> dict[str, list[dict]]:
    """Group eligible lines within one stage into effective deduplication buckets, persisting disambiguated 1::lot keys."""
    buckets: dict[str, list[dict]] = {}
    default_slot_lines: list[dict] = []
    for row in stage_lines:
        lk = str(row.get("lot_key_norm") or "1")
        if lk == "1" or lk.startswith("1::"):
            default_slot_lines.append(row)
        else:
            buckets.setdefault(lk, []).append(row)

    if not default_slot_lines:
        return buckets

    by_fact: dict[str, list[dict]] = {}
    for row in default_slot_lines:
        by_fact.setdefault(str(row["fact_id"]), []).append(row)

    # Disambiguate genuinely distinct single-lot sub-projects/sections within the same stage (e.g. 5-section EPC cluster)
    # when >=2 distinct fact_ids share the default slot ('1' or '1::...'), have distinct normalized lot_names (len>=6),
    # positive amounts, and are not shortlists. Persist the winning bucket key back onto row["lot_key_norm"].
    if (
        len(by_fact) >= 2
        and not any(str(r.get("stage") or "") == "other" for r in default_slot_lines)
        and not any(_FRAMEWORK_SHORTLIST_RE.search(str(r.get("lot_name") or "")) for r in default_slot_lines)
    ):
        per_fact_meta: list[tuple[str, str, int, tuple[str, ...]]] = []
        all_valid_sublots = True
        for fid, frows in by_fact.items():
            lnorm = _norm_lot_name(frows[0].get("lot_name"))
            fsum = sum(_to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny") or r.get("lot_amount_cny")) for r in frows)
            amt_key = int(round(float(fsum)))
            winners = tuple(sorted({str(r["winner_name"]) for r in frows if r.get("winner_name")}))
            if len(lnorm) < 6 or amt_key <= 0:
                all_valid_sublots = False
                break
            per_fact_meta.append((fid, lnorm, amt_key, winners))
        if all_valid_sublots and len({m[1] for m in per_fact_meta}) >= 2:
            # First group by normalized lot_name; then merge cross-portal mirrors sharing identical price+winners.
            sub_key_by_fact: dict[str, str] = {}
            by_lnorm: dict[str, list[tuple[str, int, tuple[str, ...]]]] = {}
            for fid, lnorm, amt_key, winners in per_fact_meta:
                by_lnorm.setdefault(lnorm, []).append((fid, amt_key, winners))
            by_sig: dict[tuple[int, tuple[str, ...]], str] = {}
            for lnorm, items in sorted(by_lnorm.items()):
                canonical_bucket = f"1::{lnorm}"[:256]
                for fid, amt_key, winners in items:
                    sig = (amt_key, winners)
                    if sig in by_sig:
                        sub_key_by_fact[fid] = by_sig[sig]
                    else:
                        by_sig[sig] = canonical_bucket
                        sub_key_by_fact[fid] = canonical_bucket
            if len(set(sub_key_by_fact.values())) >= 2:
                for row in default_slot_lines:
                    bkey = sub_key_by_fact[str(row["fact_id"])]
                    row["lot_key_norm"] = bkey
                    buckets.setdefault(bkey, []).append(row)
                return buckets

        # W3-E8: Disambiguate umbrella single-lot unlabelled award/contract notices by normalized winner set
        # so parallel package awards to distinct winners are preserved while mirrors for the same winner dedup.
        if (
            not block_winner_subbuckets
            and all(str(r.get("stage") or "") in ("award", "contract") for r in default_slot_lines)
            and not any(str(r.get("notice_type") or "") == "amendment" for r in default_slot_lines)
            and not any(any(tok in str(r.get("title") or "") for tok in _CORRECTION_TITLE_TOKENS) for r in default_slot_lines)
        ):
            explicit_fids = {str(r["fact_id"]) for bl in buckets.values() for r in bl}
            winner_sigs_by_fact: dict[str, tuple[str, ...]] = {}
            all_valid_winners = True
            for fid, frows in by_fact.items():
                if fid in explicit_fids or int(frows[0].get("fact_lot_count") or 1) > 1:
                    all_valid_winners = False
                    break
                fsum = sum(
                    _to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny") or r.get("lot_amount_cny"))
                    for r in frows
                )
                w_toks = tuple(sorted({w for r in frows if (w := _norm_winner_token(r.get("winner_name")))}))
                if int(round(float(fsum))) <= 0 or not w_toks:
                    all_valid_winners = False
                    break
                winner_sigs_by_fact[fid] = w_toks
            if all_valid_winners and len(set(winner_sigs_by_fact.values())) >= 2:
                for row in default_slot_lines:
                    w_toks = winner_sigs_by_fact[str(row["fact_id"])]
                    bkey = f"1::w:{'+'.join(w_toks)}"[:256]
                    row["lot_key_norm"] = bkey
                    buckets.setdefault(bkey, []).append(row)
                return buckets

    for row in default_slot_lines:
        if str(row.get("lot_key_norm") or "").startswith("1::"):
            row["lot_key_norm"] = "1"
    buckets.setdefault("1", []).extend(default_slot_lines)
    return buckets


def resolve_cluster_line_activity(
    lines: list[dict],
    *,
    excluded_sources: AbstractSet[str] = frozenset(),
) -> list[dict]:
    """DEPRECATED (0 production callers): legacy resolver retained only for backward-compatible unit tests.

    All production write and search paths use `ProjectLedgerReducer.reduce` +
    `apply_reduced_project_to_award_lines` in `domain/project_ledger_reducer.py`.
    """
    if not lines:
        return []

    excl = frozenset(str(s) for s in excluded_sources if s) if excluded_sources else frozenset()
    out = [dict(r) for r in lines]
    for r in out:
        r["is_stage_active"] = False
        r["is_project_active"] = False
        r["is_budget_active"] = False
        r["superseded_by_line_id"] = None
        r["superseded_reason"] = None

    eligible: list[dict] = []
    for r in out:
        if excl and str(r.get("source_id") or "") in excl:
            r["superseded_reason"] = "source_excluded"
        else:
            eligible.append(r)

    # Promote the best eligible content_dup per canonical stage ONLY when its canonical non-dup donor was excluded.
    # Keep terminal notices (termination/failure) isolated from amendments/clarifications that share stage='other'.
    def _stage_group_key(row: dict) -> tuple[str, str]:
        stg = str(row["stage"])
        if stg == "other" and str(row.get("notice_type") or "") in ("termination", "failure"):
            return (stg, "terminal")
        return (stg, "normal")

    def _row_valid_pub_dt(r: dict) -> datetime | None:
        pub_raw = r.get("published_at")
        pub_dt = pub_raw if isinstance(pub_raw, datetime) else _instant_dt(pub_raw)
        if pub_dt is None:
            return None
        if pub_dt.tzinfo is None:
            pub_dt = pub_dt.replace(tzinfo=timezone.utc)
        obs_raw = r.get("observed_at")
        obs_dt = obs_raw if isinstance(obs_raw, datetime) else _instant_dt(obs_raw)
        if obs_dt is not None and obs_dt.tzinfo is None:
            obs_dt = obs_dt.replace(tzinfo=timezone.utc)
        if pub_dt >= MIN_VALID_PUBLISHED_AT and (obs_dt is None or pub_dt <= obs_dt + timedelta(hours=24)):
            return pub_dt
        return None

    def _row_bid_deadline_dt(r: dict) -> datetime | None:
        best: datetime | None = None
        for key in ("bid_submission_at", "doc_obtain_end_at"):
            raw = r.get(key)
            dt = raw if isinstance(raw, datetime) else _instant_dt(raw)
            if dt is None:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if best is None or dt > best:
                best = dt
        return best

    def _is_post_award_reopen_row(r: dict, max_ac_dt: datetime) -> bool:
        if r.get("stage") not in ("tender", "candidate") and not (
            r.get("stage") == "other" and str(r.get("notice_type") or "") in ("amendment", "clarification")
        ):
            return False
        rdt = _row_valid_pub_dt(r)
        if rdt is None or rdt <= max_ac_dt:
            return False
        if REBID_TITLE_RE.search(str(r.get("title") or "")):
            return True
        bddt = _row_bid_deadline_dt(r)
        return bddt is not None and bddt > max_ac_dt

    term_dts = [
        dt
        for r in eligible
        if _stage_group_key(r) == ("other", "terminal") and (dt := _row_valid_pub_dt(r)) is not None
    ]
    non_term_dts = [
        dt
        for r in eligible
        if _stage_group_key(r)[1] == "normal"
        and r.get("stage") in ("tender", "candidate", "award", "contract")
        and (dt := _row_valid_pub_dt(r)) is not None
    ]
    ac_dts = [
        dt
        for r in eligible
        if r.get("stage") in ("award", "contract")
        and not r.get("is_content_dup")
        and (dt := _row_valid_pub_dt(r)) is not None
    ]

    non_dup: list[dict] = []
    by_eligible_stage: dict[tuple[str, str], list[dict]] = {}
    for r in eligible:
        by_eligible_stage.setdefault(_stage_group_key(r), []).append(r)
    for (stg, stg_kind), stg_eligible in by_eligible_stage.items():
        if any(not r.get("is_content_dup") for r in stg_eligible):
            max_nondup_dt = max(
                (dt for r in stg_eligible if not r.get("is_content_dup") and (dt := _row_valid_pub_dt(r)) is not None),
                default=None,
            )
            for r in stg_eligible:
                if r.get("is_content_dup"):
                    r_dt = _row_valid_pub_dt(r)
                    is_newer_round = False
                    if r_dt is not None:
                        if stg_kind == "normal" and stg in ("tender", "candidate", "award", "contract"):
                            is_newer_round = any(
                                r_dt > t_term and (max_nondup_dt is None or max_nondup_dt <= t_term)
                                for t_term in term_dts
                            )
                        if not is_newer_round and stg_kind == "normal" and stg in ("tender", "candidate", "other"):
                            is_newer_round = any(
                                r_dt > t_ac
                                and (max_nondup_dt is None or max_nondup_dt <= t_ac)
                                and _is_post_award_reopen_row(r, t_ac)
                                for t_ac in ac_dts
                            )
                        elif (stg, stg_kind) == ("other", "terminal"):
                            is_newer_round = any(
                                r_dt >= t_act and (max_nondup_dt is None or (max_nondup_dt <= t_act and r_dt > max_nondup_dt))
                                for t_act in non_term_dts
                            )
                    if is_newer_round:
                        r["is_content_dup"] = False
                        non_dup.append(r)
                    else:
                        r["superseded_reason"] = "content_dup"
                else:
                    non_dup.append(r)
        else:
            by_f_dup: dict[str, list[dict]] = {}
            for r in stg_eligible:
                by_f_dup.setdefault(str(r["fact_id"]), []).append(r)
            win_dup_fid = _best_fact_id(by_f_dup)
            for fid, frows in by_f_dup.items():
                if fid == win_dup_fid:
                    non_dup.extend(frows)
                else:
                    for r in frows:
                        r["superseded_reason"] = "content_dup"

    if not non_dup:
        return out

    lot_max_term_dt: dict[str, datetime] = {}
    for _r in non_dup:
        if str(_r.get("notice_type") or "") in ("termination", "failure"):
            _tdt = _row_valid_pub_dt(_r)
            if _tdt is not None:
                _bk = str(_r.get("lot_key_norm") or "1")
                if _bk not in lot_max_term_dt or _tdt > lot_max_term_dt[_bk]:
                    lot_max_term_dt[_bk] = _tdt

    ac_lots_distinct = {str(r.get("lot_key_norm") or "1") for r in non_dup if r["stage"] in ("award", "contract")}
    has_multi_lot_ac = (
        len(ac_lots_distinct) >= 2
        or any(lk != "1" and not lk.startswith("1::") for lk in ac_lots_distinct)
        or any(int(r.get("fact_lot_count") or 0) >= 2 for r in non_dup if r["stage"] in ("award", "contract"))
    )
    lot_reopen_dt_after_award: dict[str, datetime] = {}
    for _lk in ac_lots_distinct:
        _ac_dts = [
            dt
            for r in non_dup
            if str(r.get("lot_key_norm") or "1") == _lk
            and r["stage"] in ("award", "contract")
            and (dt := _row_valid_pub_dt(r)) is not None
        ]
        if not _ac_dts:
            continue
        _max_ac_dt = max(_ac_dts)
        _ac_lnorms = {
            LotKeyCanonicalizer.canonical_lot_key(str(r.get("lot_name") or ""))
            for r in non_dup
            if str(r.get("lot_key_norm") or "1") == _lk
            and r["stage"] in ("award", "contract")
            and str(r.get("lot_name") or "").strip()
        } - {"", "1", "all"}
        _reopen_dts = []
        for r in non_dup:
            if str(r.get("lot_key_norm") or "1") != _lk:
                continue
            if _lk == "1" and has_multi_lot_ac and extract_explicit_lot_key(str(r.get("title") or ""), None, None) is None:
                continue
            _r_lnorm = LotKeyCanonicalizer.canonical_lot_key(str(r.get("lot_name") or "")) if str(r.get("lot_name") or "").strip() else ""
            if (_lk != "1" or has_multi_lot_ac) and _ac_lnorms and _r_lnorm and _r_lnorm not in ("1", "all") and _r_lnorm not in _ac_lnorms:
                continue
            if _is_post_award_reopen_row(r, _max_ac_dt):
                _reopen_dts.append(_row_valid_pub_dt(r))
        if _reopen_dts:
            _max_reopen_dt = max(d for d in _reopen_dts if d is not None)
            if not any(
                str(r.get("lot_key_norm") or "1") == _lk
                and r["stage"] in ("award", "contract")
                and (dt := _row_valid_pub_dt(r)) is not None
                and dt >= _max_reopen_dt
                for r in non_dup
            ):
                lot_reopen_dt_after_award[_lk] = _max_ac_dt

    # Step 1: Intra-stage deduplication across same (stage_group, effective_lot_bucket) and multi-lot vs whole-project '1' summary.
    by_stage: dict[tuple[str, str], list[dict]] = {}
    for r in non_dup:
        by_stage.setdefault(_stage_group_key(r), []).append(r)

    stage_rep_bucket_by_row: dict[str, str] = {}
    stage_buckets_count_by_stage: dict[str, int] = {}

    for (stg, stg_kind), stg_lines in by_stage.items():
        eff_buckets = _intra_stage_lot_buckets(
            stg_lines,
            block_winner_subbuckets=("1" in lot_max_term_dt or "1" in lot_reopen_dt_after_award),
        )
        stage_winners_by_bucket: dict[str, tuple[str, list[dict]]] = {}
        for bkey, blines in eff_buckets.items():
            by_f: dict[str, list[dict]] = {}
            for r in blines:
                by_f.setdefault(str(r["fact_id"]), []).append(r)
            win_candidates = by_f
            if stg_kind == "normal" and stg in ("award", "contract") and bkey == "1" and len(win_candidates) >= 2:
                multi_lot_fids = {
                    fid
                    for fid in win_candidates
                    if any(
                        obk != "1"
                        and not obk.startswith("1::")
                        and any(str(x["fact_id"]) == fid for x in oblines)
                        for obk, oblines in eff_buckets.items()
                    )
                }
                if multi_lot_fids and len(multi_lot_fids) < len(win_candidates):
                    win_candidates = {fid: win_candidates[fid] for fid in multi_lot_fids}
                else:
                    # Prefer explicit Lot 1 (1包/第1标段) over unlabelled single-lot notice when both land in bkey='1'.
                    exp_lot1_fids = {
                        fid
                        for fid, frows in win_candidates.items()
                        if any(_is_explicit_lot1_name(x.get("lot_name")) for x in frows)
                        or any(extract_explicit_lot_key(str(x.get("title") or ""), None, None) == "1" for x in frows)
                    }
                    if exp_lot1_fids and len(exp_lot1_fids) < len(win_candidates):
                        win_candidates = {fid: win_candidates[fid] for fid in exp_lot1_fids}
            if stg_kind == "normal" and stg in ("award", "contract", "candidate", "tender"):
                _tdt = lot_max_term_dt.get(bkey)
                if _tdt is not None:
                    post_term_f = {
                        fid: frows
                        for fid, frows in by_f.items()
                        if any((dt := _row_valid_pub_dt(x)) is not None and dt > _tdt for x in frows)
                    }
                    if post_term_f and len(post_term_f) < len(by_f):
                        win_candidates = post_term_f
            if stg_kind == "normal" and stg in ("tender", "candidate", "other"):
                _ac_cut = lot_reopen_dt_after_award.get(bkey)
                if _ac_cut is not None:
                    reopen_ac_f = {
                        fid: frows
                        for fid, frows in win_candidates.items()
                        if any(_is_post_award_reopen_row(x, _ac_cut) for x in frows)
                    }
                    if reopen_ac_f and len(reopen_ac_f) < len(win_candidates):
                        win_candidates = reopen_ac_f
                    else:
                        post_ac_f = {
                            fid: frows
                            for fid, frows in win_candidates.items()
                            if any((dt := _row_valid_pub_dt(x)) is not None and dt > _ac_cut for x in frows)
                        }
                        if post_ac_f and len(post_ac_f) < len(win_candidates):
                            win_candidates = post_ac_f
            win_fid = _best_fact_id(win_candidates)
            win_rep_lid = str(sorted(by_f[win_fid], key=lambda x: str(x["line_id"]))[0]["line_id"])
            stage_winners_by_bucket[bkey] = (win_fid, by_f[win_fid])
            for fid, frows in by_f.items():
                for r in frows:
                    if fid == win_fid:
                        r["is_stage_active"] = True
                        stage_rep_bucket_by_row[str(r["line_id"])] = bkey
                    else:
                        r["is_stage_active"] = False
                        r["superseded_reason"] = "same_stage_duplicate"
                        r["superseded_by_line_id"] = win_rep_lid

        # Guard: within the same stage, suppress an unpartitioned whole-project '1' summary ONLY when
        # >=2 explicit non-'1' buckets exist AND '1' is not an explicit Lot 1 (e.g. 第1标段).
        non_default_keys = [bk for bk in stage_winners_by_bucket if bk != "1" and not bk.startswith("1::")]
        if stg_kind == "normal" and "1" in stage_winners_by_bucket and len(non_default_keys) >= 2:
            w1_fid, w1_rows = stage_winners_by_bucket["1"]
            if (
                all(str(r["fact_id"]) == w1_fid for r in w1_rows)
                and not any(_is_explicit_lot1_name(r.get("lot_name")) for r in w1_rows)
                and not any(extract_explicit_lot_key(str(r.get("title") or ""), None, None) == "1" for r in w1_rows)
                and not any(r["fact_id"] == w1_fid for bk in non_default_keys for r in stage_winners_by_bucket[bk][1])
            ):
                w1_amt = sum(_to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny")) for r in w1_rows)
                multi_rows = [r for bk in non_default_keys for r in stage_winners_by_bucket[bk][1]]
                multi_amt = sum(_to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny")) for r in multi_rows)
                w1_has_winner = any(r.get("winner_name") for r in w1_rows)
                multi_has_winner = any(r.get("winner_name") for r in multi_rows)
                w1_winners = {str(r["winner_name"]) for r in w1_rows if r.get("winner_name")}
                multi_winners = {str(r["winner_name"]) for r in multi_rows if r.get("winner_name")}
                is_whole_summary = (
                    (not w1_has_winner and multi_has_winner)
                    or (not w1_has_winner and w1_amt <= 0 and multi_amt > 0)
                    or (
                        w1_amt > 0
                        and multi_amt > 0
                        and multi_amt * Decimal("0.95") <= w1_amt <= multi_amt * Decimal("1.05")
                        and (not w1_has_winner or w1_winners == multi_winners)
                    )
                )
                if is_whole_summary:
                    first_multi_lid = str(sorted(multi_rows, key=lambda x: str(x["line_id"]))[0]["line_id"])
                    for r in w1_rows:
                        r["is_stage_active"] = False
                        r["superseded_reason"] = "same_stage_duplicate"
                        r["superseded_by_line_id"] = first_multi_lid
                        stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                    del stage_winners_by_bucket["1"]

        # Pass A & Pass B: Cross-notice mirror and collapsed-summary award/contract deduplication.
        if stg_kind == "normal" and stg in ("award", "contract") and len(stage_winners_by_bucket) >= 2:
            def _norm_w(val: object) -> str:
                s = str(val or "").strip()
                return (_canon.clean_org_name(s) or s).strip().lower() if s else ""

            def _row_amt(r: dict) -> Decimal:
                return _to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny")).quantize(Decimal("0.01"))

            # Pass A0: Same-notice cloned single-winner rows across distinct lot keys sharing identical (winner, amount).
            clone_groups: dict[tuple[str, str, Decimal], list[tuple[str, list[dict]]]] = {}
            for bkey, (wfid, wrows) in list(stage_winners_by_bucket.items()):
                lead_rows = [
                    r for r in wrows
                    if r.get("is_lead", True)
                    and r.get("winner_name")
                    and _row_amt(r) > 0
                ]
                if len(lead_rows) == 1:
                    lr = lead_rows[0]
                    csig = (
                        wfid,
                        _norm_w(lr.get("winner_name")),
                        _row_amt(lr),
                    )
                    clone_groups.setdefault(csig, []).append((bkey, wrows))
            for grp in clone_groups.values():
                if len(grp) < 2:
                    continue
                def _bucket_item_sig(rows_list: list[dict]) -> tuple[str, str]:
                    lrs = [x for x in rows_list if x.get("is_lead", True)]
                    if not lrs:
                        return ("", "")
                    return (str(lrs[0].get("item_name") or "").strip(), str(lrs[0].get("model_spec") or "").strip())

                ev_refs = {
                    str(x.get("amount_evidence_ref") or "")
                    for _, rows_list in grp
                    for x in rows_list
                    if x.get("is_lead", True)
                }
                item_sigs = {_bucket_item_sig(rows_list) for _, rows_list in grp}
                has_shared_ev = len(ev_refs) == 1 and next(iter(ev_refs)) != ""
                no_distinct_items = len(item_sigs) == 1
                if not (has_shared_ev or no_distinct_items):
                    continue
                grp_sorted = sorted(grp, key=lambda x: (0 if x[0] != "1" else 1, x[0]))
                win_bk, win_rows = grp_sorted[0]
                win_rep_lid = str(sorted(win_rows, key=lambda x: str(x["line_id"]))[0]["line_id"])
                for bk, frows in grp_sorted[1:]:
                    for r in frows:
                        r["is_stage_active"] = False
                        r["superseded_reason"] = "same_stage_duplicate"
                        r["superseded_by_line_id"] = win_rep_lid
                        stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                    stage_winners_by_bucket.pop(bk, None)

            # Pass A: Exact multi-row bucket mirrors across distinct fact_ids (e.g. lot='1' vs lot='2').
            sig_groups: dict[tuple, list[tuple[str, str, list[dict]]]] = {}
            for bkey, (wfid, wrows) in list(stage_winners_by_bucket.items()):
                lead_pairs = tuple(sorted(
                    (_norm_w(r.get("winner_name")), _row_amt(r))
                    for r in wrows
                    if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0
                ))
                if len(lead_pairs) < 2 or len(set(lead_pairs)) < 2:
                    continue
                all_pairs = tuple(sorted(
                    (_norm_w(r.get("winner_name")), _row_amt(r), bool(r.get("is_lead", True)))
                    for r in wrows
                    if r.get("winner_name") and _row_amt(r) > 0
                ))
                sig_groups.setdefault((lead_pairs, all_pairs), []).append((bkey, wfid, wrows))
            for grp in sig_groups.values():
                if len(grp) < 2 or len({fid for _, fid, _ in grp}) < 2:
                    continue
                by_gf: dict[str, list[dict]] = {}
                for _, fid, frows in grp:
                    by_gf.setdefault(fid, []).extend(frows)
                win_fid = _best_fact_id(by_gf)
                win_candidates = sorted((bk for bk, fid, _ in grp if fid == win_fid))
                win_bk = win_candidates[0]
                win_rep_lid = str(sorted(stage_winners_by_bucket[win_bk][1], key=lambda x: str(x["line_id"]))[0]["line_id"])
                for bk, fid, frows in grp:
                    if bk == win_bk:
                        continue
                    for r in frows:
                        r["is_stage_active"] = False
                        r["superseded_reason"] = "same_stage_duplicate"
                        r["superseded_by_line_id"] = win_rep_lid
                        stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                    stage_winners_by_bucket.pop(bk, None)

            # Pass A2: Single-winner unlabelled umbrella bucket ('1::w:*' with no explicit Lot-1 tag)
            # that duplicates an explicit non-'1' lot bucket's exact (winner, amount).
            explicit_lot_by_sig: dict[tuple[str, Decimal], tuple[str, str]] = {}
            for bkey, (_wfid, wrows) in stage_winners_by_bucket.items():
                if bkey == "1" or bkey.startswith("1::"):
                    continue
                lrs = [r for r in wrows if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0]
                if len(lrs) == 1:
                    esig = (_norm_w(lrs[0].get("winner_name")), _row_amt(lrs[0]))
                    explicit_lot_by_sig.setdefault(esig, (bkey, str(lrs[0]["line_id"])))
            if explicit_lot_by_sig:
                for bkey in sorted(list(stage_winners_by_bucket.keys())):
                    if not bkey.startswith("1::w:"):
                        continue
                    _wfid, wrows = stage_winners_by_bucket[bkey]
                    if any(_is_explicit_lot1_name(r.get("lot_name")) for r in wrows):
                        continue
                    if any(extract_explicit_lot_key(str(r.get("title") or ""), None, None) == "1" for r in wrows):
                        continue
                    lrs = [r for r in wrows if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0]
                    if len(lrs) == 1:
                        esig = (_norm_w(lrs[0].get("winner_name")), _row_amt(lrs[0]))
                        if esig in explicit_lot_by_sig:
                            _win_bk, win_rep_lid = explicit_lot_by_sig[esig]
                            for r in wrows:
                                r["is_stage_active"] = False
                                r["superseded_reason"] = "same_stage_duplicate"
                                r["superseded_by_line_id"] = win_rep_lid
                                stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                            stage_winners_by_bucket.pop(bkey, None)

            # Pass B: Collapsed-summary bucket ('1' / '1::...') overlapping >=2 explicit lot (winner, amount) pairs
            # owned by other fact_ids. Preserves any unique Lot-1 winner row not covered by other fact_ids.
            if len(stage_winners_by_bucket) >= 2:
                buckets_by_fid: dict[str, set[str]] = {}
                for bk, (wfid, _) in stage_winners_by_bucket.items():
                    buckets_by_fid.setdefault(wfid, set()).add(bk)
                for bkey in sorted(list(stage_winners_by_bucket.keys())):
                    if not (bkey == "1" or bkey.startswith("1::")):
                        continue
                    entry = stage_winners_by_bucket.get(bkey)
                    if entry is None:
                        continue
                    wfid, wrows = entry
                    if not all(str(r["fact_id"]) == wfid for r in wrows):
                        continue
                    lead_sigs = [
                        (_norm_w(r.get("winner_name")), _row_amt(r))
                        for r in wrows
                        if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0
                    ]
                    if len(set(lead_sigs)) < 2:
                        continue
                    # Map (norm_winner, amount) -> representative line_id from OTHER fact_ids with explicit lots
                    other_lot_rep: dict[tuple[str, Decimal], str] = {}
                    for obk, (ofid, orows) in stage_winners_by_bucket.items():
                        if ofid == wfid:
                            continue
                        is_explicit_other = (obk != "1" and not obk.startswith("1::")) or len(buckets_by_fid.get(ofid, ())) >= 2
                        if not is_explicit_other:
                            continue
                        for r in orows:
                            if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0:
                                sig = (_norm_w(r.get("winner_name")), _row_amt(r))
                                other_lot_rep.setdefault(sig, str(r["line_id"]))
                    overlap_sigs = set(lead_sigs) & set(other_lot_rep.keys())
                    if len(overlap_sigs) < 2:
                        continue
                    # Suppress overlapping lead rows (and any consortium members sharing the same effective_amount_cny)
                    suppressed_amts = {amt for _, amt in overlap_sigs}
                    surviving: list[dict] = []
                    for r in wrows:
                        r_amt = _row_amt(r)
                        r_sig = (_norm_w(r.get("winner_name")), r_amt)
                        if r.get("is_lead", True) and r_sig in overlap_sigs:
                            r["is_stage_active"] = False
                            r["superseded_reason"] = "same_stage_duplicate"
                            r["superseded_by_line_id"] = other_lot_rep[r_sig]
                            stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                        elif not r.get("is_lead", True) and r_amt in suppressed_amts and any(
                            lr.get("is_lead", True) and _row_amt(lr) == r_amt and (_norm_w(lr.get("winner_name")), r_amt) in overlap_sigs
                            for lr in wrows
                        ):
                            r["is_stage_active"] = False
                            r["superseded_reason"] = "same_stage_duplicate"
                            r["superseded_by_line_id"] = next(other_lot_rep[s] for s in overlap_sigs if s[1] == r_amt)
                            stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                        else:
                            surviving.append(r)
                    if surviving:
                        stage_winners_by_bucket[bkey] = (wfid, surviving)
                    else:
                        del stage_winners_by_bucket[bkey]

        stage_buckets_count_by_stage[stg] = len(stage_winners_by_bucket)

    # Step 2: Cross-stage supersession across is_stage_active lines.
    # Rule: an empty contract stub (zero winner_name AND zero amount) never suppresses a substantive award.
    active_stage_lines = [r for r in non_dup if r["is_stage_active"]]

    # Group per effective lot bucket so distinct lot_name='1::...' sections (e.g. multi-subproject EPC awards)
    # supersede cleanly per sublot across award -> contract without collapsing unrelated active sub-lots.
    existing_sublot_buckets = {
        sb
        for r in active_stage_lines
        if (sb := (stage_rep_bucket_by_row.get(str(r["line_id"]), "") or str(r.get("lot_key_norm") or "")))
        and sb.startswith("1::")
    }
    has_sublot_buckets_in_1 = len(existing_sublot_buckets) >= 2
    active_winners_by_fact: dict[str, tuple[str, ...]] = {}
    if has_sublot_buckets_in_1:
        _w_sets: dict[str, set[str]] = {}
        for r in active_stage_lines:
            if r.get("stage") in ("award", "contract"):
                if w := _norm_winner_token(r.get("winner_name")):
                    _w_sets.setdefault(str(r.get("fact_id") or ""), set()).add(w)
        active_winners_by_fact = {fid: tuple(sorted(ws)) for fid, ws in _w_sets.items() if ws}

    def _cross_stage_lot_bucket(r: dict) -> str:
        lk = str(r.get("lot_key_norm") or "1")
        if lk != "1":
            return lk
        if has_sublot_buckets_in_1:
            sb = stage_rep_bucket_by_row.get(str(r["line_id"]), "")
            if sb.startswith("1::"):
                return sb
            lnorm = _norm_lot_name(r.get("lot_name"))
            if len(lnorm) >= 6:
                cand = f"1::{lnorm}"[:256]
                if cand in existing_sublot_buckets:
                    r["lot_key_norm"] = cand
                    return cand
            if r.get("stage") in ("award", "contract"):
                w_toks = active_winners_by_fact.get(str(r.get("fact_id") or ""))
                if w_toks:
                    cand_w = f"1::w:{'+'.join(w_toks)}"[:256]
                    if cand_w in existing_sublot_buckets:
                        r["lot_key_norm"] = cand_w
                        return cand_w
        return "1"

    def _lot_qualifies_as_higher_stage(r: dict, lot_peers: list[dict]) -> bool:
        if r["stage"] == "contract":
            return any(
                bool(p.get("winner_name")) or _to_dec(p.get("lot_amount_cny")) > 0 or _to_dec(p.get("effective_amount_cny")) > 0
                for p in lot_peers
                if p["stage"] == "contract"
            )
        return True

    by_lot: dict[str, list[dict]] = {}
    by_fact: dict[str, list[dict]] = {}
    for r in active_stage_lines:
        by_lot.setdefault(_cross_stage_lot_bucket(r), []).append(r)
        by_fact.setdefault(str(r.get("fact_id") or ""), []).append(r)

    any_fact_multi_lot = any(
        len({_cross_stage_lot_bucket(r) for r in frows}) >= 2
        for fid, frows in by_fact.items()
        if fid
    )
    qualifying_higher_multi_lots = {
        lk
        for lk, lrows in by_lot.items()
        if lk != "1" and any(int(r["stage_rank"]) >= 2 and _lot_qualifies_as_higher_stage(r, lrows) for r in lrows)
    }
    sole_higher_alnum_lot = (
        len(qualifying_higher_multi_lots) == 1
        and not any_fact_multi_lot
        and bool(_ALNUM_LOT_KEY_RE.fullmatch(next(iter(qualifying_higher_multi_lots)).upper()))
    )

    for lk, lrows in by_lot.items():
        term_rows = [r for r in lrows if str(r.get("notice_type") or "") in ("termination", "failure")]
        non_term_rows = [r for r in lrows if str(r.get("notice_type") or "") not in ("termination", "failure")]
        active_eval_rows = lrows

        if term_rows:
            valid_terms = [(dt, r) for r in term_rows if (dt := _row_valid_pub_dt(r)) is not None]
            valid_non_terms = [(dt, r) for r in non_term_rows if (dt := _row_valid_pub_dt(r)) is not None]
            if valid_terms:
                term_dt = max(dt for dt, _ in valid_terms)
                latest_terms = [r for dt, r in valid_terms if dt == term_dt]
                by_term_f: dict[str, list[dict]] = {}
                for r in latest_terms:
                    by_term_f.setdefault(str(r["fact_id"]), []).append(r)
                term_win_fid = _best_fact_id(by_term_f)
                term_win_rows = by_term_f[term_win_fid]
                term_win_lid = str(sorted(term_win_rows, key=lambda x: str(x["line_id"]))[0]["line_id"])
                max_non_term_dt = max((dt for dt, _ in valid_non_terms), default=None)

                term_obs_max = max(
                    (_instant_dt(t.get("observed_at")) for t in latest_terms if _instant_dt(t.get("observed_at")) is not None),
                    default=None,
                )
                term_is_r1 = any(_FIRST_ROUND_TITLE_RE.search(str(t.get("title") or "")) for t in latest_terms)
                has_prior_non_term = any(
                    (dt := _row_valid_pub_dt(x)) is not None and dt < term_dt
                    for x in eligible
                    if str(x.get("notice_type") or "") not in ("termination", "failure")
                    and x.get("stage") in ("tender", "candidate", "award", "contract")
                )
                same_day_rebid_reopen = (
                    term_dt == max_non_term_dt
                    and any(
                        any(is_higher_rebid_round(str(x.get("title") or ""), str(t.get("title") or "")) for t in latest_terms)
                        and (
                            term_is_r1
                            or has_prior_non_term
                            or term_obs_max is None
                            or (x_obs := _instant_dt(x.get("observed_at"))) is None
                            or x_obs >= term_obs_max
                        )
                        for x in eligible
                        if str(x.get("notice_type") or "") not in ("termination", "failure")
                        and x.get("stage") in ("tender", "candidate", "award", "contract")
                        and str(x.get("lot_key_norm") or "1") == lk
                        and _row_valid_pub_dt(x) == term_dt
                    )
                )
                other_lot_has_later_rebid = lk == "1" and any(
                    other_lk != "1"
                    and REBID_TITLE_RE.search(str(orow.get("title") or ""))
                    and (odt := _row_valid_pub_dt(orow)) is not None
                    and odt >= term_dt
                    for other_lk, other_rows in by_lot.items()
                    for orow in other_rows
                )
                same_day_untagged_guard = (
                    term_dt == max_non_term_dt
                    and any(
                        str(r.get("stage") or "") in ("award", "contract")
                        for dt, r in valid_non_terms
                        if dt == term_dt
                    )
                )
                if max_non_term_dt is None or (
                    term_dt >= max_non_term_dt and not same_day_rebid_reopen and not same_day_untagged_guard
                ):
                    # Chronologically terminal ending: keep term_row active (stage='other') so line 1718
                    # safety net never resurrects voided awards, and deactivate all prior lot rows.
                    term_win_lids = {str(r["line_id"]) for r in term_win_rows}
                    for r in term_rows:
                        if str(r["line_id"]) in term_win_lids:
                            r["is_project_active"] = True
                            r["superseded_reason"] = None
                            r["superseded_by_line_id"] = None
                        else:
                            r["is_stage_active"] = False
                            r["is_project_active"] = False
                            r["superseded_reason"] = "same_stage_duplicate"
                            r["superseded_by_line_id"] = term_win_lid
                    for r in non_term_rows:
                        if r["stage"] == "other":
                            r["is_stage_active"] = False
                        r["is_project_active"] = False
                        r["superseded_reason"] = "terminated_or_failed"
                        r["superseded_by_line_id"] = term_win_lid
                    continue

                if same_day_untagged_guard:
                    for r in term_rows:
                        r["is_stage_active"] = False
                        r["is_project_active"] = False
                        r["superseded_reason"] = "other_lot_rebid_or_untagged_same_day"
                        r["superseded_by_line_id"] = None
                    active_eval_rows = non_term_rows
                    term_rows = []
                else:
                    # Newer active Round-2 notice(s) follow the termination/failure.
                    round2_rows = [
                        r for r in non_term_rows
                        if (dt := _row_valid_pub_dt(r)) is not None and dt > term_dt
                    ]
                    if not round2_rows:
                        round2_rows = [r for dt, r in valid_non_terms if dt == max_non_term_dt]
                    round2_ids = {str(r["line_id"]) for r in round2_rows}
                    round2_has_other = any(r["stage"] == "other" for r in round2_rows)
                    for r in non_term_rows:
                        if str(r["line_id"]) not in round2_ids:
                            if r["stage"] == "other":
                                r["is_stage_active"] = False
                            r["is_project_active"] = False
                            r["superseded_reason"] = "terminated_or_failed"
                            r["superseded_by_line_id"] = term_win_lid
                    for r in term_rows:
                        if round2_has_other:
                            r["is_stage_active"] = False
                        r["is_project_active"] = False
                        r["superseded_reason"] = "reopened_next_round"
                    active_eval_rows = round2_rows
            elif non_term_rows:
                # Align undated termination tie-breaking: suppress candidate/tender rows when no
                # valid publication timestamp exists on either side, or when observed_at shows terminal >= non-term.
                t_obs_max = max((_instant_dt(r.get("observed_at")) for r in term_rows if _instant_dt(r.get("observed_at")) is not None), default=None)
                nt_dated = [_row_valid_pub_dt(r) for r in non_term_rows if _row_valid_pub_dt(r) is not None]
                nt_obs_max = max((_instant_dt(r.get("observed_at")) for r in non_term_rows if _instant_dt(r.get("observed_at")) is not None), default=None)
                if not nt_dated and (t_obs_max is not None and (nt_obs_max is None or t_obs_max >= nt_obs_max)):
                    term_win_lids = {str(r["line_id"]) for r in term_win_rows}
                    for r in term_rows:
                        if str(r["line_id"]) in term_win_lids:
                            r["is_project_active"] = True
                            r["superseded_reason"] = None
                            r["superseded_by_line_id"] = None
                        else:
                            r["is_stage_active"] = False
                            r["is_project_active"] = False
                            r["superseded_reason"] = "same_stage_duplicate"
                            r["superseded_by_line_id"] = term_win_lid
                    for r in non_term_rows:
                        if r["stage"] == "other":
                            r["is_stage_active"] = False
                        r["is_project_active"] = False
                        r["superseded_reason"] = "terminated_or_failed"
                        r["superseded_by_line_id"] = term_win_lid
                    continue
                non_term_has_other = any(r["stage"] == "other" for r in non_term_rows)
                for r in term_rows:
                    if non_term_has_other:
                        r["is_stage_active"] = False
                    r["is_project_active"] = False
                    r["superseded_reason"] = "undated_terminal"
                active_eval_rows = non_term_rows

        _ac_cut = lot_reopen_dt_after_award.get(lk)
        if _ac_cut is not None and not (lk == "1" and len(qualifying_higher_multi_lots) >= 2):
            has_newer_ac = any(
                r["stage"] in ("award", "contract")
                and (dt := _row_valid_pub_dt(r)) is not None
                and dt > _ac_cut
                for r in active_eval_rows
            )
            if not has_newer_ac:
                reopen_rows = [
                    r for r in active_eval_rows
                    if (dt := _row_valid_pub_dt(r)) is not None
                    and dt > _ac_cut
                    and r["stage"] not in ("award", "contract")
                ]
                stale_ac_rows = [
                    r for r in active_eval_rows
                    if r["stage"] in ("award", "contract")
                    and ((dt := _row_valid_pub_dt(r)) is None or dt <= _ac_cut)
                ]
                if reopen_rows and stale_ac_rows and any(_is_post_award_reopen_row(r, _ac_cut) for r in reopen_rows):
                    reopen_rep_lid = str(
                        sorted(reopen_rows, key=lambda x: (-int(x["stage_rank"]), str(x["line_id"])))[0]["line_id"]
                    )
                    reopen_ids = {str(r["line_id"]) for r in reopen_rows}
                    for r in active_eval_rows:
                        if str(r["line_id"]) not in reopen_ids:
                            r["is_project_active"] = False
                            r["superseded_reason"] = "reopened_next_round"
                            r["superseded_by_line_id"] = reopen_rep_lid
                    active_eval_rows = reopen_rows

        has_award_in_lot = any(r["stage"] == "award" for r in active_eval_rows)
        has_substantive_contract_in_lot = any(
            r["stage"] == "contract"
            and (bool(r.get("winner_name")) or _to_dec(r.get("lot_amount_cny")) > 0 or _to_dec(r.get("effective_amount_cny")) > 0)
            for r in active_eval_rows
        )

        def _eff_rank(r: dict) -> int:
            rk = int(r["stage_rank"])
            if r["stage"] == "contract" and has_award_in_lot and not has_substantive_contract_in_lot:
                return 1
            return rk

        fact_lot_keys: dict[str, set[str]] = {}
        for _r in active_stage_lines:
            fact_lot_keys.setdefault(str(_r.get("fact_id") or ""), set()).add(str(_r.get("lot_key_norm") or "1"))

        def _row_fact_lot_count(_r: dict) -> int:
            return max(int(_r.get("fact_lot_count") or 1), len(fact_lot_keys.get(str(_r.get("fact_id") or ""), ())))

        has_multilot_award_in_cluster = any(
            _row_fact_lot_count(r) >= 2 and r["stage"] == "award"
            for r in active_stage_lines
        )
        has_explicit_lot1_award = any(
            r["stage"] == "award"
            and (
                _row_fact_lot_count(r) >= 2
                or _is_explicit_lot1_name(r.get("lot_name"))
                or extract_explicit_lot_key(str(r.get("title") or ""), None, None) == "1"
            )
            for r in active_eval_rows
        )
        # Protect a multi-lot or explicit Lot-1 award from being blindly superseded by an unpartitioned
        # single-lot contract|1 whose winner does not match Lot 1 (route it to Step 2b instead).
        protected_lot1_award_ids: set[str] = set()
        deferred_unlabelled_contract_ids: set[str] = set()
        if lk == "1" and (has_multilot_award_in_cluster or has_explicit_lot1_award):
            ml_lot1_awards = [
                r for r in active_eval_rows
                if r["stage"] == "award"
                and (
                    _row_fact_lot_count(r) >= 2
                    or _is_explicit_lot1_name(r.get("lot_name"))
                    or extract_explicit_lot_key(str(r.get("title") or ""), None, None) == "1"
                )
            ]
            unlab_contracts = [
                r for r in active_eval_rows
                if r["stage"] == "contract"
                and _row_fact_lot_count(r) == 1
                and not _is_explicit_lot1_name(r.get("lot_name"))
            ]
            if ml_lot1_awards and unlab_contracts:
                ml_lot1_winners = {
                    _norm_winner_token(str(r.get("winner_name") or ""))
                    for r in ml_lot1_awards
                    if _norm_winner_token(str(r.get("winner_name") or ""))
                }
                for cr in unlab_contracts:
                    cw = _norm_winner_token(str(cr.get("winner_name") or ""))
                    if cw and ml_lot1_winners and cw not in ml_lot1_winners:
                        deferred_unlabelled_contract_ids.add(str(cr["line_id"]))
                if deferred_unlabelled_contract_ids:
                    protected_lot1_award_ids = {str(r["line_id"]) for r in ml_lot1_awards}

        max_rk = max(
            _eff_rank(r)
            for r in active_eval_rows
            if str(r["line_id"]) not in deferred_unlabelled_contract_ids
        )
        # Disjoint multi-lot guard: if award/contract covers >=2 explicit non-'1' lots across the cluster,
        # supersede an unnamed whole-project lower-stage '1' summary (never suppress explicit Lot 1 like 第1标段).
        if (
            lk == "1"
            and (len(qualifying_higher_multi_lots) >= 2 or sole_higher_alnum_lot)
            and max_rk < 2
            and not any(_is_explicit_lot1_name(r.get("lot_name")) for r in active_eval_rows)
        ):
            first_high_row = sorted(
                (r for r in active_stage_lines if _cross_stage_lot_bucket(r) in qualifying_higher_multi_lots and int(r["stage_rank"]) >= 2),
                key=lambda x: (-int(x["stage_rank"]), str(x["line_id"])),
            )[0]
            for r in active_eval_rows:
                r["is_project_active"] = False
                r["superseded_reason"] = (
                    "reopened_next_round"
                    if str(r.get("notice_type") or "") in ("termination", "failure")
                    else "higher_stage"
                )
                r["superseded_by_line_id"] = str(first_high_row["line_id"])
            for r in term_rows:
                if r.get("superseded_reason") == "reopened_next_round" and not r.get("superseded_by_line_id"):
                    r["superseded_by_line_id"] = str(first_high_row["line_id"])
            continue

        winners = [
            r for r in active_eval_rows
            if _eff_rank(r) == max_rk or str(r["line_id"]) in deferred_unlabelled_contract_ids or str(r["line_id"]) in protected_lot1_award_ids
        ]
        rep_win_lid = str(sorted(winners, key=lambda x: str(x["line_id"]))[0]["line_id"])
        for r in active_eval_rows:
            if (
                _eff_rank(r) == max_rk
                or str(r["line_id"]) in deferred_unlabelled_contract_ids
                or str(r["line_id"]) in protected_lot1_award_ids
            ):
                r["is_project_active"] = True
            else:
                r["is_project_active"] = False
                r["superseded_reason"] = (
                    "reopened_next_round"
                    if str(r.get("notice_type") or "") in ("termination", "failure")
                    else "higher_stage"
                )
                r["superseded_by_line_id"] = rep_win_lid
        for r in term_rows:
            if r.get("superseded_reason") == "reopened_next_round" and not r.get("superseded_by_line_id"):
                r["superseded_by_line_id"] = rep_win_lid

    # Cross-lot project-wide terminal cleanup: supersede all active non-terminal rows across lots
    # when a strictly later project-wide termination/failure (lot='1', no explicit lot in title) ends the project.
    # Also preserves single-lot candidate same-day-or-later termination cleanup.
    active_terms_post = [
        r for r in non_dup
        if r["is_project_active"]
        and r["stage"] == "other"
        and str(r.get("notice_type") or "") in ("termination", "failure")
    ]
    if active_terms_post:
        proj_wide_terms = [
            (dt, r)
            for r in active_terms_post
            if str(r.get("lot_key_norm") or "1") == "1"
            and extract_explicit_lot_key(str(r.get("title") or ""), None, None) is None
            and (dt := _row_valid_pub_dt(r)) is not None
        ]
        if proj_wide_terms:
            max_tdt, rep_term = max(proj_wide_terms, key=lambda x: (x[0], str(x[1]["line_id"])))
            term_lid = str(rep_term["line_id"])
            _cst_tz = timezone(timedelta(hours=8))
            term_title = str(rep_term.get("title") or "")
            term_is_r1 = bool(_FIRST_ROUND_TITLE_RE.search(term_title))
            term_obs = _instant_dt(rep_term.get("observed_at"))
            active_non_terms = [
                r for r in non_dup
                if r["is_project_active"] and r["stage"] in ("tender", "candidate", "award", "contract")
            ]
            has_prior_nt = any(
                (dt := _row_valid_pub_dt(r)) is not None and dt < max_tdt
                for r in active_non_terms
            )
            distinct_non_term_lots = {str(r.get("lot_key_norm") or "1") for r in active_non_terms}
            only_single_lot_cand = (
                not any(r["stage"] in ("award", "contract", "tender") for r in active_non_terms)
                and len(distinct_non_term_lots) == 1
            )
            single_lot_cluster = len(distinct_non_term_lots) == 1
            reopened_by_tender_lid: str | None = None
            for r in active_non_terms:
                r_dt = _row_valid_pub_dt(r)
                r_obs = _instant_dt(r.get("observed_at"))
                if r_dt is None:
                    if r["stage"] in ("candidate", "tender") or (
                        r["stage"] == "award" and (term_obs is None or r_obs is None or r_obs <= term_obs)
                    ):
                        r["is_project_active"] = False
                        r["superseded_reason"] = "terminated_or_failed"
                        r["superseded_by_line_id"] = term_lid
                    continue
                same_cst_day = r_dt.astimezone(_cst_tz).date() == max_tdt.astimezone(_cst_tz).date()
                if same_cst_day and is_higher_rebid_round(str(r.get("title") or ""), term_title):
                    obs_blocked = (
                        r_obs is not None
                        and term_obs is not None
                        and r_obs < term_obs
                        and not term_is_r1
                        and not has_prior_nt
                    )
                    if not obs_blocked:
                        reopened_by_tender_lid = str(r["line_id"])
                        continue
                if (
                    max_tdt > r_dt
                    or (r["stage"] == "candidate" and single_lot_cluster and max_tdt >= r_dt)
                    or (only_single_lot_cand and max_tdt >= r_dt)
                ):
                    r["is_project_active"] = False
                    r["superseded_reason"] = "terminated_or_failed"
                    r["superseded_by_line_id"] = term_lid
            if reopened_by_tender_lid is not None:
                for tr in active_terms_post:
                    tr["is_project_active"] = False
                    tr["superseded_reason"] = "reopened_next_round"
                    tr["superseded_by_line_id"] = reopened_by_tender_lid
        else:
            # Fallback: supersede active matching-base-lot tender/candidate/award rows on a strictly
            # later (or same-day candidate / undated) lot-scoped termination/failure.
            active_candidates_post = [
                r for r in non_dup
                if r["is_project_active"] and r["stage"] in ("tender", "candidate", "award")
            ]
            if active_candidates_post:
                term_dated = [(dt, r) for r in active_terms_post if (dt := _row_valid_pub_dt(r)) is not None]
                if term_dated:
                    max_tdt, rep_term = max(term_dated, key=lambda x: (x[0], str(x[1]["line_id"])))
                    term_lid = str(rep_term["line_id"])
                    rep_term_lk = str(rep_term.get("lot_key_norm") or "1")
                    rep_term_explicit_lot = extract_explicit_lot_key(str(rep_term.get("title") or ""), None, None)
                    rep_term_base = LotKeyCanonicalizer.canonical_lot_key(str(rep_term_explicit_lot)) if rep_term_explicit_lot else rep_term_lk
                    _cst_tz = timezone(timedelta(hours=8))
                    rep_term_title = str(rep_term.get("title") or "")
                    reopened_by_tender_lid = None
                    active_tenders_only = [r for r in active_candidates_post if r["stage"] == "tender"]
                    single_tender_lot = len({str(r.get("lot_key_norm") or "1") for r in active_tenders_only}) == 1
                    has_active_ac = any(r["stage"] in ("award", "candidate") for r in active_candidates_post)
                    for r in active_candidates_post:
                        r_lk = str(r.get("lot_key_norm") or "1")
                        r_tlk = extract_explicit_lot_key(str(r.get("title") or ""), None, None)
                        r_tlk_norm = LotKeyCanonicalizer.canonical_lot_key(r_tlk) if r_tlk else None
                        matches_lot = (
                            r_lk == rep_term_base
                            or r_lk.startswith(f"{rep_term_base}::")
                            or r_lk.startswith(f"{rep_term_base}-")
                            or r_tlk_norm == rep_term_base
                        )
                        if r["stage"] == "tender":
                            if has_active_ac or not single_tender_lot:
                                continue
                            if rep_term_explicit_lot is not None and not matches_lot:
                                continue
                        elif not matches_lot:
                            continue
                        t_dt = _row_valid_pub_dt(r)
                        if t_dt is None:
                            if r["stage"] in ("tender", "candidate"):
                                r["is_project_active"] = False
                                r["superseded_reason"] = "terminated_or_failed"
                                r["superseded_by_line_id"] = term_lid
                            continue
                        same_cst_day = t_dt.astimezone(_cst_tz).date() == max_tdt.astimezone(_cst_tz).date()
                        if same_cst_day and is_higher_rebid_round(str(r.get("title") or ""), rep_term_title):
                            reopened_by_tender_lid = str(r["line_id"])
                            continue
                        if max_tdt > t_dt or (r["stage"] == "candidate" and max_tdt >= t_dt):
                            r["is_project_active"] = False
                            r["superseded_reason"] = "terminated_or_failed"
                            r["superseded_by_line_id"] = term_lid
                    if reopened_by_tender_lid is not None:
                        for tr in active_terms_post:
                            tr["is_project_active"] = False
                            tr["superseded_reason"] = "reopened_next_round"
                            tr["superseded_by_line_id"] = reopened_by_tender_lid

    # Post-Step-2 guard: never leave >1 normal (non-terminal) stage='other' row project-active in one cluster.
    active_other_normal = [
        r for r in non_dup
        if r["is_project_active"]
        and r["stage"] == "other"
        and str(r.get("notice_type") or "") not in ("termination", "failure")
    ]
    if len(active_other_normal) > 1:
        by_other_f: dict[str, list[dict]] = {}
        for r in active_other_normal:
            by_other_f.setdefault(str(r["fact_id"]), []).append(r)
        if len(by_other_f) > 1:
            keep_fid = _best_fact_id(by_other_f)
            keep_lid = str(sorted(by_other_f[keep_fid], key=lambda x: str(x["line_id"]))[0]["line_id"])
            for fid, frows in by_other_f.items():
                if fid == keep_fid:
                    continue
                for r in frows:
                    r["is_project_active"] = False
                    r["is_stage_active"] = False
                    r["superseded_reason"] = "same_stage_duplicate"
                    r["superseded_by_line_id"] = keep_lid

    # Step 2b (W1b-1): Absorb active unpartitioned contract|1 lines whose same-winner amount matches
    # the full sum or a unique subset (size >= 1) of active named award lots in the same cluster.
    from .project_lot_ledger import ProjectLotLedger
    from .project_lots import UNPARTITIONED_LOT_KEYS

    _f_lot_keys_2b: dict[str, set[str]] = {}
    for _r in non_dup:
        _f_lot_keys_2b.setdefault(str(_r.get("fact_id") or ""), set()).add(str(_r.get("lot_key_norm") or "1"))
    active_named_awards = [
        r for r in non_dup
        if r["is_project_active"]
        and r["stage"] == "award"
        and (
            str(r.get("lot_key_norm") or "1").strip().lower() not in UNPARTITIONED_LOT_KEYS
            or max(int(r.get("fact_lot_count") or 1), len(_f_lot_keys_2b.get(str(r.get("fact_id") or ""), ()))) >= 2
        )
        and _to_dec(r.get("pro_rata_amount_cny")) > 0
    ]
    if active_named_awards:
        for cr in non_dup:
            if not (cr["is_project_active"] and cr["stage"] == "contract"):
                continue
            cr_lk = str(cr.get("lot_key_norm") or "1").strip().lower()
            if cr_lk not in UNPARTITIONED_LOT_KEYS:
                continue
            cr_win = str(cr.get("winner_name") or "").strip()
            cr_amt = _to_dec(cr.get("pro_rata_amount_cny"))
            if not cr_win or cr_amt <= 0:
                continue
            same_win_awards = [
                ar for ar in active_named_awards
                if str(ar.get("winner_name") or "").strip() == cr_win
            ]
            if not same_win_awards:
                continue
            cand_lids = [str(ar["line_id"]) for ar in same_win_awards]
            amt_map = {str(ar["line_id"]): _to_dec(ar.get("pro_rata_amount_cny")) for ar in same_win_awards}
            if len(same_win_awards) == 1:
                from .project_lot_ledger import _within_tolerance
                if not _within_tolerance(cr_amt, amt_map[cand_lids[0]]):
                    continue
                absorbed = cand_lids
            else:
                absorbed = ProjectLotLedger.match_unnumbered_contract_to_lots(
                    notice_type="contract",
                    notice_amount=cr_amt,
                    candidate_lot_keys=cand_lids,
                    lot_award_amounts=amt_map,
                )
            if absorbed:
                cr["is_project_active"] = False
                cr["superseded_reason"] = "absorbed_by_named_lot"
                cr["superseded_by_line_id"] = absorbed[0]

    if non_dup and not any(r["is_project_active"] for r in non_dup):
        # Defensive safety net: never leave a non-dup cluster with 0 project-active lines.
        for r in active_stage_lines or non_dup:
            r["is_project_active"] = True
            if r["superseded_reason"] == "higher_stage":
                r["superseded_reason"] = None
                r["superseded_by_line_id"] = None

    # Step 3: Preserve independent tender budgets across cross-stage outcome supersession (1 row/lot only).
    tender_budget_rows = [
        r for r in non_dup
        if r["is_stage_active"]
        and r["stage"] == "tender"
        and r.get("is_lead", True)
        and (_to_dec(r.get("budget_cny")) > 0 or _to_dec(r.get("max_price_cny")) > 0)
    ]
    if tender_budget_rows:
        for r in tender_budget_rows:
            r["is_budget_active"] = True
    else:
        seen_budget_fids: set[str] = set()
        for r in sorted((x for x in non_dup if x["is_project_active"]), key=lambda x: str(x["line_id"])):
            fid = str(r["fact_id"])
            if fid in seen_budget_fids:
                continue
            if r.get("is_lead", True) and (_to_dec(r.get("budget_cny")) > 0 or _to_dec(r.get("max_price_cny")) > 0):
                r["is_budget_active"] = True
                seen_budget_fids.add(fid)

    return out
