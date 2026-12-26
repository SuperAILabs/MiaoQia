"""Pure domain extraction for normalized dom_award_lines & dom_award_brand_lines rows.

Dispatches stage classification through `DEFAULT_STAGE_CLASSIFIER` (Chain-of-Responsibility)
and stage-specific row construction through `NoticeLineExtractorFactory` (Strategy + Factory).
Zero SQLAlchemy, psycopg, or kernel imports (import-linter R5 safe).
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_DOWN
import hashlib
import re

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.canon.orgs import _USCC_KEY_RE as _USCC_RE
from miaoqia.sdk.fingerprint import extract_explicit_lot_key

from .lifecycle import is_award_amendment as _lc_is_award_amendment
from .line_extraction_strategies import NoticeLineContext, NoticeLineExtractorFactory
from .notice_projection import (
    MAX_CNY_AMOUNT,
    _cny_decimal,
    _derive_max_price_cny,
    _extract_items_brands,
    _positive_decimal,
    _safe_org_names,
    _text_value,
    _works_bid_floor,
    derive_fallback_project_stage,
    extract_brand_entries,
    extract_notice_current,
    has_rejected_raw_award_amount,
)
from .project_ledger_reducer import is_award_amendment
from .project_lots import LotKeyCanonicalizer
from .stage_classification import DEFAULT_STAGE_CLASSIFIER, StageClassificationInput

__all__ = [
    "EV_ID_RE",
    "award_brand_line_id_for",
    "award_line_id_for",
    "canonical_lot_key",
    "extract_award_brand_lines",
    "extract_award_lines",
    "stage_for_notice_type",
]

_CROCKFORD32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
EV_ID_RE = re.compile(r"^ev_[0-9A-HJKMNP-TV-Z]{26}$")
_HEADER_OR_EXPERT_NOISE_RE = re.compile(
    r"^(?:(?:评标|评审)?专家\s*\d+|招标人代表\s*\d+|综合评估得分|综合评标得分|职务|岗位|姓名|投标人名称|中标人名称|中标候选人名称)$"
)
_EXPLICIT_LOT1_NAME_RE = re.compile(
    r"(?:^|[\s(\[（【\-—_:：])(?:第?\s*0*[1一Ⅰ]\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)|(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)\s*0*[1一ⅠA](?![0-9A-Za-z]))"
)
_HYPHEN_LOT_KEY_RE = re.compile(
    r"(?:[A-Za-z]{1,12}[-_])0*([1-9]\d{0,2})\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项)"
)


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


def _classify_fact_line_stage(fact: dict, *, raw_title: str) -> tuple[str, int]:
    decision = DEFAULT_STAGE_CLASSIFIER.classify(
        StageClassificationInput.from_fact(fact, title_override=raw_title),
        is_award_amend=lambda t, amd_stg, _has_win: (
            _lc_is_award_amendment(fact, title=t) or is_award_amendment(t, amd_stg)
        ),
    )
    return decision.line_stage, decision.line_stage_rank


def stage_for_notice_type(notice_type: str | None) -> tuple[str, int]:
    """Map notice_type into canonical dom_award_lines (stage, stage_rank) via DEFAULT_STAGE_CLASSIFIER."""
    nt = (notice_type or "").strip().lower()
    if not nt:
        return ("other", -1)
    decision = DEFAULT_STAGE_CLASSIFIER.classify(
        StageClassificationInput(notice_type=nt, title=""),
        is_award_amend=lambda _t, _amd_stg, _has_win: False,
    )
    return decision.line_stage, decision.line_stage_rank


def _valid_ev_ref(raw: object) -> str | None:
    if isinstance(raw, dict):
        prov = raw.get("prov")
        raw = prov.get("evidence_ref") if isinstance(prov, dict) else raw.get("evidence_ref")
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
    return _canon.public_org_id_for(pkey) if pkey is not None else None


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
        is_invalid = (
            not cleaned
            or _canon.is_junk_org(cleaned)
            or _canon.is_bare_generic_org_suffix(cleaned)
            or _HEADER_OR_EXPERT_NOISE_RE.match(cleaned)
        )
        if is_invalid and not include_invalid:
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
            skip_bidder_wrapper = (
                "联合体" in rb
                or len(_canon.split_consortium_orgs(rb)) > 1
                or any(rb != mn and mn in rb for mn, _, _ in member_tuples)
            )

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
    uniq = sorted(set(_HYPHEN_LOT_KEY_RE.findall(text_val)))
    return uniq[0] if len(uniq) == 1 else None


def _effective_lot_key_for_notice(
    raw_lot_key: object,
    *,
    total_lots: int,
    title: str,
    project_code: str | None,
    lot_name: str | None,
) -> str:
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


def _resolve_buyer_identity(fact: dict, proj: dict) -> tuple[str | None, str | None, str | None, list[str], list[str]]:
    buyer_name = proj.get("buyer_name")
    buyer_uscc = _clean_uscc(proj.get("buyer_uscc"))
    buyer_org_id = _safe_org_id(buyer_name, buyer_uscc)
    buyer_obj = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    owner_obj = fact.get("project_owner") if isinstance(fact.get("project_owner"), dict) else {}
    buyer_raw_parts = _safe_org_names(buyer_obj) or ([buyer_name] if buyer_name else [])
    buyer_names_list: list[str] = []
    buyer_org_ids_list: list[str] = []
    seen_buyer_ids: set[str] = set()
    for bn in buyer_raw_parts:
        boid = _safe_org_id(bn, buyer_uscc if len(buyer_raw_parts) == 1 else None)
        if boid and boid not in seen_buyer_ids:
            seen_buyer_ids.add(boid)
            buyer_names_list.append(bn)
            buyer_org_ids_list.append(boid)
    owner_uscc = _clean_uscc(owner_obj.get("uscc"))
    owner_parts = _safe_org_names(owner_obj)
    for oname in owner_parts:
        ooid = _safe_org_id(oname, owner_uscc if len(owner_parts) == 1 else None)
        if ooid and ooid not in seen_buyer_ids:
            seen_buyer_ids.add(ooid)
            buyer_names_list.append(oname)
            buyer_org_ids_list.append(ooid)
    if buyer_org_id is None and buyer_org_ids_list:
        buyer_org_id = buyer_org_ids_list[0]
    return buyer_name, buyer_uscc, buyer_org_id, buyer_names_list, buyer_org_ids_list


def _resolve_single_lot_max_price(lots: list[dict], budget_cny: Decimal | None, max_price_cny: Decimal | None) -> Decimal | None:
    if len(lots) != 1 or budget_cny is None:
        return max_price_cny
    lb = _cny_decimal(lots[0].get("budget"))
    lmp = _cny_decimal(lots[0].get("max_price"))
    if lmp is None:
        return max_price_cny
    exceeds_budget = max_price_cny is not None and max_price_cny > budget_cny * Decimal("1.2") and lmp <= budget_cny * Decimal("1.2")
    if exceeds_budget or (lb is not None and budget_cny == lb):
        return lmp
    return max_price_cny


def _build_row_factory(
    *,
    fact_id: str,
    fact_version: int,
    source_id: str,
    notice_type: str,
    project_id: str | None,
    cluster_id: str,
    is_content_dup: bool,
    stage: str,
    stage_rank: int,
    buyer_info: tuple[str | None, str | None, str | None, list[str], list[str]],
    agency_name: str | None,
    notice_brands: list[str],
    title_ev_fallback: str | None,
    proc_cat: str | None,
    categories: list[str],
    region_triple: tuple[str | None, str | None, str | None],
    proj: dict,
    eff_project_stage: str | None,
    pub_at: object,
    obs_at: object,
    rights_tags: list[str],
):
    buyer_name, buyer_uscc, buyer_org_id, buyer_names_list, buyer_org_ids_list = buyer_info
    region_code, province_code, city_code = region_triple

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
        eff_brand_ev = None if not row_brands else (brand_evidence_ref or (title_ev_fallback if notice_brands else None))
        clean_lot_name = (
            lot_name.strip()[:512]
            if isinstance(lot_name, str) and lot_name.strip() and not _canon.is_junk_lot_name(lot_name.strip())
            else None
        )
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
            "lot_name": clean_lot_name,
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
            "primary_brand": row_brands[0] if row_brands else None,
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

    return _make_row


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
    """Extract normalized dom_award_lines rows via `DEFAULT_STAGE_CLASSIFIER` + `NoticeLineExtractorFactory`."""
    proj = extract_notice_current(
        fact,
        source_id=source_id,
        portal_published_on=portal_published_on,
        first_observed_at=first_observed_at,
    )
    fact_id = str(fact["id"])
    fact_version = int(fact["version"])
    notice_type = str(fact.get("notice_type") or "tender")
    raw_title = str((fact.get("title") or {}).get("value") or "") if isinstance(fact.get("title"), dict) else ""
    stage, stage_rank = _classify_fact_line_stage(fact, raw_title=raw_title)

    title = str(proj.get("title") or "")
    lots = [l for l in (fact.get("lots") or ()) if isinstance(l, dict)]
    budget_cny = proj.get("budget_cny")
    max_price_cny = _resolve_single_lot_max_price(lots, budget_cny, _derive_max_price_cny(fact))
    agency_name = (_canon.clean_org_name(fact["agency"].get("name_raw")) or None) if isinstance(fact.get("agency"), dict) else None
    proc_cat = proj.get("procurement_category")
    categories = list(proj.get("categories") or ())
    is_medical = "medical_equipment" in categories or "medical_consumables" in categories
    notice_brands = list(proj.get("brands") or ())
    title_ev_fallback = _valid_ev_ref(fact.get("title"))

    make_row = _build_row_factory(
        fact_id=fact_id,
        fact_version=fact_version,
        source_id=source_id,
        notice_type=notice_type,
        project_id=project_id,
        cluster_id=cluster_id,
        is_content_dup=is_content_dup,
        stage=stage,
        stage_rank=stage_rank,
        buyer_info=_resolve_buyer_identity(fact, proj),
        agency_name=agency_name,
        notice_brands=notice_brands,
        title_ev_fallback=title_ev_fallback,
        proc_cat=proc_cat,
        categories=categories,
        region_triple=_region_hierarchy(proj.get("region_code")),
        proj=proj,
        eff_project_stage=project_stage or proj.get("project_stage") or derive_fallback_project_stage(fact) or None,
        pub_at=published_at_override if isinstance(published_at_override, datetime) else proj["published_at"],
        obs_at=proj["observed_at"],
        rights_tags=list(fact.get("rights_tags") or (f"public:{source_id}",)),
    )
    ctx = NoticeLineContext(
        fact=fact,
        proj=proj,
        fact_id=fact_id,
        fact_version=fact_version,
        source_id=source_id,
        notice_type=notice_type,
        stage=stage,
        stage_rank=stage_rank,
        title=title,
        project_code=proj.get("project_code"),
        proc_cat=proc_cat,
        categories=categories,
        is_medical=is_medical,
        notice_brands=notice_brands,
        lots=lots,
        total_lots=len(lots),
        budget_cny=budget_cny,
        max_price_cny=max_price_cny,
        notice_award_cny=proj.get("award_amount_cny"),
        award_sanitized_rejected=has_rejected_raw_award_amount(fact),
        works_floor=_works_bid_floor(fact, title),
        award_ev_fallback=_valid_ev_ref(fact.get("award_amount")),
        budget_ev_fallback=_valid_ev_ref(fact.get("budget")) or _valid_ev_ref(fact.get("max_price")),
        title_ev_fallback=title_ev_fallback,
        make_row=make_row,
        effective_lot_key=_effective_lot_key_for_notice,
        canonical_lot_key=canonical_lot_key,
        collect_br_members=_collect_br_members,
        extract_member_list=_extract_member_list,
        explicit_item_price_cny=_explicit_item_price_cny,
        item_brand_ev=_item_brand_ev,
        valid_ev_ref=_valid_ev_ref,
        safe_org_id=_safe_org_id,
        split_dec=_split_dec,
    )
    return NoticeLineExtractorFactory.for_stage(stage).extract(ctx)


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


def _index_brand_outcomes_and_lots(
    outcomes: list[dict],
    lots: list[dict],
    *,
    title: str,
    project_code: str | None,
    is_medical: bool,
) -> tuple[
    list[str],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[tuple[str, str], set[str]],
    dict[str, set[str]],
    dict[str, list[str]],
    dict[str, Decimal],
    dict[tuple[str, str], Decimal],
]:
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
            lot.get("lot_key"), total_lots=max(len(lots), 1), title=title, project_code=project_code, lot_name=_text_value(lot.get("name")),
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
                if isinstance(br, dict) and br.get("is_winner") is not False and br.get("result_kind") != "framework_shortlist":
                    for lb in _extract_items_brands(br.get("awarded_items"), is_medical=is_medical, is_awarded=True):
                        brands_by_lot.setdefault(lk_i, set()).add(lb)
                        _add_brand_lot(lb, lk_i)

    return (
        sorted(all_winner_org_ids),
        winners_by_brand,
        winners_by_lot,
        winners_by_brand_lot,
        brands_by_lot,
        lots_by_brand,
        amount_by_lot,
        amount_by_brand_lot,
    )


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
    proj = extract_notice_current(fact, source_id=source_id, portal_published_on=portal_published_on, first_observed_at=first_observed_at)
    brands = list(proj.get("brands") or ())
    if not brands:
        return []

    fact_id = str(fact["id"])
    fact_version = int(fact["version"])
    notice_type = str(fact.get("notice_type") or "tender")
    raw_title = str((fact.get("title") or {}).get("value") or "") if isinstance(fact.get("title"), dict) else ""
    stage, stage_rank = _classify_fact_line_stage(fact, raw_title=raw_title)
    title = str(proj.get("title") or "")
    project_code = proj.get("project_code")
    lots = [l for l in (fact.get("lots") or ()) if isinstance(l, dict)]
    first_lot = lots[0] if lots else {}
    lkey = _effective_lot_key_for_notice(
        first_lot.get("lot_key"), total_lots=max(len(lots), 1), title=title, project_code=project_code, lot_name=_text_value(first_lot.get("name")),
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
        fact, brands=brands, is_medical=is_medical,
        budget_val=float(budget_cny) if budget_cny is not None else None,
        max_price_val=float(max_price_cny) if max_price_cny is not None else None,
        award_val=float(award_cny) if award_cny is not None else None,
        effective_val=float(eff_cny) if eff_cny is not None else None,
        cand_rank1_val=float(cand_r1_cny) if cand_r1_cny is not None else None,
    )
    if not entries:
        return []

    outcomes = outcome_rows if outcome_rows is not None else extract_award_lines(
        fact, source_id=source_id, cluster_id=cluster_id, project_id=project_id,
        is_content_dup=is_content_dup, portal_published_on=portal_published_on,
        first_observed_at=first_observed_at, published_at_override=published_at_override,
    )
    (
        winner_org_ids, winners_by_brand, winners_by_lot, winners_by_brand_lot,
        brands_by_lot, lots_by_brand, amount_by_lot, amount_by_brand_lot,
    ) = _index_brand_outcomes_and_lots(outcomes, lots, title=title, project_code=project_code, is_medical=is_medical)
    multi_winner = len(winner_org_ids) > 1
    buyer_org_id = _safe_org_id(proj.get("buyer_name"), _clean_uscc(proj.get("buyer_uscc")))
    pub_at = published_at_override if isinstance(published_at_override, datetime) else proj["published_at"]
    obs_at = proj["observed_at"]
    rights_tags = list(fact.get("rights_tags") or (f"public:{source_id}",))
    ev_map = _brand_evidence_lookup(fact, is_medical=is_medical, title_ev=_valid_ev_ref(fact.get("title")))
    default_ev = ev_map.get("__default__")
    has_budget = stage == "tender" and not is_content_dup and (budget_cny is not None or max_price_cny is not None)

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
        matching_lots = [lk_m for lk_m, bs in brands_by_lot.items() if brand_name in bs and len(winners_by_lot.get(lk_m, ())) == 1]
        return sorted({w for lk_m in matching_lots for w in winners_by_lot[lk_m]}) if len(matching_lots) == 1 else []

    brand_rows: list[dict] = []
    for ent in entries:
        b = str(ent["brand"])
        b_lots = lots_by_brand.get(b, [])
        weights = [amount_by_brand_lot.get((b, lk_m)) or amount_by_lot.get(lk_m) or Decimal(0) for lk_m in b_lots] if len(b_lots) >= 2 else []
        if len(b_lots) >= 2 and all(w > 0 for w in weights):
            b_sp = _split_dec_weights(_dec_or_none(ent.get("budget_cny")), weights)
            mp_sp = _split_dec_weights(_dec_or_none(ent.get("max_price_cny")), weights)
            aw_sp = _split_dec_weights(_dec_or_none(ent.get("award_amount_cny")), weights)
            ef_sp = _split_dec_weights(_dec_or_none(ent.get("effective_amount_cny")), weights)
            cr_sp = _split_dec_weights(_dec_or_none(ent.get("candidate_rank1_amount_cny")), weights)
            for idx, lk_m in enumerate(b_lots):
                brand_rows.append({
                    "line_id": award_brand_line_id_for(fact_id, lk_m, b),
                    "fact_id": fact_id, "fact_version": fact_version, "source_id": source_id, "notice_type": notice_type,
                    "project_id": project_id, "cluster_id": cluster_id, "is_content_dup": bool(is_content_dup),
                    "lot_key_norm": lk_m, "stage": stage, "stage_rank": stage_rank,
                    "is_stage_active": not bool(is_content_dup), "is_project_active": not bool(is_content_dup), "is_budget_active": has_budget,
                    "brand": b, "attribution_basis": str(ent.get("attribution_basis") or "equal_split"),
                    "buyer_org_id": buyer_org_id, "winner_org_ids": _winner_ids_for(b, lk_m),
                    "budget_cny": b_sp[idx], "max_price_cny": mp_sp[idx], "award_amount_cny": aw_sp[idx],
                    "effective_amount_cny": ef_sp[idx], "candidate_rank1_amount_cny": cr_sp[idx],
                    "brand_evidence_ref": ev_map.get(b) or default_ev,
                    "published_at": pub_at, "observed_at": obs_at, "rights_tags": rights_tags,
                })
            continue

        row_lkey = b_lots[0] if b_lots else lkey
        brand_rows.append({
            "line_id": award_brand_line_id_for(fact_id, row_lkey, b),
            "fact_id": fact_id, "fact_version": fact_version, "source_id": source_id, "notice_type": notice_type,
            "project_id": project_id, "cluster_id": cluster_id, "is_content_dup": bool(is_content_dup),
            "lot_key_norm": row_lkey, "stage": stage, "stage_rank": stage_rank,
            "is_stage_active": not bool(is_content_dup), "is_project_active": not bool(is_content_dup), "is_budget_active": has_budget,
            "brand": b, "attribution_basis": str(ent.get("attribution_basis") or "equal_split"),
            "buyer_org_id": buyer_org_id, "winner_org_ids": _winner_ids_for(b, b_lots[0] if len(b_lots) == 1 else None),
            "budget_cny": _dec_or_none(ent.get("budget_cny")), "max_price_cny": _dec_or_none(ent.get("max_price_cny")),
            "award_amount_cny": _dec_or_none(ent.get("award_amount_cny")), "effective_amount_cny": _dec_or_none(ent.get("effective_amount_cny")),
            "candidate_rank1_amount_cny": _dec_or_none(ent.get("candidate_rank1_amount_cny")),
            "brand_evidence_ref": ev_map.get(b) or default_ev,
            "published_at": pub_at, "observed_at": obs_at, "rights_tags": rights_tags,
        })
    return brand_rows
