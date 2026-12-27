"""Pure projection from a validated INF-PROC tendering.notice fact into structured columns.

Strictly preserves MiaoQia's semantic invariants:
- Missing fields stay None (never fabricated).
- CNY numeric columns only populate when currency == 'CNY' (never converted or inferred from rates).
- Only award-stage or explicitly winning bid_results populate winner_names/winner_usccs.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import math
import re

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.canon.amount_policy import is_specialty_subpackage_title
from miaoqia.sdk.fingerprint import (
    _PUNCT_SPACE_RE as _COLLAPSE_TITLE_STRIP_RE,
    extract_subproject_or_lot_token,
    is_junk_project_code,
)
from miaoqia.sdk.normalize import STRICT_HTML_TAG_RE, clean_project_code_surface, strip_html_tags
from miaoqia.sdk.title_parser import strip_portal_echo_tail
from miaoqia.sdk.zh import parse_multi_lot_money_cny

from .lifecycle import (
    REBID_TITLE_RE as _DEADLINE_REBID_TITLE_RE,
    RESULT_AMEND_TITLE_RE as _RESULT_AMEND_TITLE_RE,
    stage_from_notice_type,
)

_CHINA_TZ = timezone(timedelta(hours=8))

MAX_PROJECT_CODE_CHARS = 128
MAX_PROJECT_CODE_BYTES = 512
MAX_BUYER_NAME_BYTES = 1024
MAX_SEARCH_LIST_ITEMS = 32
MAX_SEARCH_LIST_BYTES = 2048
MAX_NOTICE_RICH_LIST_BYTES = 8192
MAX_SEARCH_TEXT_ITEM_BYTES = 1024
MAX_SEARCH_SCOPE_ITEM_BYTES = 2048
MAX_CNY_AMOUNT = Decimal("50000000000")
_SERVICE_BUDGET_OUTLIER_CNY = Decimal("500000000")
_SMALL_FACILITY_OUTLIER_CNY = Decimal("2000000000")
_MIN_VALID_PUBLISHED_AT = datetime(2010, 1, 1, tzinfo=timezone.utc)
_WANYUAN_TYPO_RE = re.compile(r"\d{7,}(?:\.\d+)?\s*万元")
_UNIT_RATE_PREFIX_RE = re.compile(
    r"(?:(?:(?:年|综合|固定|控制)?单价(?:\s*(?:总价|合计|汇总|总计|小计))?(?:报价)?|费率|下浮率|折扣率|优惠率|让利率|报价率|取费率|收费率|得分|评标得分)(?:\s*[（(][^（()）]{1,12}[）)])?\s*[：:]|(?:单价|下浮|折扣|优惠)\s*[0-9])"
)
_UNIT_RATE_COMPOUND_TOTAL_RE = re.compile(r"单价\s*(?:总价|合计|汇总|总计|小计|报价)")
_EXPLICIT_TOTAL_PRICE_RE = re.compile(r"(?:总价|合计|总报价|中标总价|成交总价)\s*[：:]")
_UNIT_RATE_INLINE_RE = re.compile(
    r"(?:亿元|万元|元|[0-9])\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?:$|[^A-Za-z0-9\u4e00-\u9fff])",
    re.IGNORECASE,
)
_PORTAL_TEST_STUB_TITLE_RE = re.compile(
    r"(?:招标测试|采购测试|测试任务\d+|测试项目[（(]?(?:勿报名|请勿投标|请勿点击)|【测试数据】|测试项目-.*-20\d{6}|^测试[0-9_-]*$)"
)


def is_empty_portal_test_stub(
    title: str | None,
    *,
    buyer_name: str | None = None,
    budget_cny: object = None,
    award_amount_cny: object = None,
) -> bool:
    """Return True strictly for literal portal QA test-stub notices with no buyer, budget, or award."""
    if not isinstance(title, str):
        return False
    t = title.strip()
    if not t:
        return False
    if isinstance(buyer_name, str) and buyer_name.strip():
        return False
    if budget_cny is not None or award_amount_cny is not None:
        return False
    return t in {"测试", "test", "TEST"} or bool(_PORTAL_TEST_STUB_TITLE_RE.search(t))
def _clean_lot_name(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or _canon.is_junk_lot_name(s):
        return None
    return s
from miaoqia.sdk.canon.amount_policy import (
    MACRO_TOTAL_INVESTMENT_RE as _TOTAL_INVEST_RAW_RE,
    MoneySanityPolicy,
    is_implausible_service_budget as _sdk_is_implausible_service_budget,
    should_prefer_max_price as _sdk_should_prefer_max_price,
)
_LOT1_OR_UNIT_RAW_RE = re.compile(r"^\s*(?:标包|包|标段|分包|第)\s*[1一]|单价")
_EMALL_SMALL_ORDER_RE = re.compile(
    r"网上超市|电子卖场|政采云超市|徽采商城|徽采云|商城直购|定点直购|竞价超市|电子商城|网上商城"
)


def _normalize_brand(raw: str, *, is_medical: bool = False) -> str:
    return _canon.normalize_brand(raw, is_medical=is_medical)


def _matching_brands(text: str, *, is_medical: bool = False, strong_only: bool = False) -> list[str]:
    return _canon.extract_brands_from_text(text, is_medical=is_medical, strong_only=strong_only)


def _clean_sme_policy(value: str | None) -> str | None:
    return _canon.clean_sme_policy(value)


def _is_negated_sme_policy(value: str | None) -> bool:
    return _canon.is_negated_sme_policy(value)


def _classify_sme_reserved(raw: str | None) -> bool | None:
    """Deterministically classify whether an SME policy clause reserves procurement strictly for SMEs."""
    return _canon.classify_sme_reserved(raw)


def derive_notice_sme_reserved(fact: object) -> bool | None:
    """Derive notice-level sme_reserved boolean matching extract_search_metadata_fields & Go computeSMEReserved."""
    if not isinstance(fact, dict):
        return None
    cond_sme_vals: set[bool] = set()
    req_sme_vals: set[bool] = set()
    non_elig = fact.get("notice_type") in _STRICT_NON_ELIGIBILITY_NOTICE_TYPES
    for lot in fact.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        if isinstance(lot.get("sme_reserved"), bool):
            cond_sme_vals.add(lot["sme_reserved"])
        cond = lot.get("conditions")
        if isinstance(cond, dict):
            if (sr := _classify_sme_reserved(_text_value(cond.get("sme_policy")))) is not None:
                cond_sme_vals.add(sr)
        if not non_elig:
            for req in lot.get("requirements") or ():
                if isinstance(req, dict):
                    rtext = _text_value(req.get("text"))
                    if rtext and not (
                        is_disqualification_reason_text(rtext)
                        or _canon.is_junk_requirement_text(rtext)
                        or _canon.is_non_eligibility_slot_text(rtext)
                    ):
                        if (rsr := _classify_sme_reserved(rtext)) is not None:
                            req_sme_vals.add(rsr)
    contract = fact.get("contract")
    if isinstance(contract, dict) and isinstance(contract.get("conditions"), dict):
        if (csr := _classify_sme_reserved(_text_value(contract["conditions"].get("sme_policy")))) is not None:
            cond_sme_vals.add(csr)
    if cond_sme_vals:
        return True if True in cond_sme_vals else False
    if req_sme_vals:
        return True if True in req_sme_vals else False
    return None


def _is_junk_brand(value: str | None, *, is_medical: bool = False) -> bool:
    return _canon.is_junk_brand(value, is_medical=is_medical)


def _is_pure_guard_notice(title: str) -> bool:
    return _canon.is_pure_guard_notice(title)


def _is_non_medical_equipment_notice(title: str) -> bool:
    return _canon.is_non_medical_equipment_notice(title)


def _filter_blocked_categories(
    categories: list[str],
    title: str,
    *,
    procurement_category: str | None = None,
) -> list[str]:
    return _canon.filter_blocked_categories(categories, title, procurement_category=procurement_category)


def _is_suppressed_noise_max_price(mp: float | Decimal | None, budget: float | Decimal | None) -> bool:
    """Reject tiny unit-price/doc-fee numbers mistakenly placed in max_price while keeping valid control prices."""
    if mp is None:
        return False
    mp_dec = Decimal(str(mp))
    if mp_dec < Decimal("1000"):
        return True
    if budget is not None and mp_dec < Decimal("10000") and Decimal(str(budget)) >= Decimal("1000000"):
        return True
    return False


def _split_brands_safe(raw: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in raw:
        if ch in ("(", "（"):
            depth += 1
            cur.append(ch)
        elif ch in (")", "）"):
            if depth > 0:
                depth -= 1
            cur.append(ch)
        elif ch in ("、", "，", ",", "；", ";") or (ch in ("/", "／") and depth == 0):
            parts.append("".join(cur))
            cur.clear()
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return parts


def _text_value(obj: object) -> str | None:
    if isinstance(obj, dict):
        v = obj.get("value")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


TERMINAL_PROJECT_STAGES = frozenset({
    "awarded",
    "contracted",
    "accepted",
    "acceptance_failed",
    "partially_accepted",
    "terminated",
    "failed",
})
TERMINAL_DEADLINE_NOTICE_TYPES = frozenset({
    "award",
    "candidate",
    "contract",
    "acceptance",
    "termination",
    "failure",
})


_DEADLINE_ACTIVE_REOPEN_TYPES = frozenset({
    "tender", "prequalification", "inquiry", "consultation",
    "negotiation", "single_source", "framework", "price_limit",
    "amendment", "clarification", "candidate",
})
_DEADLINE_TENDER_STAGE_TYPES = frozenset({
    "tender", "prequalification", "inquiry", "consultation",
    "negotiation", "single_source", "framework", "price_limit",
})


def _has_future_bid_deadline_for(m: dict, ref_dt: datetime) -> bool:
    for lot in m.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        for ddl in lot.get("deadlines") or ():
            if not isinstance(ddl, dict) or ddl.get("type") not in ("bid_submission", "doc_obtain_end"):
                continue
            dt = _instant_dt((ddl.get("at") or {}).get("value") if isinstance(ddl.get("at"), dict) else None)
            if dt is not None and dt > ref_dt:
                return True
    return False


def _active_round_members_for_deadlines(members: list[dict] | tuple[dict, ...]) -> list[dict]:
    """Isolate the active round chronologically so expired Round-1 deadlines never leak after re-tenders."""
    valid = [m for m in members if isinstance(m, dict)]
    if len(valid) <= 1:
        return valid

    def _order_dt(m: dict) -> datetime | None:
        obs = _instant_dt(m.get("observed_at"))
        pub = sanitize_published_at(_instant_dt(m.get("published_at")), obs)
        return pub or obs

    chron = sorted(
        valid,
        key=lambda n: (_order_dt(n) or datetime.max.replace(tzinfo=timezone.utc), str(n.get("id") or "")),
    )
    round_start = 0
    last_term_idx = -1
    last_term_dt: datetime | None = None
    last_term_obs: datetime | None = None
    last_award_dt: datetime | None = None
    last_tender_dt: datetime | None = None
    last_tender_title = ""
    last_tender_is_rebid = False
    seen_tender_discs: set[str] = set()
    for idx, m in enumerate(chron):
        nt = m.get("notice_type")
        mdt = _order_dt(m)
        title = (((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else "").strip()
        is_rebid = bool(_DEADLINE_REBID_TITLE_RE.search(title))
        raw_code = ((m.get("project_code") or {}).get("value") or "").strip() if isinstance(m.get("project_code"), dict) else ""
        disc = extract_subproject_or_lot_token(raw_code or None, title)
        if nt in ("award", "contract", "acceptance") and mdt is not None:
            if last_award_dt is None or mdt > last_award_dt:
                last_award_dt = mdt
        elif nt in ("termination", "failure") and mdt is not None:
            last_term_idx = idx
            last_term_dt = mdt
            last_term_obs = _instant_dt(m.get("observed_at"))
        elif last_term_idx >= 0 and last_term_dt is not None and nt in _DEADLINE_ACTIVE_REOPEN_TYPES and mdt is not None:
            m_obs = _instant_dt(m.get("observed_at"))
            same_day_rebid = bool(
                mdt.date() == last_term_dt.date()
                and is_rebid
                and not (mdt == last_term_dt and m_obs is not None and last_term_obs is not None and m_obs < last_term_obs)
            )
            if mdt > last_term_dt or same_day_rebid:
                round_start = last_term_idx + 1
                last_term_idx = -1
                last_term_dt = None
                last_term_obs = None
                last_award_dt = None
                last_tender_dt = None
                last_tender_title = ""
                last_tender_is_rebid = False
                seen_tender_discs = set()
                if nt in _DEADLINE_TENDER_STAGE_TYPES:
                    last_tender_dt = mdt
                    last_tender_title = title
                    last_tender_is_rebid = is_rebid
                    if disc is not None:
                        seen_tender_discs.add(disc)
                continue
        if nt in _DEADLINE_TENDER_STAGE_TYPES and mdt is not None:
            reopened_after_tender = (
                last_tender_dt is not None
                and is_rebid
                and mdt > last_tender_dt
                and (disc is None or disc in seen_tender_discs)
                and (not last_tender_is_rebid or title != last_tender_title)
            )
            reopened_after_award = (
                last_award_dt is not None
                and mdt > last_award_dt
                and (is_rebid or _has_future_bid_deadline_for(m, last_award_dt))
            )
            if reopened_after_tender or reopened_after_award:
                round_start = idx
                last_term_idx = -1
                last_term_dt = None
                last_award_dt = None
                seen_tender_discs = set()
            last_tender_dt = mdt
            last_tender_title = title
            last_tender_is_rebid = is_rebid
            if disc is not None:
                seen_tender_discs.add(disc)
    return chron[round_start:] or chron


def derive_project_effective_deadlines(
    stage: str | None,
    members: list[dict] | tuple[dict, ...],
    *,
    has_open_lots: bool = False,
) -> dict[str, str]:
    """Compute canonical project-level effective deadlines (RFC3339 UTC) for active non-terminal or partially open projects."""
    if not stage or (stage in TERMINAL_PROJECT_STAGES and not has_open_lots) or not members:
        return {}
    active_members = _active_round_members_for_deadlines(members)
    candidates: list[tuple[object, bool, datetime, str, datetime | None, datetime | None]] = []
    min_dt = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for m in active_members:
        if not isinstance(m, dict) or m.get("notice_type") in TERMINAL_DEADLINE_NOTICE_TYPES:
            continue
        is_amend = m.get("notice_type") in ("amendment", "clarification")
        obs_dt = _instant_dt(m.get("observed_at"))
        pub_dt = sanitize_published_at(_instant_dt(m.get("published_at")), obs_dt)
        sort_dt = pub_dt or obs_dt or min_dt
        bid_sub: datetime | None = None
        doc_end: datetime | None = None
        for lot in m.get("lots") or []:
            if not isinstance(lot, dict):
                continue
            lot_bid_sub: datetime | None = None
            lot_bid_open: datetime | None = None
            lot_doc_end: datetime | None = None
            lot_doc_end_promoted = False
            for ddl in lot.get("deadlines") or []:
                if not isinstance(ddl, dict):
                    continue
                dtype = ddl.get("type")
                at = _instant_dt(ddl.get("at"))
                if at is None or _is_inverted_deadline(at, pub_dt):
                    continue
                if dtype == "bid_submission" and (lot_bid_sub is None or at > lot_bid_sub):
                    lot_bid_sub = at
                elif dtype == "bid_opening" and (lot_bid_open is None or at > lot_bid_open):
                    lot_bid_open = at
                elif dtype == "doc_obtain_end":
                    raw_at = ddl.get("at")
                    end_at = _doc_obtain_end_dt(raw_at)
                    if end_at is not None and not _is_inverted_deadline(end_at, pub_dt) and (lot_doc_end is None or end_at > lot_doc_end):
                        lot_doc_end = end_at
                        lot_doc_end_promoted = _is_day_end_doc_obtain_end(raw_at, at, end_at)
            if lot_bid_sub is None and lot_bid_open is not None:
                lot_bid_sub = lot_bid_open
            lot_doc_end = _clamp_day_doc_obtain_end(lot_doc_end, lot_bid_sub, promoted=lot_doc_end_promoted)
            if lot_bid_sub is not None and (bid_sub is None or (lot_bid_sub > bid_sub if is_amend else lot_bid_sub < bid_sub)):
                bid_sub = lot_bid_sub
            if lot_doc_end is not None and (doc_end is None or (lot_doc_end > doc_end if is_amend else lot_doc_end < doc_end)):
                doc_end = lot_doc_end
        if bid_sub is not None or doc_end is not None:
            candidates.append((sort_dt.astimezone(_CHINA_TZ).date(), is_amend, sort_dt, str(m.get("id") or ""), bid_sub, doc_end))
    if not candidates:
        return {}
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    eff_bid = next((c[4] for c in candidates if c[4] is not None), None)
    eff_doc = next((c[5] for c in candidates if c[5] is not None), None)
    out: dict[str, str] = {}
    if eff_bid is not None:
        out["bid_submission_at"] = eff_bid.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if eff_doc is not None:
        out["doc_obtain_end_at"] = eff_doc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return out


SOURCE_FALLBACK_REGION: dict[str, str] = dict(_canon.load_bundle()["regions"]["source_fallback_regions"])


def effective_region_code(fact: dict, *, source_id: str | None = None, source_key: str | None = None) -> str | None:
    """Resolve authoritative GB/T 2260 region code with single-province/city portal cross-check and fallback."""
    location = fact.get("location")
    raw_code = location.get("code") if isinstance(location, dict) else None
    location_raw = location.get("name_raw") if isinstance(location, dict) else None
    buyer = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    owner = fact.get("project_owner") if isinstance(fact.get("project_owner"), dict) else {}
    brief = fact.get("decision_brief") if isinstance(fact.get("decision_brief"), dict) else {}
    rights_tags = fact.get("rights_tags")
    tags = tuple(rights_tags) if isinstance(rights_tags, (list, tuple)) else ()
    cond_locs: list[str] = []
    for lot in fact.get("lots") or ():
        if not isinstance(lot, dict) or not isinstance(lot.get("conditions"), dict):
            continue
        cond = lot["conditions"]
        for ckey in ("delivery_location", "submission_place", "opening_place"):
            cval = _text_value(cond.get(ckey))
            if cval:
                cond_locs.append(cval)
    return _canon.effective_region_code(
        raw_code,
        source_id=source_id,
        rights_tags=tags,
        location_raw=location_raw,
        buyer_name=buyer.get("name_raw"),
        buyer_uscc=buyer.get("uscc"),
        project_owner_name=owner.get("name_raw"),
        project_owner_uscc=owner.get("uscc"),
        condition_locations=tuple(cond_locs),
        title=_text_value(fact.get("title")),
        brief=brief.get("summary") if isinstance(brief.get("summary"), str) else None,
        project_code=_text_value(fact.get("project_code")),
        notice_code=_text_value(fact.get("notice_code")),
        approval_code=_text_value(fact.get("approval_code")),
        source_key=source_key if isinstance(source_key, str) and source_key else (fact.get("source_key") if isinstance(fact.get("source_key"), str) else None),
    )


def resolve_cluster_finer_region(project: dict, members: Sequence[dict] = ()) -> str | None:
    """Resolve project region, upgrading *0000 to unanimous same-province finer city/district when members agree."""
    base = effective_region_code(project)
    if isinstance(base, str) and len(base) == 6 and base not in ("000000", "100000") and not base.endswith("0000"):
        return base
    candidates: list[str] = []
    seen: set[str] = set()
    for fact in (project, *members):
        if not isinstance(fact, dict):
            continue
        loc = fact.get("location")
        raw_loc_code = _canon.normalize_region_code6(loc.get("code")) if isinstance(loc, dict) else None
        for reg in (raw_loc_code, effective_region_code(fact)):
            if isinstance(reg, str) and len(reg) == 6 and reg not in ("000000", "100000") and reg not in seen:
                seen.add(reg)
                candidates.append(reg)
    target_prov = base[:2] if isinstance(base, str) and len(base) == 6 and base not in ("000000", "100000") else None
    if target_prov is None:
        provs = {c[:2] for c in candidates}
        if len(provs) == 1 and candidates:
            target_prov = next(iter(provs))
    if target_prov is not None:
        finer = [c for c in candidates if c[:2] == target_prov and not c.endswith("0000")]
        prefs = {c[:4] for c in finer}
        if len(prefs) == 1 and finer:
            districts = [c for c in finer if not c.endswith("00")]
            return districts[0] if districts else finer[0]
    return base


def derive_fallback_project_stage(fact: dict) -> str:
    """Derive canonical project_stage from an unlinked notice's own notice_type without fabricating project_id."""
    return stage_from_notice_type(
        fact.get("notice_type"),
        title=_text_value(fact.get("title")) or "",
        acceptance_result=((fact.get("acceptance") or {}).get("result") or ""),
    )


