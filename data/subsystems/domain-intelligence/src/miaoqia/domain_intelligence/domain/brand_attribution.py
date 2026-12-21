"""Pure domain rules for lot- and winner-scoped brand attribution.

Zero database or subsystem imports (R5 pure). Zero regexes.
Prevents cross-lot brand × winner Cartesian joins in search and analytics.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping


def classify_brand_attribution_scope(
    *,
    lot_key_norm: str | None,
    winner_count_in_lot: int,
    brand_count_in_lot: int,
    has_explicit_winner_brand: bool = False,
) -> str:
    """Return ``lot_exact``, ``supplier_exact``, or ``notice_unscoped``."""
    lk = (lot_key_norm or "").strip().lower()
    if has_explicit_winner_brand:
        return "supplier_exact"
    if lk and lk not in ("all", "default", "unpartitioned") and winner_count_in_lot <= 1:
        return "lot_exact"
    if brand_count_in_lot == 1 and winner_count_in_lot == 1:
        return "lot_exact"
    return "notice_unscoped"


def resolve_exact_brands_for_winner(
    winner_row: Mapping[str, object],
    brand_lines: Iterable[Mapping[str, object]],
) -> list[str]:
    """Return canonical brand names bound strictly to ``winner_row`` without cross-lot spillover.

    A brand line matches ``winner_row`` ONLY when:
    1. Its ``brands`` list directly on ``winner_row`` is populated, OR
    2. A brand line shares the same ``lot_key_norm`` AND either:
       - lists ``winner_org_id`` explicitly in ``winner_org_ids`` (and is the sole winner on that brand line,
         or the winner line itself carries the brand), OR
       - ``winner_org_ids`` is empty and the brand line's ``attribution_scope`` is ``lot_exact``.
    """
    seen: set[str] = set()
    out: list[str] = []

    def _add(b: object) -> None:
        if isinstance(b, str):
            s = b.strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)

    for b in (winner_row.get("brands") or ()):
        _add(b)
    if out:
        return out

    w_lk = str(winner_row.get("lot_key_norm") or "1").strip()
    w_oid = str(winner_row.get("winner_org_id") or "").strip()
    w_sa = bool(winner_row.get("is_stage_active"))
    w_pa = bool(winner_row.get("is_project_active"))
    for bl in brand_lines:
        if bool(bl.get("is_content_dup")):
            continue
        if w_pa and not bool(bl.get("is_project_active")) and not bool(bl.get("is_stage_active")):
            continue
        if not w_pa and w_sa and not bool(bl.get("is_stage_active")):
            continue
        b_lk = str(bl.get("lot_key_norm") or "1").strip()
        if b_lk != w_lk:
            continue
        b_oids = [str(x).strip() for x in (bl.get("winner_org_ids") or ()) if isinstance(x, str) and str(x).strip()]
        if b_oids:
            if w_oid and w_oid in b_oids and (len(b_oids) == 1 or str(bl.get("attribution_basis") or "") != "equal_split"):
                _add(bl.get("brand"))
        elif str(bl.get("attribution_scope") or "") == "lot_exact":
            _add(bl.get("brand"))
    return out
