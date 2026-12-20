"""Shared pure consortium-folding helper used by procurement extractors and domain merge policies."""
from __future__ import annotations

from collections.abc import Callable

from .orgs import clean_org_name


def fold_same_rank_candidate_consortiums(
    bid_results: list[dict],
    *,
    fold_shared_same_price: bool = False,
    price_norm_fn: Callable[[object], str | None] | None = None,
) -> list[dict]:
    """Fold same-rank multi-row candidate entries representing consortium partners into lead + consortium_members."""
    if len(bid_results) < 2:
        return bid_results
    by_rank: dict[int, list[int]] = {}
    for idx, br in enumerate(bid_results):
        r = br.get("rank")
        if isinstance(r, int) and not isinstance(r, bool) and r >= 1 and br.get("stage") == "candidate":
            by_rank.setdefault(r, []).append(idx)
    skip_indices: set[int] = set()
    for idxs in by_rank.values():
        if len(idxs) < 2:
            continue
        group = [bid_results[i] for i in idxs]
        all_no_price = all("price" not in g for g in group)
        has_consortium_cue = any(bool(g.get("consortium_members")) for g in group)
        prices: set[str] = set()
        for g in group:
            pr = g.get("price")
            if isinstance(pr, dict) and pr.get("value") is not None:
                raw_v = pr.get("value")
                norm_v = price_norm_fn(raw_v) if price_norm_fn is not None else None
                key_v = norm_v or str(raw_v).strip()
                if key_v:
                    prices.add(key_v)
        shared_same_price = fold_shared_same_price and len(prices) == 1 and all("price" in g for g in group)
        if not (all_no_price or has_consortium_cue or shared_same_price):
            continue
        if len(prices) > 1:
            continue
        lead = bid_results[idxs[0]]
        lead_name = ((lead.get("bidder") or {}).get("name_raw") or "").strip()
        seen = {(clean_org_name(lead_name) or lead_name).lower()} if lead_name else set()
        members = list(lead.get("consortium_members") or ())
        for m in members:
            if isinstance(m, dict):
                mn = (m.get("name_raw") or "").strip()
                if mn:
                    seen.add((clean_org_name(mn) or mn).lower())
        for extra_idx in idxs[1:]:
            skip_indices.add(extra_idx)
            eb = bid_results[extra_idx].get("bidder")
            if isinstance(eb, dict):
                en = (eb.get("name_raw") or "").strip()
                ek = (clean_org_name(en) or en).lower()
                if en and ek not in seen:
                    seen.add(ek)
                    members.append(eb)
            for em in bid_results[extra_idx].get("consortium_members") or ():
                if isinstance(em, dict):
                    mn = (em.get("name_raw") or "").strip()
                    mk = (clean_org_name(mn) or mn).lower()
                    if mn and mk not in seen:
                        seen.add(mk)
                        members.append(em)
        if members:
            lead["consortium_members"] = members
    if not skip_indices:
        return bid_results
    return [br for idx, br in enumerate(bid_results) if idx not in skip_indices]