def sanitize_published_at(published_at: datetime | None, observed_at: datetime | None) -> datetime | None:
    """Reject pre-2010 or >observed_at+24h OCR/source year hallucinations so effective_published_at falls back cleanly."""
    if published_at is None or published_at.tzinfo is None:
        return None
    if published_at < _MIN_VALID_PUBLISHED_AT:
        return None
    if observed_at is not None and observed_at.tzinfo is not None and published_at > observed_at + timedelta(hours=24):
        return None
    return published_at


def _coerce_date(value: object) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.astimezone(_CHINA_TZ).date() if value.tzinfo else value.date()
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def resolve_effective_published_at(
    published_at_dt: datetime | None,
    portal_published_on: object,
    first_observed_at: datetime | None,
    observed_at: datetime | None,
) -> tuple[datetime | None, str, bool]:
    """3-tier business-first published_at resolution:
    1. notice_body -> verified instant inside the notice body (estimated=False)
    2. portal_list -> list-page publication date at CST midnight (estimated=False)
    3. observed_fallback -> earliest acquisition observed timestamp (estimated=True)
    """
    # Tier 1 & Tier 2 validate upper-skew (+24h) against observed_at of the notice version
    # (falling back to first_observed_at only when observed_at is absent), matching Go dataplane/authority.
    obs_upper: datetime | None = None
    if observed_at is not None and observed_at.tzinfo is not None:
        obs_upper = observed_at
    elif first_observed_at is not None and first_observed_at.tzinfo is not None:
        obs_upper = first_observed_at

    # Tier 3 fallback prefers earliest acquisition observation timestamp.
    obs_fallback: datetime | None = None
    if first_observed_at is not None and first_observed_at.tzinfo is not None and observed_at is not None and observed_at.tzinfo is not None:
        obs_fallback = min(first_observed_at, observed_at)
    elif first_observed_at is not None and first_observed_at.tzinfo is not None:
        obs_fallback = first_observed_at
    elif observed_at is not None and observed_at.tzinfo is not None:
        obs_fallback = observed_at

    body_dt = sanitize_published_at(published_at_dt, obs_upper)
    if body_dt is not None and obs_upper is not None:
        if body_dt.astimezone(_CHINA_TZ).date() > obs_upper.astimezone(_CHINA_TZ).date():
            body_dt = None
    if body_dt is not None:
        return body_dt, "notice_body", False

    portal_date = _coerce_date(portal_published_on)
    if portal_date is not None:
        portal_dt = datetime(portal_date.year, portal_date.month, portal_date.day, tzinfo=_CHINA_TZ).astimezone(timezone.utc)
        if sanitize_published_at(portal_dt, obs_upper) is not None:
            return portal_dt, "portal_list", False

    if obs_fallback is not None:
        return obs_fallback, "observed_fallback", True
    return None, "observed_fallback", True


def _safe_project_code(obj: object) -> str | None:
    cleaned = _text_value(obj)
    if cleaned is None or "\n" in cleaned or "\r" in cleaned:
        return None
    cleaned = clean_project_code_surface(cleaned)
    if not cleaned or "\n" in cleaned or "\r" in cleaned or STRICT_HTML_TAG_RE.search(cleaned):
        return None
    if len(cleaned) > MAX_PROJECT_CODE_CHARS or len(cleaned.encode("utf-8")) > MAX_PROJECT_CODE_BYTES:
        return None
    return cleaned


def has_junk_project_code(obj: object) -> bool:
    """Return True ONLY when project_code.value is present and non-empty AND fails is_junk_project_code.

    Valid code-less 2A-Safe-v2 projects omit project_code and return False.
    """
    if not isinstance(obj, dict):
        return False
    pc = obj.get("project_code")
    if not isinstance(pc, dict):
        return False
    raw = pc.get("value")
    if not isinstance(raw, str) or not raw.strip():
        return False
    return is_junk_project_code(raw)


def _normalize_org_text(text: str) -> str:
    return _canon.clean_org_name(text)


def _is_junk_org_name(name: str | None) -> bool:
    return _canon.is_junk_org(name) or _canon.is_bare_generic_org_suffix(name)


def _safe_org_name(org: object) -> str | None:
    if not isinstance(org, dict):
        return None
    raw = org.get("name_raw")
    if not isinstance(raw, str):
        return None
    cleaned = _normalize_org_text(raw)
    if _is_junk_org_name(cleaned):
        return None
    return cleaned


def _safe_org_names(org: object) -> list[str]:
    if not isinstance(org, dict):
        return []
    raw = org.get("name_raw")
    if not isinstance(raw, str) or not raw.strip():
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in _canon.split_consortium_orgs(raw):
        cleaned = _normalize_org_text(part)
        if not cleaned or _is_junk_org_name(cleaned):
            continue
        if len(cleaned.encode("utf-8")) > MAX_BUYER_NAME_BYTES:
            continue
        k = cleaned.lower()
        if k not in seen:
            seen.add(k)
            out.append(cleaned)
    if out:
        return out
    cleaned = _normalize_org_text(raw)
    if cleaned and not _is_junk_org_name(cleaned) and len(cleaned.encode("utf-8")) <= MAX_BUYER_NAME_BYTES:
        return [cleaned]
    return []


def _safe_buyer_name(buyer: dict) -> str | None:
    parts = _safe_org_names(buyer)
    return parts[0] if parts else _safe_org_name(buyer)


def _safe_code(obj: object) -> str | None:
    if isinstance(obj, dict):
        return _safe_project_code(obj)
    if isinstance(obj, str):
        cleaned = obj.strip()
        if (
            cleaned
            and "\n" not in cleaned
            and "\r" not in cleaned
            and len(cleaned) <= MAX_PROJECT_CODE_CHARS
            and len(cleaned.encode("utf-8")) <= MAX_PROJECT_CODE_BYTES
        ):
            return cleaned
    return None


def _add_bounded_unique(
    target: list[str],
    seen: set[str],
    budget: list[int],
    value: object,
    *,
    max_items: int = MAX_SEARCH_LIST_ITEMS,
    max_item_bytes: int = MAX_SEARCH_TEXT_ITEM_BYTES,
    max_total_bytes: int = MAX_SEARCH_LIST_BYTES,
) -> None:
    if not isinstance(value, str) or len(target) >= max_items:
        return
    cleaned = value.strip()
    if not cleaned or cleaned in seen:
        return
    size = len(cleaned.encode("utf-8"))
    if size > max_item_bytes or budget[0] + size > max_total_bytes:
        return
    seen.add(cleaned)
    target.append(cleaned)
    budget[0] += size


def _normalize_procurement_category(
    raw_cat: str | None,
    title: str,
    subject_categories: list[str] | tuple[str, ...] = (),
) -> str | None:
    return _canon.normalize_procurement_category(raw_cat, title, subject_categories)


def _is_pure_ancillary_title(title: str) -> bool:
    return _canon.is_pure_ancillary_title(title)


def _is_implausible_service_budget(val: Decimal | None, title: str, max_price: Decimal | None = None) -> bool:
    return _sdk_is_implausible_service_budget(val, title, max_price)


def _is_implausible_small_facility_amount(val: Decimal | None, title: str) -> bool:
    return MoneySanityPolicy.is_implausible_small_facility_amount(val, title)


def _is_implausible_unscaled_works_amount(
    val: Decimal | None,
    raw_obj: object,
    title: str,
    fact: dict | None = None,
) -> bool:
    proc_cat = "works" if (isinstance(fact, dict) and _works_bid_floor(fact, title) is not None) else None
    return MoneySanityPolicy.is_implausible_unscaled_works_amount(
        val,
        _raw_money_text(raw_obj),
        title,
        proc_cat=proc_cat,
    )


def _is_implausible_tiny_unit_rate(val: Decimal | None, title: str, *, allow_emall: bool = True) -> bool:
    """Suppress non-e-mall sub-1000 CNY per-unit prices misclassified as total award/max_price/rank-1 bids."""
    if val is None or not (Decimal(0) < val < Decimal(1000)):
        return False
    if allow_emall and _EMALL_SMALL_ORDER_RE.search(title or ""):
        return False
    return True


def _is_budget_mismatch_tiny_amount(val: Decimal | None, fact: dict) -> bool:
    if val is None or val >= Decimal("10000"):
        return False
    ref = _derive_lot_sum_cny(fact, "budget") or _derive_lot_sum_cny(fact, "max_price")
    return ref is not None and ref >= Decimal("1000000")


def _derive_budget_cny(fact: dict) -> Decimal | None:
    val = _derive_lot_sum_cny(fact, "budget")
    if val is None or val < Decimal(1000):
        return None
    title = strip_html_tags(_text_value(fact.get("title")) or "").strip()
    lots = fact.get("lots")
    if (
        fact.get("budget") is not None
        and isinstance(lots, list)
        and len(lots) == 1
        and isinstance(lots[0], dict)
        and lots[0].get("budget") is not None
    ):
        lb = _cny_decimal(lots[0].get("budget"), allow_multi_lot=True)
        if lb is not None and lb >= Decimal("10000") and (
            (_is_pure_ancillary_title(title) and val >= lb * Decimal("2"))
            or val >= lb * Decimal("10")
        ):
            val = lb
    raw_b = fact.get("budget")
    if raw_b is None and isinstance(lots, list) and len(lots) == 1 and isinstance(lots[0], dict):
        raw_b = lots[0].get("budget")
    raw_b_text = _raw_money_text(raw_b)
    max_price = _derive_lot_sum_cny(fact, "max_price")
    if _is_implausible_service_budget(val, title, max_price) or _is_implausible_small_facility_amount(val, title):
        return None
    pcode = _text_value(fact.get("project_code")) or _text_value(fact.get("notice_code")) or ""
    is_sub_lot_notice = extract_subproject_or_lot_token(pcode, title) is not None or (
        isinstance(lots, list)
        and len(lots) <= 1
        and bool(re.search(r"第.{1,4}[标包段]|(?:标段|分包|标包)[一二三四五六七八九十0-9A-Za-z]+|[一二三四五六七八九十\d]+标段", title))
    )
    if max_price is not None and max_price >= Decimal("10000"):
        raw_mp = fact.get("max_price")
        if raw_mp is None and isinstance(lots, list) and len(lots) == 1 and isinstance(lots[0], dict):
            raw_mp = lots[0].get("max_price")
        if not _LOT1_OR_UNIT_RAW_RE.search(_raw_money_text(raw_mp)):
            if _TOTAL_INVEST_RAW_RE.search(raw_b_text) and val > max_price * Decimal("1.05"):
                return None
            if (_is_pure_ancillary_title(title) or is_specialty_subpackage_title(title)) and val >= max_price * Decimal("2"):
                return None
            if (not isinstance(lots, list) or len(lots) <= 1) and val >= max_price * Decimal("10"):
                return None
    elif (is_sub_lot_notice or is_specialty_subpackage_title(title)) and _TOTAL_INVEST_RAW_RE.search(raw_b_text):
        return None
    elif (is_sub_lot_notice or is_specialty_subpackage_title(title)) and val >= Decimal("500000000"):
        raw_pc = fact.get("procurement_category") or (
            lots[0].get("procurement_category") if isinstance(lots, list) and len(lots) == 1 and isinstance(lots[0], dict) else None
        )
        if raw_pc == "works":
            return None
    if not isinstance(lots, list) or len(lots) <= 1:
        aw = _derive_award_amount_cny(fact)
        if aw is not None and aw >= Decimal("10000") and val >= aw * Decimal("50"):
            return None
    return val


