"""Pure projection from a validated INF-PROC tendering.notice fact into structured columns.

Strictly preserves MiaoQia's semantic invariants:
- Missing fields stay None (never fabricated).
- CNY numeric columns only populate when currency == 'CNY' (never converted or inferred from rates).
- Only award-stage or explicitly winning bid_results populate winner_names/winner_usccs.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation

MAX_PROJECT_CODE_CHARS = 128
MAX_PROJECT_CODE_BYTES = 512
MAX_BUYER_NAME_BYTES = 1024


def _text_value(obj: object) -> str | None:
    if isinstance(obj, dict):
        v = obj.get("value")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _safe_project_code(obj: object) -> str | None:
    cleaned = _text_value(obj)
    if cleaned is None:
        return None
    if "\n" in cleaned or "\r" in cleaned:
        return None
    if len(cleaned) > MAX_PROJECT_CODE_CHARS or len(cleaned.encode("utf-8")) > MAX_PROJECT_CODE_BYTES:
        return None
    return cleaned


def _safe_buyer_name(buyer: dict) -> str | None:
    raw = buyer.get("name_raw")
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned.encode("utf-8")) > MAX_BUYER_NAME_BYTES:
        return None
    return cleaned


def _cny_decimal(obj: object) -> Decimal | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("currency") != "CNY":
        return None
    raw = obj.get("value")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        val = Decimal(raw.strip())
    except InvalidOperation:
        return None
    if not val.is_finite():
        return None
    return val


def _derive_award_amount_cny(fact: dict) -> Decimal | None:
    if fact.get("award_amount") is not None:
        return _cny_decimal(fact.get("award_amount"))
    if fact.get("notice_type") == "contract":
        contract = fact.get("contract")
        if isinstance(contract, dict) and contract.get("amount_kind") not in ("ceiling", "estimated"):
            return _cny_decimal(contract.get("amount"))
        return None
    if fact.get("notice_type") != "award":
        return None
    if fact.get("result_details_pending") is True:
        return None
    winners: list[dict] = []
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            if (
                br.get("stage") == "award"
                and br.get("result_kind") != "framework_shortlist"
                and br.get("is_winner") is not False
            ):
                winners.append(br)
    if not winners:
        return None
    total = Decimal(0)
    for br in winners:
        if br.get("price_kind") != "total":
            return None
        price = _cny_decimal(br.get("price"))
        if price is None:
            return None
        total += price
    return total


def _instant_dt(obj: object) -> datetime | None:
    if isinstance(obj, dict):
        v = obj.get("value")
        if isinstance(v, str) and v.strip():
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
    elif isinstance(obj, str) and obj.strip():
        return datetime.fromisoformat(obj.replace("Z", "+00:00"))
    return None


def _add_unique(target: list[str], seen: set[str], value: object) -> None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            target.append(cleaned)


def _collect_org(org: object, names: list[str], seen_names: set[str], usccs: list[str], seen_usccs: set[str]) -> None:
    if not isinstance(org, dict):
        return
    _add_unique(names, seen_names, org.get("name_raw"))
    _add_unique(usccs, seen_usccs, org.get("uscc"))


def extract_notice_current(fact: dict, *, source_id: str) -> dict:
    """Extract typed columns for dom_proc_notices_current from a full tendering.notice fact."""
    buyer = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    location = fact.get("location") if isinstance(fact.get("location"), dict) else {}

    winner_names: list[str] = []
    seen_winner_names: set[str] = set()
    winner_usccs: list[str] = []
    seen_winner_usccs: set[str] = set()
    categories: list[str] = []
    seen_categories: set[str] = set()
    bid_submission_at: datetime | None = None

    for sc in fact.get("subject_categories") or []:
        if isinstance(sc, dict):
            cat = sc.get("category")
            if isinstance(cat, dict):
                _add_unique(categories, seen_categories, cat.get("code"))

    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        for item in lot.get("items") or []:
            if isinstance(item, dict):
                for cat in item.get("categories") or []:
                    if isinstance(cat, dict):
                        _add_unique(categories, seen_categories, cat.get("code"))
        for ddl in lot.get("deadlines") or []:
            if isinstance(ddl, dict) and ddl.get("type") == "bid_submission":
                at = _instant_dt(ddl.get("at"))
                if at is not None and (bid_submission_at is None or at < bid_submission_at):
                    bid_submission_at = at
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            if br.get("stage") == "award" or br.get("is_winner") is True:
                _collect_org(br.get("bidder"), winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)
                for member in br.get("consortium_members") or []:
                    _collect_org(member, winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)

    # Contract notices also carry an explicit awarded supplier.
    contract = fact.get("contract")
    if isinstance(contract, dict) and fact.get("notice_type") == "contract":
        _collect_org(contract.get("supplier"), winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)

    title = _text_value(fact.get("title")) or ""
    observed_at = _instant_dt(fact.get("observed_at"))
    recorded_at = _instant_dt(fact.get("recorded_at"))
    if observed_at is None or recorded_at is None:
        raise ValueError("notice fact requires observed_at and recorded_at")

    return {
        "fact_id": fact["id"],
        "current_version": int(fact["version"]),
        "source_id": source_id,
        "notice_type": fact["notice_type"],
        "trading_system": fact.get("trading_system"),
        "method": fact.get("method"),
        "procurement_category": fact.get("procurement_category"),
        "title": title,
        "project_code": _safe_project_code(fact.get("project_code")),
        "project_id": fact.get("project_id"),
        "buyer_name": _safe_buyer_name(buyer),
        "buyer_uscc": buyer.get("uscc") if isinstance(buyer.get("uscc"), str) else None,
        "winner_names": winner_names,
        "winner_usccs": winner_usccs,
        "categories": categories,
        "region_code": location.get("code") if isinstance(location.get("code"), str) else None,
        "budget_cny": _cny_decimal(fact.get("budget")),
        "award_amount_cny": _derive_award_amount_cny(fact),
        "published_at": _instant_dt(fact.get("published_at")),
        "bid_submission_at": bid_submission_at,
        "observed_at": observed_at,
        "recorded_at": recorded_at,
    }