def _derive_max_price_cny(fact: dict) -> Decimal | None:
    mp = _derive_lot_sum_cny(fact, "max_price")
    if mp is None:
        return None
    title = strip_html_tags(_text_value(fact.get("title")) or "").strip()
    if _is_implausible_small_facility_amount(mp, title) or _is_implausible_tiny_unit_rate(mp, title):
        return None
    return mp


def _derive_lot_sum_cny(fact: dict, field: str) -> Decimal | None:
    """Return top-level CNY amount or, if absent (or multi-lot budget exceeds partial top-level budget), sum across lots."""
    allow_multi = field in ("budget", "max_price")
    top_val: Decimal | None = None
    if fact.get(field) is not None:
        top_val = _cny_decimal(fact.get(field), allow_multi_lot=allow_multi)
        if top_val is None:
            # Explicit non-CNY or out-of-bounds top-level amount must never fall through to lot sums.
            return None
    lots = fact.get("lots")
    real_lots = (
        [l for l in lots if isinstance(l, dict) and l.get("lot_key") != "all"]
        if isinstance(lots, list)
        else []
    )
    lot_total: Decimal | None = None
    if real_lots and all(isinstance(l, dict) for l in lots):
        total = Decimal(0)
        count = 0
        valid = True
        for lot in real_lots:
            val = _cny_decimal(lot.get(field), allow_multi_lot=allow_multi)
            if val is None:
                valid = False
                break
            total += val
            count += 1
        if valid and count > 0:
            lot_total = total
    if top_val is not None:
        if field == "budget" and lot_total is not None and len(real_lots) >= 2 and lot_total > top_val:
            return lot_total
        return top_val
    return lot_total


def _quantize_cny(dec: Decimal | None) -> float | None:
    if dec is None or dec < Decimal(0) or dec > MAX_CNY_AMOUNT:
        return None
    quantized = dec.quantize(Decimal("0.01"))
    if quantized > MAX_CNY_AMOUNT:
        return None
    return float(quantized)


_ORG_KEYWORD_SUFFIXES = ("医院", "大学", "学院", "局", "委", "办", "政府", "事务所", "代理", "咨询")
_STRICT_NON_ELIGIBILITY_NOTICE_TYPES = frozenset({
    "candidate", "contract", "acceptance", "termination", "failure",
})
is_disqualification_reason_text = _canon.is_disqualification_reason_text
def _owner_brands_exact_or_branch(org: object, *, allow_branch_strip: bool = False) -> tuple[str, ...]:
    if not isinstance(org, dict):
        return ()
    raw = org.get("name_raw")
    return _canon.owner_brands_exact_or_branch(raw if isinstance(raw, str) else None, allow_branch_strip=allow_branch_strip)


def _collect_brand_mask_orgs(fact: dict, *, haystack: str | None = None) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    seen_raw: set[str] = set()

    def _add_org_variants(org: object, *, filter_by_haystack: bool = False) -> None:
        if not isinstance(org, dict):
            return
        raw = org.get("name_raw")
        candidates: list[str] = []
        cleaned = ""
        if isinstance(raw, str) and raw.strip():
            raw_s = raw.strip()
            if raw_s in seen_raw:
                return
            if filter_by_haystack and haystack is not None:
                if len(raw_s) < 4 or raw_s[:4] not in haystack:
                    seen_raw.add(raw_s)
                    return
            seen_raw.add(raw_s)
            candidates.append(raw_s)
            cleaned = _canon.clean_org_name(raw_s)
            if cleaned:
                candidates.append(cleaned)
                for alias in _canon.expand_org_aliases(cleaned):
                    candidates.append(alias)
        if not cleaned:
            safe = _safe_buyer_name(org)
            if safe:
                candidates.append(safe)
        for cand in candidates:
            s = cand.strip()
            if len(s) >= 4 and s not in seen:
                seen.add(s)
                names.append(s)

    for field in ("buyer", "agency", "project_owner"):
        _add_org_variants(fact.get(field))
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        br_list = lot.get("bid_results") or []
        filter_br = haystack is not None and len(br_list) > 30
        for br in br_list:
            if not isinstance(br, dict):
                continue
            _add_org_variants(br.get("bidder"), filter_by_haystack=filter_br)
            for cm in br.get("consortium_members") or []:
                _add_org_variants(cm, filter_by_haystack=filter_br)
        for win in lot.get("winners") or []:
            if isinstance(win, dict):
                _add_org_variants(win.get("bidder"))
                for cm in win.get("consortium_members") or []:
                    _add_org_variants(cm)
        cand_list = lot.get("candidates") or []
        filter_cand = haystack is not None and len(cand_list) > 30
        for cand_b in cand_list:
            if isinstance(cand_b, dict):
                _add_org_variants(cand_b.get("bidder"), filter_by_haystack=filter_cand)
                for cm in cand_b.get("consortium_members") or []:
                    _add_org_variants(cm, filter_by_haystack=filter_cand)
    contract = fact.get("contract")
    if isinstance(contract, dict):
        _add_org_variants(contract.get("supplier"))

    names.sort(key=len, reverse=True)
    return tuple(names)


def collect_canonical_brands_from_parts(
    *,
    raw_brand_parts: list[str] | tuple[str, ...] = (),
    item_names: list[str] | tuple[str, ...] = (),
    raw_model_parts: list[str] | tuple[str, ...] = (),
    is_medical: bool = False,
) -> tuple[list[str], list[str]]:
    """Canonicalize Tier-A brands and Tier-C specs identically for notice projection and per-winner dossier isolation."""
    brands_out: list[str] = []
    seen_b: set[str] = set()
    specs_out: list[str] = []
    seen_s: set[str] = set()

    def _push_brand(b: str) -> None:
        if b and b not in seen_b:
            seen_b.add(b)
            brands_out.append(b)

    for part in raw_brand_parts:
        cls = _canon.classify_brand(part, is_medical=is_medical)
        if cls.tier == "A" and cls.canonical:
            _push_brand(cls.canonical)
        elif cls.tier == "C":
            for parent in _canon.extract_brands_from_text(part, is_medical=is_medical, strong_only=False):
                _push_brand(parent)
            if inferred := _canon.infer_brand_from_model(part, is_medical=is_medical):
                _push_brand(inferred)
            cleaned_c = _canon.normalize_brand(part, is_medical=is_medical)
            if cleaned_c and cleaned_c not in seen_s:
                seen_s.add(cleaned_c)
                specs_out.append(cleaned_c)
        elif isinstance(part, str) and part.strip().endswith(("公司", "厂")):
            for parent in _canon.extract_brands_from_text(part, is_medical=is_medical, strong_only=False):
                _push_brand(parent)
    for iname in item_names:
        found_in_name = False
        for parent in _canon.extract_brands_from_text(iname, is_medical=is_medical, strong_only=True):
            _push_brand(parent)
            found_in_name = True
        if not found_in_name and (inferred := _canon.infer_brand_from_model(iname, is_medical=is_medical)):
            _push_brand(inferred)
    for m_val in raw_model_parts:
        found_in_model = False
        for parent in _canon.extract_brands_from_text(m_val, is_medical=is_medical, strong_only=True):
            _push_brand(parent)
            found_in_model = True
        if not found_in_model and (inferred := _canon.infer_brand_from_model(m_val, is_medical=is_medical)):
            _push_brand(inferred)
    if not is_medical and "富士施乐" in brands_out and "富士" in brands_out:
        brands_out = [b for b in brands_out if b != "富士"]
    return brands_out, specs_out


def _extract_items_brands(items: object, *, is_medical: bool = False, is_awarded: bool = True) -> list[str]:
    """Extract canonical Tier-A brands from a list of awarded/contract or requirement items."""
    if not isinstance(items, list) or not items:
        return []
    raw_brand_parts: list[str] = []
    item_names: list[str] = []
    raw_model_parts: list[str] = []
    brand_key = "brand" if is_awarded else "brand_required"
    model_key = "model" if is_awarded else "model_required"
    for item in items:
        if not isinstance(item, dict):
            continue
        if iname := _text_value(item.get("name")):
            item_names.append(iname)
        if bval := _text_value(item.get(brand_key)):
            raw_brand_parts.extend(_split_brands_safe(bval))
        mfr_obj = item.get("manufacturer")
        if isinstance(mfr_obj, dict) and isinstance(mfr_obj.get("name_raw"), str) and mfr_obj["name_raw"].strip():
            raw_brand_parts.extend(_split_brands_safe(mfr_obj["name_raw"].strip()))
        if mval := _text_value(item.get(model_key)):
            raw_model_parts.append(mval)
    brands_out, _ = collect_canonical_brands_from_parts(
        raw_brand_parts=raw_brand_parts,
        item_names=item_names,
        raw_model_parts=raw_model_parts,
        is_medical=is_medical,
    )
    return brands_out


def extract_awarded_item_brands(awarded_items: object, *, is_medical: bool = False) -> list[str]:
    """Extract canonical Tier-A brands for a single bid_result's awarded_items list."""
    return _extract_items_brands(awarded_items, is_medical=is_medical, is_awarded=True)


def _mask_org_names(text: str, org_names: tuple[str, ...]) -> str:
    if not text or not org_names:
        return text
    masked = text
    for name in org_names:
        if name in masked:
            masked = masked.replace(name, " ")
    return masked


def _is_org_brand_keyword(kw: str, org_names: tuple[str, ...]) -> bool:
    if not kw:
        return True
    if any(kw == o or kw in o for o in org_names):
        return True
    return kw.endswith(_ORG_KEYWORD_SUFFIXES)


derive_it_subcategory_tags = _canon.derive_it_subcategory_tags

def derive_trading_system(
    fact: dict,
    *,
    source_id: str | None = None,
    procurement_category: str | None = None,
) -> str | None:
    """Deterministically delegate trading_system derivation to shared Canon rules (zero-fabrication)."""
    sid = (source_id or "").strip()
    if not sid:
        for rt in (fact.get("rights_tags") or ()):
            if isinstance(rt, str) and rt.startswith("public:") and len(rt) > 7:
                sid = rt[7:].strip()
                break
    return _canon.derive_trading_system(
        fact.get("trading_system") if isinstance(fact.get("trading_system"), str) else None,
        source_id=sid or None,
        project_code=_safe_project_code(fact.get("project_code")),
        method=fact.get("method") if isinstance(fact.get("method"), str) else None,
        procurement_category=procurement_category or (
            fact.get("procurement_category") if isinstance(fact.get("procurement_category"), str) else None
        ),
        title=_text_value(fact.get("title")),
        buyer_name=_safe_buyer_name(fact.get("buyer")),
    )


def extract_search_metadata_fields(fact: dict, *, source_id: str | None = None) -> dict:
    """Extract cleaned structured search metadata from a notice or procurement_project fact.

    Reuses the exact same CNY, winner, category, and deadline derivations as
    ``extract_notice_current`` so OpenSearch and ``dom_proc_notices_current`` stay aligned.
    """
    extra_identifiers: list[str] = []
    seen_ids: set[str] = set()
    for candidate in (
        _safe_code(fact.get("notice_code")),
        _safe_code(fact.get("project_code")),
        _safe_code(fact.get("approval_code")),
    ):
        _add_unique(extra_identifiers, seen_ids, candidate)

    buyer = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    agency = fact.get("agency") if isinstance(fact.get("agency"), dict) else {}
    project_owner = fact.get("project_owner") if isinstance(fact.get("project_owner"), dict) else {}
    single_source = fact.get("single_source_supplier") if isinstance(fact.get("single_source_supplier"), dict) else {}
    for org in (buyer, agency, project_owner, single_source):
        _add_unique(extra_identifiers, seen_ids, _safe_code(org.get("uscc")))

    winner_names: list[str] = []
    seen_winner_names: set[str] = set()
    winner_usccs: list[str] = []
    seen_winner_usccs: set[str] = set()
    ranked_candidates: list[tuple[int, list[str]]] = []
    categories: list[str] = []
    seen_categories: set[str] = set()
    observed_at_dt = _instant_dt(fact.get("observed_at"))
    published_at_dt = sanitize_published_at(_instant_dt(fact.get("published_at")), observed_at_dt)
    eff_pub_for_deadline = published_at_dt or observed_at_dt
    bid_submission_at: datetime | None = None
    doc_obtain_end_at: datetime | None = None

    lot_names: list[str] = []
    seen_lot_names: set[str] = set()
    lot_names_bytes = [0]
    item_names: list[str] = []
    seen_item_names: set[str] = set()
    item_names_bytes = [0]
    item_specs: list[str] = []
    seen_item_specs: set[str] = set()
    item_specs_bytes = [0]
    brands: list[str] = []
    seen_brands: set[str] = set()
    brands_bytes = [0]
    requirements: list[str] = []
    seen_requirements: set[str] = set()
    requirements_bytes = [0]
    scopes: list[str] = []
    seen_scopes: set[str] = set()
    scopes_bytes = [0]
    sme_policies: list[str] = []
    seen_sme_policies: set[str] = set()
    sme_policies_bytes = [0]
    evaluation_methods: list[str] = []
    seen_eval_methods: set[str] = set()
    lot_proc_categories: set[str] = set()
    catalog_proc_categories: set[str] = set()
    consortium_vals: set[bool] = set()
    auth_vals: set[bool] = set()
    cond_sme_vals: set[bool] = set()
    req_sme_vals: set[bool] = set()

    for sc in fact.get("subject_categories") or []:
        if isinstance(sc, dict):
            cat = sc.get("category")
            if isinstance(cat, dict):
                _add_unique(categories, seen_categories, cat.get("code"))

    raw_item_names: list[str] = []
    seen_raw_item_names: set[str] = set()
    raw_brand_parts: list[str] = []
    raw_model_parts: list[str] = []
    aw_brand_parts: list[str] = []
    aw_item_names: list[str] = []
    aw_model_parts: list[str] = []

    def _collect_item_fields(item: dict, *, is_awarded: bool) -> None:
        item_name_val = _text_value(item.get("name"))
        if item_name_val and item_name_val not in seen_raw_item_names:
            seen_raw_item_names.add(item_name_val)
            raw_item_names.append(item_name_val)
        _add_bounded_unique(item_names, seen_item_names, item_names_bytes, item_name_val)
        _add_bounded_unique(item_specs, seen_item_specs, item_specs_bytes, _text_value(item.get("spec")))
        if is_awarded:
            brand_val = _text_value(item.get("brand"))
            model_val = _canon.clean_model_surface(_text_value(item.get("model")))
            if item_name_val:
                aw_item_names.append(item_name_val)
            if model_val:
                aw_model_parts.append(model_val)
        else:
            brand_val = _text_value(item.get("brand_required"))
            model_val = _canon.clean_model_surface(_text_value(item.get("model_required")))
        if model_val:
            _add_bounded_unique(item_specs, seen_item_specs, item_specs_bytes, model_val)
            raw_model_parts.append(model_val)
        if brand_val:
            parts = _split_brands_safe(brand_val)
            raw_brand_parts.extend(parts)
            if is_awarded:
                aw_brand_parts.extend(parts)
        mfr_obj = item.get("manufacturer")
        if isinstance(mfr_obj, dict) and isinstance(mfr_obj.get("name_raw"), str) and mfr_obj["name_raw"].strip():
            m_parts = _split_brands_safe(mfr_obj["name_raw"].strip())
            raw_brand_parts.extend(m_parts)
            if is_awarded:
                aw_brand_parts.extend(m_parts)
        for cat in item.get("categories") or []:
            if isinstance(cat, dict):
                code_val = cat.get("code")
                _add_unique(categories, seen_categories, code_val)
                if cat.get("scheme") == "gov-procurement-catalog" and isinstance(code_val, str):
                    pcat_mapped, subj_mapped = _canon.classify_catalog_code(code_val)
                    if pcat_mapped:
                        catalog_proc_categories.add(pcat_mapped)
                    for sc_mapped in subj_mapped:
                        _add_unique(categories, seen_categories, sc_mapped)

    def _collect_conditions(cond: object) -> None:
        if not isinstance(cond, dict):
            return
        _add_bounded_unique(
            scopes, seen_scopes, scopes_bytes, _text_value(cond.get("scope")),
            max_item_bytes=MAX_SEARCH_SCOPE_ITEM_BYTES,
        )
        raw_sme = _text_value(cond.get("sme_policy"))
        sme_res = _classify_sme_reserved(raw_sme)
        if sme_res is not None:
            cond_sme_vals.add(sme_res)
        sme_val = _clean_sme_policy(raw_sme)
        if sme_val and not _is_negated_sme_policy(sme_val):
            _add_bounded_unique(sme_policies, seen_sme_policies, sme_policies_bytes, sme_val)

    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        _add_bounded_unique(lot_names, seen_lot_names, lot_names_bytes, _clean_lot_name(_text_value(lot.get("name"))))
        lcat = lot.get("procurement_category")
        if isinstance(lcat, str) and lcat.strip():
            lot_proc_categories.add(lcat.strip())
        eval_m = lot.get("evaluation_method")
        if isinstance(eval_m, str) and eval_m.strip():
            _add_unique(evaluation_methods, seen_eval_methods, eval_m)
        if isinstance(lot.get("consortium_allowed"), bool):
            consortium_vals.add(lot["consortium_allowed"])
        lot_auth_reqs = [
            _text_value(r.get("text")) or ""
            for r in (lot.get("requirements") or ())
            if isinstance(r, dict) and r.get("kind") == "authorization" and _text_value(r.get("text"))
        ]
        if isinstance(lot.get("authorization_required"), bool):
            if lot["authorization_required"] is False or not lot_auth_reqs or _canon.extract_oem_auth_required(lot_auth_reqs)[0]:
                auth_vals.add(lot["authorization_required"])
        for item in lot.get("items") or []:
            if isinstance(item, dict):
                _collect_item_fields(item, is_awarded=False)
        if fact.get("notice_type") not in _STRICT_NON_ELIGIBILITY_NOTICE_TYPES:
            if not isinstance(lot.get("consortium_allowed"), bool):
                conds_l = lot.get("conditions")
                if isinstance(conds_l, dict):
                    if (ca := _derive_consortium_from_text(_text_value(conds_l.get("consortium_terms")))) is not None:
                        consortium_vals.add(ca)
            for req in lot.get("requirements") or []:
                if isinstance(req, dict):
                    rtext = _text_value(req.get("text"))
                    if rtext and (
                        is_disqualification_reason_text(rtext)
                        or _canon.is_junk_requirement_text(rtext)
                        or _canon.is_non_eligibility_slot_text(rtext)
                    ):
                        continue
                    _add_bounded_unique(requirements, seen_requirements, requirements_bytes, rtext)
                    if rtext:
                        if not isinstance(lot.get("consortium_allowed"), bool):
                            if (ca := _derive_consortium_from_text(rtext)) is not None:
                                consortium_vals.add(ca)
                        if (rsme := _classify_sme_reserved(rtext)) is not None:
                            req_sme_vals.add(rsme)
                    if req.get("kind") == "authorization" and rtext:
                        oem_req, has_sig = _canon.extract_oem_auth_required((rtext,))
                        if has_sig and oem_req:
                            auth_vals.add(True)
                    grade = _text_value(req.get("grade_required"))
                    if grade and (not rtext or grade not in rtext):
                        _add_bounded_unique(requirements, seen_requirements, requirements_bytes, grade)
        _collect_conditions(lot.get("conditions"))
        is_amend_notice = fact.get("notice_type") in ("amendment", "clarification")
        is_solicitation_or_amend = fact.get("notice_type") in (
            "tender", "consultation", "inquiry", "negotiation", "comparison",
            "prequalification", "single_source", "amendment", "clarification",
        )
        lot_bid_sub: datetime | None = None
        lot_bid_open: datetime | None = None
        lot_doc_end: datetime | None = None
        lot_doc_end_promoted = False
        for ddl in lot.get("deadlines") or []:
            if not isinstance(ddl, dict):
                continue
            dtype = ddl.get("type")
            raw_at = _instant_dt(ddl.get("at"))
            at = _doc_obtain_end_dt(ddl.get("at")) if dtype == "doc_obtain_end" else raw_at
            if at is None or _is_inverted_deadline(at, eff_pub_for_deadline, body_published=(published_at_dt is not None)):
                continue
            if dtype == "bid_submission" and (lot_bid_sub is None or at > lot_bid_sub):
                lot_bid_sub = at
            elif dtype == "bid_opening" and (lot_bid_open is None or at > lot_bid_open):
                lot_bid_open = at
            elif dtype == "doc_obtain_end" and (lot_doc_end is None or at > lot_doc_end):
                lot_doc_end = at
                raw_ddl_at = ddl.get("at")
                lot_doc_end_promoted = _is_day_end_doc_obtain_end(raw_ddl_at, raw_at, at)
        if lot_bid_sub is None and is_solicitation_or_amend and lot_bid_open is not None:
            lot_bid_sub = lot_bid_open
        lot_doc_end = _clamp_day_doc_obtain_end(lot_doc_end, lot_bid_sub, promoted=lot_doc_end_promoted)
        if lot_bid_sub is not None and (bid_submission_at is None or (lot_bid_sub > bid_submission_at if is_amend_notice else lot_bid_sub < bid_submission_at)):
            bid_submission_at = lot_bid_sub
        if lot_doc_end is not None and (doc_obtain_end_at is None or (lot_doc_end > doc_obtain_end_at if is_amend_notice else lot_doc_end < doc_obtain_end_at)):
            doc_obtain_end_at = lot_doc_end
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            stage = br.get("stage")
            if (
                (stage == "award" and br.get("is_winner") is not False and br.get("result_kind") != "framework_shortlist")
                or br.get("is_winner") is True
            ):
                _collect_bid_result_orgs(br, winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)
            elif stage == "candidate":
                c_names: list[str] = []
                _collect_bid_result_orgs(br, c_names, set(), [], set())
                if c_names:
                    rank = br.get("rank")
                    ranked_candidates.append((rank if isinstance(rank, int) and rank > 0 else (1 << 30), c_names))
            for aitem in br.get("awarded_items") or []:
                if isinstance(aitem, dict):
                    _collect_item_fields(aitem, is_awarded=True)
        for win in lot.get("winners") or []:
            if isinstance(win, dict):
                _collect_bid_result_orgs(win, winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)
                for aitem in win.get("awarded_items") or []:
                    if isinstance(aitem, dict):
                        _collect_item_fields(aitem, is_awarded=True)
        for cand in lot.get("candidates") or []:
            if isinstance(cand, dict):
                c_names: list[str] = []
                _collect_bid_result_orgs(cand, c_names, set(), [], set())
                if c_names:
                    rank = cand.get("rank")
                    ranked_candidates.append((rank if isinstance(rank, int) and rank > 0 else (1 << 30), c_names))

    contract = fact.get("contract")
    if isinstance(contract, dict):
        if fact.get("notice_type") == "contract":
            _collect_org(contract.get("supplier"), winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)
        _collect_conditions(contract.get("conditions"))
        for citem in contract.get("items") or []:
            if isinstance(citem, dict):
                _collect_item_fields(citem, is_awarded=True)

    acceptance = fact.get("acceptance")
    if isinstance(acceptance, dict):
        _add_bounded_unique(
            scopes, seen_scopes, scopes_bytes, _text_value(acceptance.get("scope")),
            max_item_bytes=MAX_SEARCH_SCOPE_ITEM_BYTES,
        )

    for uscc in winner_usccs:
        _add_unique(extra_identifiers, seen_ids, _safe_code(uscc))

    out: dict = {}
    if extra_identifiers:
        out["extra_identifiers"] = extra_identifiers[:64]

    title_str = strip_html_tags(_text_value(fact.get("title")) or "").strip()
    org_mask_names = _collect_brand_mask_orgs(fact, haystack=f"{title_str} {' '.join(raw_item_names)}")
    masked_cat_title = _mask_org_names(title_str, org_mask_names) if org_mask_names else title_str
    categories = _filter_blocked_categories(categories, title_str)
    if (
        "security_weak_current" in categories
        and masked_cat_title != title_str
        and "security_weak_current" not in _canon.classify_title_subject_categories(masked_cat_title)
        and "security_weak_current" in _canon.classify_title_subject_categories(title_str)
    ):
        categories = [c for c in categories if c != "security_weak_current"]

    raw_proc_cat = fact.get("procurement_category")
    if not (isinstance(raw_proc_cat, str) and raw_proc_cat.strip()):
        if len(lot_proc_categories) == 1:
            raw_proc_cat = next(iter(lot_proc_categories))
        elif len(catalog_proc_categories) == 1:
            raw_proc_cat = next(iter(catalog_proc_categories))
    norm_proc_cat = _normalize_procurement_category(raw_proc_cat, title_str, categories)
    if norm_proc_cat is not None:
        out["procurement_category"] = norm_proc_cat

    for key in ("method",):
        val = fact.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()
    if (
        ("method" not in out or out["method"] in ("comparison", "inquiry", "other", "direct"))
        and _EMALL_SMALL_ORDER_RE.search(title_str)
    ):
        out["method"] = "e_mall"
    ts_fact = {**fact, "method": out["method"]} if "method" in out else fact
    ts_val = derive_trading_system(ts_fact, source_id=source_id, procurement_category=norm_proc_cat)
    if ts_val:
        out["trading_system"] = ts_val

    categories = _canon.reconcile_notice_categories(
        categories,
        title_str,
        procurement_category=norm_proc_cat,
        masked_title=masked_cat_title,
        max_cats=64,
    )
    if not categories and norm_proc_cat != "works":
        title_fb_cats: list[str] = []
        seen_fb: set[str] = set()
        for code in _canon.classify_title_subject_categories(masked_cat_title):
            if code not in seen_fb:
                seen_fb.add(code)
                title_fb_cats.append(code)
        fb_cats: list[str] = list(title_fb_cats)
        if not fb_cats:
            fallback_items: list[str] = []
            for lot in fact.get("lots") or ():
                if not isinstance(lot, dict):
                    continue
                for it in lot.get("items") or ():
                    if isinstance(it, dict) and (nm := _text_value(it.get("name"))):
                        fallback_items.append(nm)
                for br in lot.get("bid_results") or ():
                    if isinstance(br, dict):
                        for ai in br.get("awarded_items") or ():
                            if isinstance(ai, dict) and (nm := _text_value(ai.get("name"))):
                                fallback_items.append(nm)
                for win in lot.get("winners") or ():
                    if isinstance(win, dict):
                        for ai in win.get("awarded_items") or ():
                            if isinstance(ai, dict) and (nm := _text_value(ai.get("name"))):
                                fallback_items.append(nm)
            if isinstance(contract, dict):
                for ci in contract.get("items") or ():
                    if isinstance(ci, dict) and (nm := _text_value(ci.get("name"))):
                        fallback_items.append(nm)
            for ft in fallback_items:
                for code in _canon.classify_title_subject_categories(ft):
                    if code not in seen_fb:
                        seen_fb.add(code)
                        fb_cats.append(code)
            if (
                "medical_equipment" in fb_cats
                and "medical_consumables" in fb_cats
                and re.search(r"(?:设备采购|医疗设备|检验设备|仪器)", title_str)
                and not re.search(r"(?:耗材|试剂|敷料|耗品)", title_str)
            ):
                fb_cats = [c for c in fb_cats if c != "medical_consumables"]
        if not fb_cats:
            _MED_BRANDS = frozenset({"迈瑞", "联影", "GE医疗", "西门子医疗", "飞利浦医疗", "美敦力", "迈克生物", "新产业", "迪瑞", "卡尔史托斯"})
            probe_brands, _ = collect_canonical_brands_from_parts(
                raw_brand_parts=raw_brand_parts,
                item_names=raw_item_names,
                raw_model_parts=raw_model_parts,
                is_medical=True,
            )
            if any(b in _MED_BRANDS for b in probe_brands):
                fb_cats.append("medical_equipment")
        if fb_cats:
            categories = _filter_blocked_categories(fb_cats, title_str, procurement_category=norm_proc_cat)
    if categories:
        out["categories"] = categories[:64]
        final_proc_cat = _normalize_procurement_category(norm_proc_cat, title_str, out["categories"])
        if final_proc_cat is not None and final_proc_cat != norm_proc_cat:
            norm_proc_cat = final_proc_cat
            out["procurement_category"] = norm_proc_cat
            ts_val2 = derive_trading_system(ts_fact, source_id=source_id, procurement_category=norm_proc_cat)
            if ts_val2:
                out["trading_system"] = ts_val2

    buyer_parts = _safe_org_names(buyer)
    if buyer_parts:
        out["buyer"] = buyer_parts[0]
        if len(buyer_parts) > 1:
            out["buyers"] = buyer_parts[:16]
    for key, org in (
        ("agency", agency),
        ("project_owner", project_owner),
        ("single_source_supplier", single_source),
    ):
        name = _safe_org_name(org)
        if name:
            out[key] = name

    # Enforce a shared per-notice rich-list UTF-8 byte ceiling (8192 B) across winners and all
    # business-text lists so a 32-notice export page stays safely within the 1 MiB transport budget
    # under ensure_ascii=True CJK escaping. Prioritize highest-signal fields first.
    notice_rich_bytes = 0

    def _fit_list(values: list[str], *, max_items: int, max_field_bytes: int, max_item_bytes: int) -> list[str]:
        nonlocal notice_rich_bytes
        fitted: list[str] = []
        field_bytes = 0
        for item in values:
            if len(fitted) >= max_items:
                break
            size = len(item.encode("utf-8"))
            if size > max_item_bytes:
                continue
            if field_bytes + size > max_field_bytes or notice_rich_bytes + size > MAX_NOTICE_RICH_LIST_BYTES:
                continue
            fitted.append(item)
            field_bytes += size
            notice_rich_bytes += size
        return fitted

    is_medical = "medical_equipment" in categories or "medical_consumables" in categories
    masked_title = _mask_org_names(title_str, org_mask_names)
    if masked_title.strip():
        for parent in _canon.extract_brands_from_text(masked_title, is_medical=is_medical, strong_only=True):
            _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
    canon_brands, canon_specs = collect_canonical_brands_from_parts(
        raw_brand_parts=raw_brand_parts,
        item_names=raw_item_names,
        raw_model_parts=raw_model_parts,
        is_medical=is_medical,
    )
    for parent in canon_brands:
        _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
    for parent in _owner_brands_exact_or_branch(fact.get("single_source_supplier"), allow_branch_strip=True):
        _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
    contract_obj = fact.get("contract")
    if isinstance(contract_obj, dict):
        for parent in _owner_brands_exact_or_branch(contract_obj.get("supplier"), allow_branch_strip=True):
            _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        for br in lot.get("bid_results") or []:
            if isinstance(br, dict) and (br.get("is_winner") is True or (br.get("stage") == "award" and br.get("is_winner") is not False)):
                for parent in _owner_brands_exact_or_branch(br.get("bidder"), allow_branch_strip=True):
                    _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
        for br in lot.get("winners") or []:
            if isinstance(br, dict) and br.get("is_winner") is not False:
                for parent in _owner_brands_exact_or_branch(br.get("bidder"), allow_branch_strip=True):
                    _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
    for cleaned_c in canon_specs:
        _add_bounded_unique(item_specs, seen_item_specs, item_specs_bytes, cleaned_c)
    # Wave 16C: search_keywords and decision_brief remain searchable via query.text and NEVER enter brands.
    search_kw_values = [
        sk["keyword"].strip() for sk in (fact.get("search_keywords") or [])
        if isinstance(sk, dict) and isinstance(sk.get("keyword"), str) and sk["keyword"].strip()
    ]
    merged_semantic_tags: list[str] = list(
        derive_it_subcategory_tags(title_str, item_names, categories, norm_proc_cat)
    )
    if any(tok in title_str for tok in ("特许经营", "投资人招标", "社会资本方", "PPP项目")):
        merged_semantic_tags.append("特许经营/投资人")
    seen_sem_tags: set[str] = set(merged_semantic_tags)
    for st in (fact.get("semantic_tags") or []):
        if isinstance(st, dict) and isinstance(st.get("tag"), str) and st["tag"].strip():
            sv = st["tag"].strip()
            if sv not in seen_sem_tags:
                seen_sem_tags.add(sv)
                merged_semantic_tags.append(sv)
    if any("综合评分" in t or "综合评估" in t for t in merged_semantic_tags):
        _add_unique(evaluation_methods, seen_eval_methods, "comprehensive_scoring")
    if any("最低评标价" in t or "最低投标价" in t for t in merged_semantic_tags):
        _add_unique(evaluation_methods, seen_eval_methods, "lowest_price")
    eff_winner_names = list(winner_names)
    if (
        fact.get("notice_type") == "single_source"
        and isinstance(single_source, dict)
        and isinstance(single_source.get("name_raw"), str)
        and single_source["name_raw"].strip()
    ):
        eff_winner_names.append(single_source["name_raw"].strip())
    awarded_item_brands, _ = collect_canonical_brands_from_parts(
        raw_brand_parts=aw_brand_parts,
        item_names=aw_item_names,
        raw_model_parts=aw_model_parts,
        is_medical=is_medical,
    )
    is_maintenance = any(k in title_str for k in ("维保", "维修", "保养", "保修", "运维", "维护"))
    brands = _canon.filter_oem_single_winner_brands(
        brands,
        winner_names=eff_winner_names,
        awarded_item_brands=awarded_item_brands,
        is_maintenance=is_maintenance,
    )
    if not is_medical and "富士施乐" in brands and "富士" in brands:
        brands = [b for b in brands if b != "富士"]

    candidate_names: list[str] = []
    seen_candidate_names: set[str] = set()
    for _, names_list in sorted(ranked_candidates, key=lambda pair: pair[0]):
        for cname in names_list:
            if cname not in seen_candidate_names:
                seen_candidate_names.add(cname)
                candidate_names.append(cname)

    safe_winners = _fit_list(winner_names, max_items=64, max_field_bytes=2048, max_item_bytes=MAX_BUYER_NAME_BYTES)
    if safe_winners:
        out["winners"] = safe_winners

    safe_candidates = _fit_list(candidate_names, max_items=64, max_field_bytes=2048, max_item_bytes=MAX_BUYER_NAME_BYTES)
    if safe_candidates:
        out["candidates"] = safe_candidates

    funding = _text_value(fact.get("funding_source"))
    if funding and len(funding.encode("utf-8")) <= MAX_PROJECT_CODE_BYTES:
        out["funding_source"] = funding

    for key, values, f_cap, i_cap in (
        ("brands", brands, 1024, 512),
        ("search_keywords", search_kw_values, 1536, 128),
        ("semantic_tags", merged_semantic_tags, 512, 128),
        ("flexible_attributes", [
            f"{fa['key'].strip()}: {fa['value'].strip()}"
            for fa in (fact.get("flexible_attributes") or [])
            if isinstance(fa, dict) and isinstance(fa.get("key"), str) and isinstance(fa.get("value"), str)
            and fa["key"].strip() and fa["value"].strip()
        ], 1024, 256),
        ("item_names", item_names, 2048, MAX_SEARCH_TEXT_ITEM_BYTES),
        ("lot_names", lot_names, 1024, MAX_SEARCH_TEXT_ITEM_BYTES),
        ("requirements", requirements, 2048, MAX_SEARCH_TEXT_ITEM_BYTES),
        ("scopes", scopes, 2048, MAX_SEARCH_SCOPE_ITEM_BYTES),
        ("sme_policies", sme_policies, 1024, MAX_SEARCH_TEXT_ITEM_BYTES),
        ("item_specs", item_specs, 1024, MAX_SEARCH_TEXT_ITEM_BYTES),
    ):
        fitted = _fit_list(values, max_items=MAX_SEARCH_LIST_ITEMS, max_field_bytes=f_cap, max_item_bytes=i_cap)
        if fitted:
            out[key] = fitted

    brief = fact.get("decision_brief")
    if isinstance(brief, dict) and isinstance(brief.get("summary"), str) and brief["summary"].strip():
        btext = " ".join(brief["summary"].split()).strip()
        encoded_b = btext.encode("utf-8")
        if len(encoded_b) > 1536:
            btext = encoded_b[:1536].decode("utf-8", errors="ignore").strip()
        if btext:
            out["decision_brief"] = btext

    if evaluation_methods:
        out["evaluation_methods"] = evaluation_methods[:16]

    if consortium_vals:
        out["consortium_allowed"] = True if True in consortium_vals else False
    if auth_vals:
        out["authorization_required"] = True if True in auth_vals else False
    if cond_sme_vals:
        out["sme_reserved"] = True if True in cond_sme_vals else False
    elif req_sme_vals:
        out["sme_reserved"] = True if True in req_sme_vals else False

    amounts = extract_fact_amounts_cny(fact, norm_proc_cat=norm_proc_cat)
    out.update(amounts)
    budget_val = amounts.get("budget_cny")
    max_price_val = amounts.get("max_price_cny")
    award_val = amounts.get("award_amount_cny")
    effective_val = amounts.get("effective_amount_cny")
    cand_rank1_val = amounts.get("candidate_rank1_amount_cny")
    rank1_cands = derive_rank1_candidates(fact)
    if rank1_cands:
        safe_rank1 = _fit_list(rank1_cands, max_items=16, max_field_bytes=1024, max_item_bytes=MAX_BUYER_NAME_BYTES)
        if safe_rank1:
            out["rank1_candidates"] = safe_rank1
    raw_bid_entries = extract_bid_entries(fact)
    if raw_bid_entries:
        bid_entries: list[dict] = []
        bid_bytes = 0
        for entry in raw_bid_entries:
            if len(bid_entries) >= 16:
                break
            bsize = len(entry["bidder_name"].encode("utf-8")) + 48
            if bid_bytes + bsize > 1536 or notice_rich_bytes + bsize > MAX_NOTICE_RICH_LIST_BYTES:
                continue
            bid_entries.append(entry)
            bid_bytes += bsize
            notice_rich_bytes += bsize
        if bid_entries:
            out["bid_entries"] = bid_entries

    if out.get("brands"):
        raw_brand_entries = extract_brand_entries(
            fact,
            brands=out["brands"],
            is_medical=is_medical,
            budget_val=budget_val,
            max_price_val=max_price_val,
            award_val=award_val,
            effective_val=effective_val,
            cand_rank1_val=cand_rank1_val,
        )
        if raw_brand_entries:
            brand_entries: list[dict] = []
            brand_bytes = 0
            for entry in raw_brand_entries:
                if len(brand_entries) >= 16:
                    break
                esize = len(entry["brand"].encode("utf-8")) + 96
                if brand_bytes + esize > 2048:
                    continue
                brand_entries.append(entry)
                brand_bytes += esize
            if brand_entries:
                out["brand_entries"] = brand_entries

    if bid_submission_at is not None and bid_submission_at.tzinfo is not None:
        out["bid_submission_at"] = bid_submission_at
    if doc_obtain_end_at is not None and doc_obtain_end_at.tzinfo is not None:
        out["doc_obtain_end_at"] = doc_obtain_end_at

    return out


def _collapse_norm_title(raw: object) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = strip_portal_echo_tail(s)
    # Strip trailing notice-type suffixes using shared fingerprint pattern.
    from miaoqia.sdk.fingerprint import _CORE_TITLE_STAGE_SUFFIX_RE

    for _ in range(2):
        nxt = _CORE_TITLE_STAGE_SUFFIX_RE.sub("", s).strip()
        if nxt == s or len(nxt) < 4:
            break
        s = nxt
    return _COLLAPSE_TITLE_STRIP_RE.sub("", s).lower()


def _timeline_winner_keys_and_amount(m: dict) -> tuple[frozenset[str], Decimal | None]:
    wkeys: set[str] = set()
    for wn in m.get("winner_names") or ():
        nk = _COLLAPSE_TITLE_STRIP_RE.sub("", str(wn or "")).lower()
        if nk:
            wkeys.add(nk)
    for lot in m.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        for br in lot.get("bid_results") or ():
            if isinstance(br, dict) and br.get("is_winner") is not False:
                nm = _text_value((br.get("bidder") or {}).get("name_raw")) if isinstance(br.get("bidder"), dict) else None
                nk = _COLLAPSE_TITLE_STRIP_RE.sub("", str(nm or "")).lower()
                if nk:
                    wkeys.add(nk)
        for win in lot.get("winners") or ():
            if isinstance(win, dict) and win.get("is_winner") is not False:
                nm = _text_value((win.get("bidder") or {}).get("name_raw")) if isinstance(win.get("bidder"), dict) else _text_value(win.get("name_raw"))
                nk = _COLLAPSE_TITLE_STRIP_RE.sub("", str(nm or "")).lower()
                if nk:
                    wkeys.add(nk)
    if isinstance(m.get("contract"), dict) and isinstance(m["contract"].get("supplier"), dict):
        nm = _text_value(m["contract"]["supplier"].get("name_raw"))
        nk = _COLLAPSE_TITLE_STRIP_RE.sub("", str(nm or "")).lower()
        if nk:
            wkeys.add(nk)
    aw_amt = _cny_decimal(m.get("award_amount")) or _cny_decimal(m.get("award_amount_cny"))
    if aw_amt is None and isinstance(m.get("contract"), dict):
        aw_amt = _cny_decimal(m["contract"].get("amount"))
    return frozenset(wkeys), aw_amt


def _timeline_award_notices_conflict(
    nt: str,
    w1: frozenset[str],
    a1: Decimal | None,
    w2: frozenset[str],
    a2: Decimal | None,
) -> bool:
    if nt not in ("award", "contract", "candidate"):
        return False
    if w1 and w2 and w1.isdisjoint(w2):
        return True
    if a1 is not None and a2 is not None and a1 > 0 and a2 > 0:
        hi = max(a1, a2)
        if abs(a1 - a2) > max(Decimal("1.0"), hi * Decimal("0.005")):
            return True
    return False


def collapsed_project_notice_count(members: Sequence[dict]) -> int:
    """Mirror Go dataplane.go timelineCollapseIndex: collapse exact/72h-near/is_content_dup mirrors."""
    if not members:
        return 1
    seen_ids: set[str] = set()
    groups: list[tuple[str, str, str, datetime | None, bool, str, frozenset[str], Decimal | None]] = []
    for m in members:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if isinstance(mid, str) and mid:
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
        nt = str(m.get("notice_type") or "").strip()
        tv = m.get("title")
        if isinstance(tv, dict):
            tv = tv.get("value")
        norm_title = _collapse_norm_title(tv)
        lot_keys: set[str] = set()
        m_lots = m.get("lots")
        if isinstance(m_lots, list):
            for lt in m_lots:
                if isinstance(lt, dict):
                    lk = str(lt.get("lot_key") or "").strip().lower()
                    if lk and lk not in ("1", "all"):
                        lot_keys.add(lk)
        lot_sig = "+".join(sorted(lot_keys))
        pub_raw = m.get("published_at")
        if isinstance(pub_raw, dict):
            pub_raw = pub_raw.get("value")
        ts = pub_raw if isinstance(pub_raw, datetime) else _instant_dt(pub_raw)
        if ts is None:
            obs_raw = m.get("observed_at") or m.get("recorded_at")
            ts = obs_raw if isinstance(obs_raw, datetime) else _instant_dt(obs_raw)
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        is_dup = bool(m.get("is_content_dup"))
        cid = str(m.get("cluster_id") or "").strip()
        wkeys, aw_amt = _timeline_winner_keys_and_amount(m)
        matched = False
        for g_nt, g_lot, g_title, g_ts, g_dup, g_cid, g_wkeys, g_amt in groups:
            if not nt or g_nt != nt or g_lot != lot_sig:
                continue
            if _timeline_award_notices_conflict(nt, wkeys, aw_amt, g_wkeys, g_amt):
                continue
            same_title = len(norm_title) >= 4 and norm_title == g_title
            near_72h = (
                same_title
                and ts is not None
                and g_ts is not None
                and abs((ts - g_ts).total_seconds()) <= 72 * 3600
            )
            auth_dup = (is_dup or g_dup) and (same_title or bool(cid and cid == g_cid))
            if near_72h or auth_dup:
                matched = True
                break
        if not matched:
            groups.append((nt, lot_sig, norm_title, ts, is_dup, cid, wkeys, aw_amt))
    return max(1, len(groups))


def _raw_money_text(obj: object) -> str:
    return str(obj.get("raw") or "") if isinstance(obj, dict) else ""


_MALFORMED_ZERO_DECIMAL_RE = re.compile(
    r"(?<=\d)(?:\s+\.\s*(?=\d)|\.\s+(?=\d)|\.[0-9]+\r?\n[ \t]*(?=\d)|\.00\.00(?=\s*(?:亿元|万元|元|\(|（|$)))"
)


def _fmt_cny(v: Decimal) -> str:
    s = format(v.normalize(), "f")
    return s.rstrip("0").rstrip(".") or "0" if "." in s else s


def repair_spaced_decimal_money(m: dict | None) -> dict | None:
    """Repair malformed-zero CNY money dicts whose parsed value fell back to 0 (e.g. '925047800 .00元')."""
    if not isinstance(m, dict) or m.get("currency") != "CNY" or not isinstance(m.get("raw"), str):
        return m
    try:
        cur_val = Decimal(str(m.get("value")))
    except (InvalidOperation, TypeError):
        return m
    if cur_val != Decimal(0) or not _MALFORMED_ZERO_DECIMAL_RE.search(m["raw"]):
        return m
    repaired = _cny_decimal(m)
    if repaired is not None and repaired > Decimal(0):
        return {**m, "value": _fmt_cny(repaired)}
    return m


def repair_fact_money_fields(obj: object) -> object:
    """Copy-on-write repair of malformed-zero CNY money dicts anywhere inside a fact payload."""
    if isinstance(obj, dict):
        if "value" in obj and "currency" in obj and "raw" in obj:
            repaired_leaf = repair_spaced_decimal_money(obj)
            if repaired_leaf is not None and repaired_leaf is not obj:
                return repaired_leaf
        updated: dict | None = None
        for k, v in obj.items():
            nv = repair_fact_money_fields(v)
            if nv is not v:
                if updated is None:
                    updated = dict(obj)
                updated[k] = nv
        return updated if updated is not None else obj
    if isinstance(obj, list):
        updated_list: list | None = None
        for idx, item in enumerate(obj):
            ni = repair_fact_money_fields(item)
            if ni is not item:
                if updated_list is None:
                    updated_list = list(obj)
                updated_list[idx] = ni
        return updated_list if updated_list is not None else obj
    return obj


def _cny_decimal(obj: object, *, allow_multi_lot: bool = False) -> Decimal | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("currency") != "CNY":
        return None
    raw = obj.get("value")
    if not isinstance(raw, str) or not raw.strip():
        return None
    raw_text = obj.get("raw")
    val: Decimal | None = None
    if allow_multi_lot and isinstance(raw_text, str):
        val = parse_multi_lot_money_cny(raw_text)
    if val is None:
        try:
            val = Decimal(raw.strip())
        except InvalidOperation:
            return None
    if val == Decimal(0) and isinstance(raw_text, str) and _MALFORMED_ZERO_DECIMAL_RE.search(raw_text):
        from miaoqia.sdk.zh import parse_money
        repaired = parse_money(raw_text)
        if repaired is not None and repaired[1] == "CNY":
            try:
                val = Decimal(repaired[0])
            except InvalidOperation:
                pass
    if not val.is_finite() or val < Decimal(0) or val > MAX_CNY_AMOUNT:
        return None
    if Decimal(0) < val <= Decimal(1):
        return None
    if Decimal(0) < val < Decimal(1000) and (val * Decimal(1000)) % Decimal(1) != Decimal(0):
        return None
    if (
        isinstance(raw_text, str)
        and Decimal(0) < val < Decimal(1000)
        and ("￥" in raw_text or "¥" in raw_text)
        and "元" not in raw_text
        and (val * Decimal(100)) % Decimal(1) != Decimal(0)
    ):
        return None
    if isinstance(raw_text, str):
        has_explicit_total = bool(_EXPLICIT_TOTAL_PRICE_RE.search(_UNIT_RATE_COMPOUND_TOTAL_RE.sub("", raw_text)))
        if (_UNIT_RATE_PREFIX_RE.search(raw_text) and not has_explicit_total) or (not has_explicit_total and _UNIT_RATE_INLINE_RE.search(raw_text)):
            return None
        if val >= Decimal("10000000000") and "万元" in raw_text and _WANYUAN_TYPO_RE.search(raw_text):
            return None
    return val


def _has_collapsed_multilot_partial_amount(val: Decimal, title: str, fact: dict) -> bool:
    lots = fact.get("lots")
    real_lots = [l for l in lots if isinstance(l, dict) and l.get("lot_key") != "all"] if isinstance(lots, list) else []
    if not MoneySanityPolicy.has_unsplit_multilot_title_mismatch(title, len(real_lots) or 1):
        return False
    ref = _derive_lot_sum_cny(fact, "budget") or _derive_lot_sum_cny(fact, "max_price")
    if ref is not None and ref >= val * Decimal("2.5"):
        return True
    return fact.get("award_amount") is None


def has_rejected_raw_award_amount(fact: dict) -> bool:
    """Return True iff fact carried a positive CNY award/contract raw amount that MoneySanityPolicy rejected."""
    title = strip_html_tags(_text_value(fact.get("title")) or "").strip()
    if _derive_award_amount_cny(fact) is not None:
        return False
    if _canon.is_non_award_rejection_title(title):
        return True
    aw_dec = _cny_decimal(fact.get("award_amount"))
    if aw_dec is not None and aw_dec > Decimal(0):
        return True
    if fact.get("notice_type") == "contract":
        contract = fact.get("contract")
        if isinstance(contract, dict) and contract.get("amount_kind") not in ("ceiling", "estimated"):
            c_dec = _cny_decimal(contract.get("amount"))
            if c_dec is not None and c_dec > Decimal(0):
                return True
    return False


def _derive_award_amount_cny(fact: dict) -> Decimal | None:
    title = strip_html_tags(_text_value(fact.get("title")) or "").strip()
    if _canon.is_non_award_rejection_title(title):
        return None
    if fact.get("award_amount") is not None:
        val = _cny_decimal(fact.get("award_amount"))
        if val is None or val <= Decimal(0):
            return None
        if (
            _is_implausible_small_facility_amount(val, title)
            or _is_implausible_tiny_unit_rate(val, title)
            or _is_implausible_unscaled_works_amount(val, fact.get("award_amount"), title, fact)
            or _is_budget_mismatch_tiny_amount(val, fact)
            or _has_collapsed_multilot_partial_amount(val, title, fact)
        ):
            return None
        return val
    if fact.get("notice_type") == "contract":
        contract = fact.get("contract")
        if isinstance(contract, dict) and contract.get("amount_kind") not in ("ceiling", "estimated"):
            val = _cny_decimal(contract.get("amount"))
            if val is None or val <= Decimal(0):
                return None
            if (
                _is_implausible_small_facility_amount(val, title)
                or _is_implausible_tiny_unit_rate(val, title)
                or _is_implausible_unscaled_works_amount(val, contract.get("amount"), title, fact)
                or _is_budget_mismatch_tiny_amount(val, fact)
            ):
                return None
            return val
        return None
    if fact.get("notice_type") is None:
        lots = fact.get("lots")
        if not isinstance(lots, list) or not lots:
            return None
        total = Decimal(0)
        count = 0
        for lot in lots:
            if not isinstance(lot, dict) or lot.get("award_amount") is None:
                continue
            val = _cny_decimal(lot.get("award_amount"))
            if val is None or val <= Decimal(0):
                continue
            total += val
            count += 1
        if count == 0 or total <= Decimal(0) or total > MAX_CNY_AMOUNT:
            return None
        if _is_implausible_small_facility_amount(total, title) or _is_implausible_tiny_unit_rate(total, title) or _is_budget_mismatch_tiny_amount(total, fact):
            return None
        return total
    if fact.get("notice_type") != "award":
        return None
    if fact.get("result_details_pending") is True:
        return None
    winners: list[dict] = []
    _voided_endings = frozenset({"voided", "failed_bid", "abandoned", "failed", "cancelled", "terminated"})
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        lot_ending = lot.get("ending")
        if isinstance(lot_ending, dict) and lot_ending.get("ending_type") in _voided_endings:
            continue
        seen_lot_w: set[tuple[str, str]] = set()
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            if (
                br.get("stage") == "award"
                and br.get("result_kind") != "framework_shortlist"
                and br.get("is_winner") is not False
            ):
                if br.get("price") is None and _is_junk_org_name((br.get("bidder") or {}).get("name_raw")):
                    continue
                braw = ((br.get("bidder") or {}).get("name_raw") or "").strip()
                bnorm = (_canon.clean_org_name(braw) or braw).strip().lower()
                pval = str((br.get("price") or {}).get("value") or "") if isinstance(br.get("price"), dict) else ""
                if bnorm:
                    dk = (bnorm, pval)
                    if dk in seen_lot_w:
                        continue
                    seen_lot_w.add(dk)
                winners.append(br)
    if not winners:
        return None
    total = Decimal(0)
    for br in winners:
        if br.get("price_kind") != "total":
            return None
        price = _cny_decimal(br.get("price"))
        if price is None or _is_implausible_unscaled_works_amount(price, br.get("price"), title, fact):
            return None
        total += price
    if (
        total <= Decimal(0)
        or total > MAX_CNY_AMOUNT
        or _is_implausible_small_facility_amount(total, title)
        or _is_implausible_tiny_unit_rate(total, title)
        or _is_budget_mismatch_tiny_amount(total, fact)
        or _has_collapsed_multilot_partial_amount(total, title, fact)
    ):
        return None
    return total


def _instant_dt(obj: object) -> datetime | None:
    if isinstance(obj, datetime):
        return obj if obj.tzinfo is not None else obj.replace(tzinfo=timezone.utc)
    if isinstance(obj, dict):
        v = obj.get("value")
        if isinstance(v, str) and v.strip():
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
    elif isinstance(obj, str) and obj.strip():
        return datetime.fromisoformat(obj.replace("Z", "+00:00"))
    return None


def _doc_obtain_end_dt(obj: object) -> datetime | None:
    """Resolve doc_obtain_end instant, upgrading legacy midnight-CST dates to 23:59:59+08:00."""
    at = _instant_dt(obj)
    if at is None:
        return None
    local = at.astimezone(_CHINA_TZ)
    if local.hour == 0 and local.minute == 0 and local.second == 0:
        return local.replace(hour=23, minute=59, second=59).astimezone(timezone.utc)
    return at


def _is_day_end_doc_obtain_end(raw_obj: object, raw_at: datetime | None, norm_at: datetime | None) -> bool:
    if isinstance(raw_obj, dict) and raw_obj.get("precision") == "day":
        return True
    if raw_at is not None and norm_at is not None and norm_at != raw_at:
        return True
    if norm_at is not None:
        local = norm_at.astimezone(_CHINA_TZ)
        if local.hour == 23 and local.minute == 59 and local.second == 59:
            return True
    return False


def _clamp_day_doc_obtain_end(
    doc_end: datetime | None,
    bid_sub: datetime | None,
    *,
    promoted: bool,
) -> datetime | None:
    """Clamp day-precision promoted doc_obtain_end so it never exceeds same-lot bid_submission."""
    if promoted and doc_end is not None and bid_sub is not None and doc_end > bid_sub:
        return bid_sub
    return doc_end


_CONSORTIUM_REQUIREMENT_RE = re.compile(
    r"(?:^|[。；;、.．：:①②③④⑤⑥⑦⑧⑨⑩\d])(?:本项目|本次招标|本次采购|本标段)?(?:是否)?(不接受|不允许|接受|允许)联合体(?:投标|响应|参与)?(?=$|[（(，,。；;、\s])"
)


def _derive_consortium_from_text(text: str | None) -> bool | None:
    if not isinstance(text, str) or not text.strip():
        return None
    compact = re.sub(r"\s+", "", text)
    if not compact or compact.startswith(("□", "")):
        return None
    if m_qa := re.search(r"是否接受联合体(?:投标|响应|参与)?[：:]\s*(是|否|接受|不接受|允许|不允许)(?=$|[（(，,。；;、])", compact):
        return m_qa.group(1) in ("是", "接受", "允许")
    if m := _CONSORTIUM_REQUIREMENT_RE.search(compact):
        return m.group(1) in ("接受", "允许")
    return None


def _is_inverted_deadline(at: datetime, published_at: datetime | None, *, body_published: bool = False) -> bool:
    if published_at is None or at.tzinfo is None or published_at.tzinfo is None:
        return False
    tolerance = timedelta(days=1) if body_published else timedelta(days=180)
    return at < published_at - tolerance


def _add_unique(target: list[str], seen: set[str], value: object) -> None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            target.append(cleaned)


def _clean_winner_name(name: str) -> str:
    return _canon.clean_org_name(name)


def _split_org_list(raw_name: object) -> list[str]:
    return _canon.split_consortium_orgs(raw_name)


def _collect_org(org: object, names: list[str], seen_names: set[str], usccs: list[str], seen_usccs: set[str]) -> None:
    if not isinstance(org, dict):
        return
    for cleaned in _split_org_list(org.get("name_raw")):
        _add_unique(names, seen_names, cleaned)
    _add_unique(usccs, seen_usccs, org.get("uscc"))


def _collect_bid_result_orgs(br: dict, names: list[str], seen_names: set[str], usccs: list[str], seen_usccs: set[str]) -> None:
    bidder = br.get("bidder") if isinstance(br.get("bidder"), dict) else None
    members = [m for m in (br.get("consortium_members") or []) if isinstance(m, dict)]
    member_names: list[str] = []
    seen_local: set[str] = set()
    member_usccs: list[str] = []
    for m in members:
        for cleaned in _split_org_list(m.get("name_raw")):
            if cleaned not in seen_local:
                seen_local.add(cleaned)
                member_names.append(cleaned)
        if isinstance(m.get("uscc"), str) and m["uscc"].strip():
            member_usccs.append(m["uscc"].strip())

    skip_bidder_wrapper = False
    if bidder is not None and member_names:
        raw_bidder = bidder.get("name_raw")
        if isinstance(raw_bidder, str):
            raw_stripped = raw_bidder.strip()
            if (
                "联合体" in raw_stripped
                or len(_split_org_list(raw_stripped)) > 1
                or any(raw_stripped != mn and mn in raw_stripped for mn in member_names)
            ):
                skip_bidder_wrapper = True

    if bidder is not None:
        if not skip_bidder_wrapper:
            for cleaned in _split_org_list(bidder.get("name_raw")):
                _add_unique(names, seen_names, cleaned)
        _add_unique(usccs, seen_usccs, bidder.get("uscc"))
    for mn in member_names:
        _add_unique(names, seen_names, mn)
    for mu in member_usccs:
        _add_unique(usccs, seen_usccs, mu)


def _bid_entry_total_cny(entry: dict, title: str, *, allow_emall: bool = False, min_amount: Decimal | None = None) -> Decimal | None:
    if entry.get("price_kind") != "total":
        return None
    dec = _cny_decimal(entry.get("price"))
    if dec is None or dec <= Decimal(0):
        return None
    if min_amount is not None and dec < min_amount:
        return None
    if _is_implausible_small_facility_amount(dec, title) or _is_implausible_tiny_unit_rate(dec, title, allow_emall=allow_emall):
        return None
    return dec


def _works_bid_floor(fact: dict, title: str) -> Decimal | None:
    raw_proc_cat = fact.get("procurement_category")
    if not (isinstance(raw_proc_cat, str) and raw_proc_cat.strip()):
        lot_cats = {
            lot["procurement_category"].strip()
            for lot in (fact.get("lots") or ())
            if isinstance(lot, dict)
            and isinstance(lot.get("procurement_category"), str)
            and lot["procurement_category"].strip()
        }
        if len(lot_cats) == 1:
            raw_proc_cat = next(iter(lot_cats))
    norm_cat = _normalize_procurement_category(raw_proc_cat if isinstance(raw_proc_cat, str) else None, title)
    return Decimal("10000") if norm_cat == "works" else None


def extract_bid_entries(fact: dict) -> list[dict]:
    """Extract normalized per-bidder structured candidate bid_entries bounded for OpenSearch nested agg."""
    if fact.get("notice_type") != "candidate":
        return []
    title = strip_html_tags(_text_value(fact.get("title")) or "").strip()
    min_amount = _works_bid_floor(fact, title)
    out: list[dict] = []
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        lot_cand_idx = 0
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            stage_raw = br.get("stage")
            stage = stage_raw.strip() if isinstance(stage_raw, str) and stage_raw.strip() else ""
            if stage != "candidate":
                continue
            rank_raw = br.get("rank")
            if isinstance(rank_raw, int) and rank_raw > 0:
                rank = rank_raw
                lot_cand_idx = max(lot_cand_idx, rank_raw)
            else:
                lot_cand_idx += 1
                rank = lot_cand_idx
            names: list[str] = []
            _collect_bid_result_orgs(br, names, set(), [], set())
            if not names:
                continue
            price_kind = br.get("price_kind") if isinstance(br.get("price_kind"), str) and br.get("price_kind") else None
            price_dec = _bid_entry_total_cny(br, title, min_amount=min_amount)
            price_cny = _quantize_cny(price_dec) if len(names) == 1 else None
            for bname in names:
                if len(out) >= 16:
                    return out
                item: dict = {
                    "rank": rank,
                    "bidder_name": bname,
                }
                if price_cny is not None:
                    item["price_cny"] = price_cny
                    item["price_kind"] = price_kind or "total"
                elif price_kind is not None:
                    item["price_kind"] = price_kind
                out.append(item)
    return out


def derive_rank1_candidates(fact: dict) -> list[str]:
    """Return unique cleaned bidder names ranked #1 at candidate stage across lots."""
    out: list[str] = []
    seen: set[str] = set()
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        lot_cand_idx = 0
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict) or br.get("stage") != "candidate":
                continue
            lot_cand_idx += 1
            rank = br.get("rank")
            eff_rank = rank if isinstance(rank, int) and rank > 0 else lot_cand_idx
            if eff_rank != 1:
                continue
            _collect_bid_result_orgs(br, out, seen, [], set())
    return out


def derive_candidate_rank1_amount_cny(fact: dict) -> Decimal | None:
    """Derive Rank-1 candidate total bid amount (CNY) across candidate lots without mixing competing losers."""
    if fact.get("notice_type") != "candidate" or fact.get("result_details_pending") is True:
        return None
    title = strip_html_tags(_text_value(fact.get("title")) or "").strip()
    min_amount = _works_bid_floor(fact, title)
    lot_totals: list[Decimal] = []
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        cands: list[tuple[int, dict]] = []
        for idx, br in enumerate(lot.get("bid_results") or [], start=1):
            if not isinstance(br, dict) or br.get("stage") != "candidate":
                continue
            rank = br.get("rank")
            eff_rank = rank if isinstance(rank, int) and rank > 0 else idx
            cands.append((eff_rank, br))
        if not cands:
            continue
        min_rank = min(r for r, _ in cands)
        if min_rank != 1:
            continue
        rank1_prices = [_bid_entry_total_cny(br, title, allow_emall=False, min_amount=min_amount) for r, br in cands if r == 1]
        valid = [p for p in rank1_prices if p is not None and not _is_budget_mismatch_tiny_amount(p, fact)]
        if not valid:
            return None
        # Take the first Rank-1 bid for this lot so tied rank-1 placeholders never double-count.
        lot_totals.append(valid[0])
    if not lot_totals:
        return None
    total = sum(lot_totals, Decimal(0))
    if (
        total <= Decimal(0)
        or total > MAX_CNY_AMOUNT
        or _is_budget_mismatch_tiny_amount(total, fact)
        or (len(lot_totals) == 1 and _has_collapsed_multilot_partial_amount(total, title, fact))
    ):
        return None
    return total


def _positive_decimal(raw: object) -> Decimal | None:
    val = raw.get("value") if isinstance(raw, dict) else raw
    if isinstance(val, bool) or val is None:
        return None
    try:
        dec = Decimal(str(val).strip())
    except Exception:
        return None
    if not dec.is_finite() or dec <= Decimal(0):
        return None
    return dec


def _finalize_tier_map(
    raw_map: dict[str, Decimal],
    target_brands: list[str],
    total_dec: Decimal,
    *,
    non_target_priced_sum: Decimal = Decimal(0),
) -> dict[str, float] | None:
    if not raw_map or total_dec <= Decimal(0):
        return None
    tier_sum = sum(raw_map.values(), Decimal(0))
    covered_total = tier_sum + max(Decimal(0), non_target_priced_sum)
    # Require >= 85% coverage (and <= 105% upper bound) so partial item prices cannot dump huge residuals onto uncovered brands.
    if covered_total < total_dec * Decimal("0.85") or covered_total > total_dec * Decimal("1.05"):
        return None
    uncovered = [b for b in target_brands if b not in raw_map]
    if non_target_priced_sum > Decimal(0):
        target_pool = total_dec - non_target_priced_sum
        if target_pool <= Decimal(0):
            return None
        scale = (target_pool / tier_sum) if tier_sum > target_pool else Decimal(1)
        dec_out: dict[str, Decimal] = {}
        for b, amt in raw_map.items():
            dec_out[b] = amt * scale
        if uncovered:
            covered_sum = sum(dec_out.values(), Decimal(0))
            residual = max(Decimal(0), target_pool - covered_sum)
            per_uncovered = residual / Decimal(len(uncovered))
            for b in uncovered:
                dec_out[b] = per_uncovered
    else:
        scale = (total_dec / tier_sum) if (tier_sum > total_dec or not uncovered) else Decimal(1)
        dec_out = {}
        for b, amt in raw_map.items():
            dec_out[b] = amt * scale
        if uncovered:
            covered_sum = sum(dec_out.values(), Decimal(0))
            residual = max(Decimal(0), total_dec - covered_sum)
            per_uncovered = residual / Decimal(len(uncovered))
            for b in uncovered:
                dec_out[b] = per_uncovered
    quant_out: dict[str, float] = {}
    for b in target_brands:
        q = _quantize_cny(dec_out.get(b, Decimal(0)))
        quant_out[b] = q if q is not None else 0.0
    return quant_out


def extract_brand_entries(
    fact: dict,
    *,
    brands: list[str],
    is_medical: bool,
    budget_val: float | None,
    max_price_val: float | None,
    award_val: float | None,
    effective_val: float | None,
    cand_rank1_val: float | None,
) -> list[dict]:
    """Attribute notice amounts across extracted brands in 3 tiers: item -> bid_result/lot -> equal_split."""
    target_brands: list[str] = []
    seen_tb: set[str] = set()
    for b in brands:
        if isinstance(b, str) and b.strip() and b.strip() not in seen_tb:
            seen_tb.add(b.strip())
            target_brands.append(b.strip())
            if len(target_brands) >= 16:
                break
    if not target_brands:
        return []
    target_set = set(target_brands)
    lots = fact.get("lots") if isinstance(fact.get("lots"), list) else []

    def _attribute_items_tier(items_list: list[dict], *, is_awarded: bool) -> tuple[dict[str, Decimal], Decimal]:
        acc: dict[str, Decimal] = {}
        non_target_sum = Decimal(0)
        for it in items_list:
            if not isinstance(it, dict):
                continue
            unit_p = _cny_decimal(it.get("unit_price"), allow_multi_lot=True)
            qty = _positive_decimal(it.get("quantity"))
            if unit_p is None or qty is None:
                continue
            it_total = unit_p * qty
            if it_total <= Decimal(0):
                continue
            raw_it_brands = _extract_items_brands([it], is_medical=is_medical, is_awarded=is_awarded)
            it_brands = [b for b in raw_it_brands if b in target_set]
            if not it_brands:
                bkey = "brand" if is_awarded else "brand_required"
                if raw_it_brands or _text_value(it.get(bkey)) or _text_value(it.get("manufacturer")):
                    non_target_sum += it_total
                continue
            share = it_total / Decimal(len(it_brands))
            for b in it_brands:
                acc[b] = acc.get(b, Decimal(0)) + share
        return acc, non_target_sum

    def _collect_awarded_items() -> list[dict]:
        collected: list[dict] = []
        if fact.get("notice_type") == "contract" and isinstance(fact.get("contract"), dict):
            for ci in fact["contract"].get("items") or ():
                if isinstance(ci, dict):
                    collected.append(ci)
        for lot in lots:
            if not isinstance(lot, dict):
                continue
            for br in lot.get("bid_results") or ():
                if (
                    isinstance(br, dict)
                    and br.get("stage") == "award"
                    and br.get("result_kind") != "framework_shortlist"
                    and br.get("is_winner") is not False
                ):
                    for ai in br.get("awarded_items") or ():
                        if isinstance(ai, dict):
                            collected.append(ai)
            for win in lot.get("winners") or ():
                if isinstance(win, dict):
                    for ai in win.get("awarded_items") or ():
                        if isinstance(ai, dict):
                            collected.append(ai)
        return collected

    def _collect_req_items() -> list[dict]:
        collected: list[dict] = []
        for lot in lots:
            if isinstance(lot, dict):
                for it in lot.get("items") or ():
                    if isinstance(it, dict):
                        collected.append(it)
        return collected

    def _attribute_award_bid_result_tier() -> tuple[dict[str, Decimal], Decimal]:
        acc: dict[str, Decimal] = {}
        non_target_sum = Decimal(0)
        priced_entries = 0
        for lot in lots:
            if not isinstance(lot, dict):
                continue
            win_brs = [
                br for br in (lot.get("bid_results") or ())
                if isinstance(br, dict)
                and br.get("stage") == "award"
                and br.get("result_kind") != "framework_shortlist"
                and br.get("is_winner") is not False
            ]
            lot_aw = _cny_decimal(lot.get("award_amount"), allow_multi_lot=True)
            lot_fallback_brands: list[str] = []
            if len(win_brs) <= 1:
                raw_fb: list[str] = []
                if lname := _text_value(lot.get("name")):
                    raw_fb.extend(_canon.extract_brands_from_text(lname, is_medical=is_medical, strong_only=True))
                raw_fb.extend(_extract_items_brands(lot.get("items"), is_medical=is_medical, is_awarded=False))
                lot_fallback_brands = [b for b in dict.fromkeys(raw_fb) if b in target_set]
            for br in win_brs:
                br_price = _cny_decimal(br.get("price"), allow_multi_lot=True) if br.get("price_kind") == "total" else None
                if br_price is None and len(win_brs) == 1:
                    br_price = lot_aw
                if br_price is None or br_price <= Decimal(0):
                    continue
                priced_entries += 1
                br_brands = [b for b in extract_awarded_item_brands(br.get("awarded_items"), is_medical=is_medical) if b in target_set]
                if not br_brands and len(win_brs) == 1:
                    br_brands = lot_fallback_brands
                if not br_brands:
                    non_target_sum += br_price
                    continue
                share = br_price / Decimal(len(br_brands))
                for b in br_brands:
                    acc[b] = acc.get(b, Decimal(0)) + share
            if not win_brs and lot_aw is not None and lot_aw > Decimal(0):
                priced_entries += 1
                if lot_fallback_brands:
                    share = lot_aw / Decimal(len(lot_fallback_brands))
                    for b in lot_fallback_brands:
                        acc[b] = acc.get(b, Decimal(0)) + share
                else:
                    non_target_sum += lot_aw
        return (acc, non_target_sum) if priced_entries >= 2 else ({}, Decimal(0))

    def _attribute_lot_field_tier(field_name: str) -> tuple[dict[str, Decimal], Decimal]:
        acc: dict[str, Decimal] = {}
        non_target_sum = Decimal(0)
        priced_lots = 0
        for lot in lots:
            if not isinstance(lot, dict):
                continue
            lot_amt = _cny_decimal(lot.get(field_name), allow_multi_lot=True)
            if lot_amt is None or lot_amt <= Decimal(0):
                continue
            priced_lots += 1
            raw_fb: list[str] = []
            if lname := _text_value(lot.get("name")):
                raw_fb.extend(_canon.extract_brands_from_text(lname, is_medical=is_medical, strong_only=True))
            raw_fb.extend(_extract_items_brands(lot.get("items"), is_medical=is_medical, is_awarded=False))
            for br in lot.get("bid_results") or ():
                if (
                    isinstance(br, dict)
                    and br.get("stage") == "award"
                    and br.get("result_kind") != "framework_shortlist"
                    and br.get("is_winner") is not False
                ):
                    raw_fb.extend(extract_awarded_item_brands(br.get("awarded_items"), is_medical=is_medical))
            lot_brands = [b for b in dict.fromkeys(raw_fb) if b in target_set]
            if not lot_brands:
                non_target_sum += lot_amt
                continue
            share = lot_amt / Decimal(len(lot_brands))
            for b in lot_brands:
                acc[b] = acc.get(b, Decimal(0)) + share
        return (acc, non_target_sum) if priced_lots >= 2 else ({}, Decimal(0))

    def _attribute_amount_by_tiers(total_val: float | None, *, mode: str) -> tuple[dict[str, float], str]:
        if total_val is None:
            return {}, "equal_split"
        total_dec = _cny_decimal({"value": str(total_val), "currency": "CNY"}, allow_multi_lot=True)
        if total_dec is None or total_dec <= Decimal(0):
            return {b: 0.0 for b in target_brands}, "equal_split"
        if mode == "award":
            t1_raw, t1_non_target = _attribute_items_tier(_collect_awarded_items(), is_awarded=True)
            t1_fin = _finalize_tier_map(t1_raw, target_brands, total_dec, non_target_priced_sum=t1_non_target)
            if t1_fin is not None:
                return ({target_brands[0]: float(total_val)}, "item") if (len(target_brands) == 1 and t1_non_target == Decimal(0)) else (t1_fin, "item")
            t2_raw, t2_non_target = _attribute_award_bid_result_tier()
            t2_fin = _finalize_tier_map(t2_raw, target_brands, total_dec, non_target_priced_sum=t2_non_target)
            if t2_fin is not None:
                return ({target_brands[0]: float(total_val)}, "bid_result") if (len(target_brands) == 1 and t2_non_target == Decimal(0)) else (t2_fin, "bid_result")
        elif mode in ("budget", "max_price"):
            t1_raw, t1_non_target = _attribute_items_tier(_collect_req_items(), is_awarded=False)
            t1_fin = _finalize_tier_map(t1_raw, target_brands, total_dec, non_target_priced_sum=t1_non_target)
            if t1_fin is not None:
                return ({target_brands[0]: float(total_val)}, "item") if (len(target_brands) == 1 and t1_non_target == Decimal(0)) else (t1_fin, "item")
            t2_raw, t2_non_target = _attribute_lot_field_tier(mode)
            t2_fin = _finalize_tier_map(t2_raw, target_brands, total_dec, non_target_priced_sum=t2_non_target)
            if t2_fin is not None:
                return ({target_brands[0]: float(total_val)}, "bid_result") if (len(target_brands) == 1 and t2_non_target == Decimal(0)) else (t2_fin, "bid_result")

        if len(target_brands) == 1:
            return {target_brands[0]: float(total_val)}, "equal_split"
        eq_val = _quantize_cny(total_dec / Decimal(len(target_brands)))
        return {b: (eq_val if eq_val is not None else 0.0) for b in target_brands}, "equal_split"

    award_map, award_basis = _attribute_amount_by_tiers(award_val, mode="award")
    budget_map, budget_basis = _attribute_amount_by_tiers(budget_val, mode="budget")
    max_price_map, max_price_basis = _attribute_amount_by_tiers(max_price_val, mode="max_price")

    if effective_val is None:
        eff_map, eff_basis = {}, "equal_split"
    elif fact.get("notice_type") in ("award", "contract") and effective_val == award_val and award_map:
        eff_map, eff_basis = award_map, award_basis
    elif effective_val == budget_val and budget_map:
        eff_map, eff_basis = budget_map, budget_basis
    elif effective_val == max_price_val and max_price_map:
        eff_map, eff_basis = max_price_map, max_price_basis
    else:
        eff_map, eff_basis = _attribute_amount_by_tiers(effective_val, mode="equal")

    cand_map, _ = _attribute_amount_by_tiers(cand_rank1_val, mode="equal")
    primary_basis = eff_basis if effective_val is not None else (award_basis if award_map else (budget_basis if budget_map else max_price_basis))

    entries: list[dict] = []
    for b in target_brands:
        entry: dict = {
            "brand": b,
            "attribution_basis": primary_basis,
        }
        if b in budget_map:
            entry["budget_cny"] = budget_map[b]
        if b in max_price_map:
            entry["max_price_cny"] = max_price_map[b]
        if b in award_map:
            entry["award_amount_cny"] = award_map[b]
        if b in eff_map:
            entry["effective_amount_cny"] = eff_map[b]
        if b in cand_map:
            entry["candidate_rank1_amount_cny"] = cand_map[b]
        entries.append(entry)
    return entries


def extract_notice_current(
    fact: dict,
    *,
    source_id: str,
    portal_published_on: object = None,
    first_observed_at: datetime | None = None,
) -> dict:
    """Extract typed columns for dom_proc_notices_current from a full tendering.notice fact."""
    buyer = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}

    winner_names: list[str] = []
    seen_winner_names: set[str] = set()
    winner_usccs: list[str] = []
    seen_winner_usccs: set[str] = set()
    categories: list[str] = []
    seen_categories: set[str] = set()
    observed_at = _instant_dt(fact.get("observed_at"))
    recorded_at = _instant_dt(fact.get("recorded_at"))
    if observed_at is None or recorded_at is None:
        raise ValueError("notice fact requires observed_at and recorded_at")
    eff_first_obs = (
        first_observed_at
        if (first_observed_at is not None and first_observed_at.tzinfo is not None and first_observed_at <= observed_at)
        else observed_at
    )
    eff_published_at, published_at_source, published_at_estimated = resolve_effective_published_at(
        _instant_dt(fact.get("published_at")),
        portal_published_on,
        eff_first_obs,
        observed_at,
    )
    bid_submission_at: datetime | None = None

    for sc in fact.get("subject_categories") or []:
        if isinstance(sc, dict):
            cat = sc.get("category")
            if isinstance(cat, dict):
                _add_unique(categories, seen_categories, cat.get("code"))

    lot_proc_categories: set[str] = set()
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        lcat = lot.get("procurement_category")
        if isinstance(lcat, str) and lcat.strip():
            lot_proc_categories.add(lcat.strip())
        for item in lot.get("items") or []:
            if isinstance(item, dict):
                for cat in item.get("categories") or []:
                    if isinstance(cat, dict):
                        code_val = cat.get("code")
                        _add_unique(categories, seen_categories, code_val)
                        if cat.get("scheme") == "gov-procurement-catalog" and isinstance(code_val, str):
                            pcat_mapped, subj_mapped = _canon.classify_catalog_code(code_val)
                            if pcat_mapped:
                                lot_proc_categories.add(pcat_mapped)
                            for sc_mapped in subj_mapped:
                                _add_unique(categories, seen_categories, sc_mapped)
        is_amend_notice = fact.get("notice_type") in ("amendment", "clarification")
        is_solicitation_or_amend = fact.get("notice_type") in (
            "tender", "consultation", "inquiry", "negotiation", "comparison",
            "prequalification", "single_source", "amendment", "clarification",
        )
        lot_bid_sub: datetime | None = None
        lot_bid_open: datetime | None = None
        for ddl in lot.get("deadlines") or []:
            if isinstance(ddl, dict) and ddl.get("type") in ("bid_submission", "bid_opening"):
                at = _instant_dt(ddl.get("at"))
                body_pub = _instant_dt(fact.get("published_at")) is not None and not published_at_estimated
                if at is None or _is_inverted_deadline(at, eff_published_at, body_published=body_pub):
                    continue
                if ddl.get("type") == "bid_submission" and (lot_bid_sub is None or at > lot_bid_sub):
                    lot_bid_sub = at
                elif ddl.get("type") == "bid_opening" and (lot_bid_open is None or at > lot_bid_open):
                    lot_bid_open = at
        if lot_bid_sub is None and is_solicitation_or_amend and lot_bid_open is not None:
            lot_bid_sub = lot_bid_open
        if lot_bid_sub is not None and (
            bid_submission_at is None or (lot_bid_sub > bid_submission_at if is_amend_notice else lot_bid_sub < bid_submission_at)
        ):
            bid_submission_at = lot_bid_sub
        if not _canon.is_non_award_rejection_title(strip_html_tags(_text_value(fact.get("title")) or "").strip()):
            for br in lot.get("bid_results") or []:
                if not isinstance(br, dict):
                    continue
                if (
                    (br.get("stage") == "award" and br.get("is_winner") is not False and br.get("result_kind") != "framework_shortlist")
                    or br.get("is_winner") is True
                ):
                    _collect_bid_result_orgs(br, winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)

    # Contract notices also carry an explicit awarded supplier.
    contract = fact.get("contract")
    if isinstance(contract, dict) and fact.get("notice_type") == "contract" and not _canon.is_non_award_rejection_title(strip_html_tags(_text_value(fact.get("title")) or "").strip()):
        _collect_org(contract.get("supplier"), winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)

    title = strip_html_tags(_text_value(fact.get("title")) or "").strip()
    categories = _filter_blocked_categories(categories, title)
    raw_proc_cat = fact.get("procurement_category")
    if not (isinstance(raw_proc_cat, str) and raw_proc_cat.strip()) and len(lot_proc_categories) == 1:
        raw_proc_cat = next(iter(lot_proc_categories))
    norm_proc_cat = _normalize_procurement_category(raw_proc_cat, title, categories)
    categories = _filter_blocked_categories(categories, title, procurement_category=norm_proc_cat)
    search_meta = extract_search_metadata_fields(fact, source_id=source_id)
    categories = list(search_meta.get("categories") or ())
    if categories:
        norm_proc_cat = _normalize_procurement_category(norm_proc_cat, title, categories)
    raw_brands = search_meta.get("brands") or []
    brands_clean = list(dict.fromkeys(b.strip()[:128] for b in raw_brands if isinstance(b, str) and b.strip()))[:16]
    eff_method = search_meta.get("method") or fact.get("method")
    ts_fact = {**fact, "method": eff_method} if eff_method else fact

    return {
        "fact_id": fact["id"],
        "current_version": int(fact["version"]),
        "source_id": source_id,
        "notice_type": fact["notice_type"],
        "trading_system": derive_trading_system(ts_fact, source_id=source_id, procurement_category=norm_proc_cat),
        "method": eff_method,
        "procurement_category": norm_proc_cat,
        "title": title,
        "project_code": _safe_project_code(fact.get("project_code")),
        "project_id": fact.get("project_id"),
        "project_stage": derive_fallback_project_stage(fact) or None,
        "buyer_name": _safe_buyer_name(buyer),
        "buyer_uscc": buyer.get("uscc") if isinstance(buyer.get("uscc"), str) else None,
        "winner_names": winner_names,
        "winner_usccs": winner_usccs,
        "categories": categories,
        "brands": brands_clean,
        "region_code": effective_region_code(fact, source_id=source_id),
        "budget_cny": _derive_budget_cny(fact),
        "award_amount_cny": _derive_award_amount_cny(fact),
        "candidate_rank1_amount_cny": derive_candidate_rank1_amount_cny(fact),
        "published_at": eff_published_at,
        "published_at_source": published_at_source,
        "published_at_estimated": published_at_estimated,
        "first_observed_at": eff_first_obs,
        "bid_submission_at": bid_submission_at,
        "observed_at": observed_at,
        "recorded_at": recorded_at,
    }


def _fmt_brief_cny(money_obj: object) -> str | None:
    dec = _cny_decimal(money_obj, allow_multi_lot=True)
    if dec is None or dec <= 0:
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


def synthesize_deterministic_decision_brief(fact: dict) -> str | None:
    """Deterministically build a concise notice summary from already-verified structured fields."""
    if not isinstance(fact, dict):
        return None
    parts: list[str] = []
    buyer_val = _canon.clean_org_name((fact.get("buyer") or {}).get("name_raw")) if isinstance(fact.get("buyer"), dict) else ""
    if buyer_val:
        parts.append(f"采购人：{buyer_val}")
    loc_val = str((fact.get("location") or {}).get("name_raw") or "").strip() if isinstance(fact.get("location"), dict) else ""
    if loc_val:
        parts.append(f"地区：{loc_val}")
    lots = [l for l in (fact.get("lots") or ()) if isinstance(l, dict)]
    if len(lots) > 1:
        parts.append(f"共{len(lots)}个标包")
    budget_s = _fmt_brief_cny(fact.get("budget")) or (_fmt_brief_cny(lots[0].get("budget")) if len(lots) == 1 else None)
    max_s = _fmt_brief_cny(fact.get("max_price")) or (_fmt_brief_cny(lots[0].get("max_price")) if len(lots) == 1 else None)
    if budget_s:
        parts.append(f"预算{budget_s}")
    elif max_s:
        parts.append(f"最高限价{max_s}")

    award_s = _fmt_brief_cny(fact.get("award_amount")) or _fmt_brief_cny((fact.get("contract") or {}).get("amount"))
    win_candidates: list[tuple[int, int, str]] = []
    seen_wins: set[str] = set()
    seq_idx = 0
    for lot in lots:
        for br in lot.get("bid_results") or ():
            if isinstance(br, dict) and br.get("stage") == "award" and br.get("is_winner") is not False:
                bname = _canon.clean_org_name(((br.get("bidder") or {}).get("name_raw")) or "")
                if bname:
                    cms = br.get("consortium_members") or ()
                    label = f"{bname}等{len(cms) + 1}家联合体" if cms else bname
                    if label not in seen_wins:
                        seen_wins.add(label)
                        has_items_prio = 0 if (isinstance(br.get("awarded_items"), list) and len(br["awarded_items"]) > 0) else 1
                        win_candidates.append((has_items_prio, seq_idx, label))
                        seq_idx += 1
                    if not award_s and len(lots) == 1:
                        award_s = _fmt_brief_cny(br.get("price"))
    win_candidates.sort(key=lambda item: (item[0], item[1]))
    win_names = [label for _, _, label in win_candidates[:6]]
    if win_names:
        suffix = f"等{len(win_candidates)}家" if len(win_candidates) > 6 else ""
        parts.append(f"中标人：{'、'.join(win_names)}{suffix}")
    if award_s:
        parts.append(f"成交金额{award_s}")
    if any(lot.get("sme_reserved") is True for lot in lots):
        parts.append("专门面向中小企业")
    if any(lot.get("authorization_required") is True for lot in lots):
        parts.append("需原厂授权")
    if not parts:
        return None
    title_val = _text_value(fact.get("title")) or ""
    body = f"{'；'.join(parts)}。"
    return f"{title_val}：{body}" if title_val else body


def _valid_project_cny(raw: object) -> float | None:
    if not isinstance(raw, (int, float, Decimal)) or isinstance(raw, bool):
        return None
    val = float(raw)
    if not math.isfinite(val) or val <= 0 or val > float(MAX_CNY_AMOUNT):
        return None
    return round(val, 2)


def _collect_fact_categories(fact: dict) -> tuple[list[str], set[str]]:
    """Shared category collector mirroring extract_notice_current so extract_fact_amounts_cny never passes ()."""
    cats: list[str] = []
    seen_cats: set[str] = set()
    lot_proc_cats: set[str] = set()
    for sc in fact.get("subject_categories") or []:
        if isinstance(sc, dict) and isinstance(sc.get("category"), dict):
            _add_unique(cats, seen_cats, sc["category"].get("code"))
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        lcat = lot.get("procurement_category")
        if isinstance(lcat, str) and lcat.strip():
            lot_proc_cats.add(lcat.strip())
        for item in lot.get("items") or []:
            if isinstance(item, dict):
                for cat in item.get("categories") or []:
                    if isinstance(cat, dict):
                        code_val = cat.get("code")
                        _add_unique(cats, seen_cats, code_val)
                        if cat.get("scheme") == "gov-procurement-catalog" and isinstance(code_val, str):
                            pcat_mapped, subj_mapped = _canon.classify_catalog_code(code_val)
                            if pcat_mapped:
                                lot_proc_cats.add(pcat_mapped)
                            for sc_mapped in subj_mapped:
                                _add_unique(cats, seen_cats, sc_mapped)
    return cats, lot_proc_cats


def extract_fact_amounts_cny(fact: dict, *, norm_proc_cat: str | None = None) -> dict[str, float]:
    """Lightweight SSOT extractor for normalized CNY amounts without full metadata parsing."""
    lots_list = fact.get("lots") if isinstance(fact.get("lots"), list) else []
    if norm_proc_cat is None:
        cats, lot_cats = _collect_fact_categories(fact)
        raw_proc_cat = fact.get("procurement_category")
        if not (isinstance(raw_proc_cat, str) and raw_proc_cat.strip()) and len(lot_cats) == 1:
            raw_proc_cat = next(iter(lot_cats))
        title_str = strip_html_tags(_text_value(fact.get("title")) or "").strip()
        cats = _filter_blocked_categories(cats, title_str)
        norm_proc_cat = _normalize_procurement_category(raw_proc_cat, title_str, cats)

    out: dict[str, float] = {}
    budget_val = _quantize_cny(_derive_budget_cny(fact))
    max_price_val = _quantize_cny(_derive_max_price_cny(fact))
    if _is_suppressed_noise_max_price(max_price_val, budget_val):
        max_price_val = None
    award_val = _quantize_cny(_derive_award_amount_cny(fact))
    if budget_val is not None:
        out["budget_cny"] = budget_val
    if max_price_val is not None:
        out["max_price_cny"] = max_price_val
    if award_val is not None:
        out["award_amount_cny"] = award_val
    budget_raw = _raw_money_text(fact.get("budget")) or (
        _raw_money_text(lots_list[0].get("budget")) if len(lots_list) == 1 and isinstance(lots_list[0], dict) else ""
    )
    mp_raw = _raw_money_text(fact.get("max_price")) or (
        _raw_money_text(lots_list[0].get("max_price")) if len(lots_list) == 1 and isinstance(lots_list[0], dict) else ""
    )
    non_all_lots = [l for l in lots_list if isinstance(l, dict) and l.get("lot_key") != "all"]
    mp_is_full_project = (
        fact.get("max_price") is not None
        or (bool(non_all_lots) and all(isinstance(l.get("max_price"), dict) for l in non_all_lots))
    )
    prefer_max_price = (
        not _LOT1_OR_UNIT_RAW_RE.search(mp_raw)
        and _sdk_should_prefer_max_price(
            budget_val,
            max_price_val,
            budget_raw=budget_raw,
            mp_raw=mp_raw,
            norm_proc_cat=norm_proc_cat,
            total_lots=len(non_all_lots) or len(lots_list) or 1,
            max_price_is_full_project=mp_is_full_project,
        )
    )
    cand_rank1_val = _quantize_cny(derive_candidate_rank1_amount_cny(fact))
    if cand_rank1_val is not None:
        out["candidate_rank1_amount_cny"] = cand_rank1_val

    is_awarded_project = fact.get("notice_type") is None and fact.get("stage") in (
        "awarded",
        "contracted",
        "accepted",
        "partially_accepted",
        "acceptance_failed",
    )
    if (fact.get("notice_type") in ("award", "contract") or is_awarded_project) and award_val is not None:
        effective_val = award_val
    else:
        effective_val = (
            max_price_val
            if prefer_max_price
            else (
                budget_val
                if budget_val is not None
                else (
                    max_price_val
                    if max_price_val is not None
                    else (award_val if award_val is not None else cand_rank1_val)
                )
            )
        )
    if effective_val is not None:
        out["effective_amount_cny"] = effective_val
    return out


def derive_project_effective_amount_cny(
    project_doc: dict, member_contents: Sequence[dict] = ()
) -> float | None:
    """Resolve project-level effective CNY amount consistently across search projection and data-api.

    Precedence matches extract_fact_amounts_cny:
    project doc effective_amount_cny > member summed awards/contracts (if awarded/contracted) >
    member budget_cny > max_price_cny > candidate_rank1_amount_cny (only when candidate_published).
    """
    p_eff = _valid_project_cny(extract_fact_amounts_cny(project_doc).get("effective_amount_cny"))
    if p_eff is not None or not member_contents:
        return p_eff
    from .lifecycle import notice_timeline_sort_key

    sorted_members = sorted(
        (mc for mc in member_contents if isinstance(mc, dict)),
        key=notice_timeline_sort_key,
    )
    m_metas = [extract_fact_amounts_cny(mc) for mc in sorted_members]
    if project_doc.get("stage") in (
        "awarded",
        "contracted",
        "accepted",
        "partially_accepted",
        "acceptance_failed",
    ):
        aw_vals = [
            v for mc, mm in zip(sorted_members, m_metas)
            if mc.get("notice_type") in ("award", "contract")
            and (v := _valid_project_cny(mm.get("award_amount_cny"))) is not None
        ]
        if aw_vals:
            return aw_vals[-1]
    pref_keys = (
        ("budget_cny", "max_price_cny", "candidate_rank1_amount_cny")
        if project_doc.get("stage") == "candidate_published"
        else ("budget_cny", "max_price_cny")
    )
    for pk in pref_keys:
        vals = [
            v for mm in m_metas
            if (v := _valid_project_cny(mm.get(pk))) is not None
        ]
        if vals:
            return vals[-1]
    return None
