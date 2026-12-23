"""Pure domain ledger for reconciling project lots, unnumbered contracts/awards, and money scope.

Zero database or subsystem imports (R5 pure). Zero regexes.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Decimal, InvalidOperation


def _to_positive_decimal(raw: object) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = raw.get("value") if isinstance(raw, Mapping) else raw
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d > 0 else None


def _within_tolerance(a: Decimal, b: Decimal, *, abs_tol: Decimal = Decimal("1"), rel_tol: Decimal = Decimal("0.005")) -> bool:
    diff = abs(a - b)
    limit = max(abs_tol, max(a, b) * rel_tol)
    return diff <= limit


def _find_unique_subset_match(
    target: Decimal,
    lot_amounts: Sequence[tuple[str, Decimal]],
    *,
    max_items: int = 12,
) -> list[str] | None:
    """Find a unique subset of size >= 1 whose amounts sum to target within tolerance."""
    n = len(lot_amounts)
    if n < 1 or n > max_items:
        return None
    matches: list[list[str]] = []

    def _dfs(idx: int, chosen: list[str], acc: Decimal) -> None:
        if len(matches) >= 2:
            return
        if len(chosen) >= 1 and _within_tolerance(acc, target):
            matches.append(list(chosen))
            return
        if idx >= n or acc > target + max(Decimal("1"), target * Decimal("0.005")):
            return
        lk, amt = lot_amounts[idx]
        chosen.append(lk)
        _dfs(idx + 1, chosen, acc + amt)
        chosen.pop()
        _dfs(idx + 1, chosen, acc)

    _dfs(0, [], Decimal(0))
    return matches[0] if len(matches) == 1 else None


class ProjectLotLedger:
    """Single source of truth for unnumbered contract/award absorption and multi-lot money scoping."""

    @staticmethod
    def match_unnumbered_contract_to_lots(
        *,
        notice_type: str,
        notice_amount: object,
        candidate_lot_keys: Sequence[str],
        lot_award_amounts: Mapping[str, object],
    ) -> list[str]:
        """Return named lot keys absorbed by an unnumbered contract or award.

        - If exactly 1 sibling lot matches the supplier/bidder, return ``[that_lot]``.
        - If >= 2 sibling lots match the same supplier AND the notice amount equals either
          the full sum or a unique subset sum of those matched lots' award amounts (within
          ``max(1 CNY, 0.5%)``), return those matched lot keys so no duplicate synthetic
          ``k:1`` lot is minted beside the named lots (closes R34-P0 1.5x-2.0x double-count).
        """
        if not candidate_lot_keys:
            return []
        if len(candidate_lot_keys) == 1:
            return [candidate_lot_keys[0]]
        if notice_type not in ("contract", "award"):
            return []
        target = _to_positive_decimal(notice_amount)
        if target is None:
            return []
        priced_lots: list[tuple[str, Decimal]] = []
        for lk in candidate_lot_keys:
            d = _to_positive_decimal(lot_award_amounts.get(lk))
            if d is not None:
                priced_lots.append((lk, d))
        if len(priced_lots) == 1:
            if _within_tolerance(target, priced_lots[0][1]):
                return [priced_lots[0][0]]
            return []
        if len(priced_lots) < 2:
            return []
        full_sum = sum((amt for _, amt in priced_lots), Decimal(0))
        if _within_tolerance(target, full_sum):
            return [lk for lk, _ in priced_lots]
        exact_single = [lk for lk, amt in priced_lots if _within_tolerance(target, amt)]
        if len(exact_single) == 1:
            return exact_single
        subset = _find_unique_subset_match(target, priced_lots)
        return subset if subset is not None else []

    @staticmethod
    def find_redundant_unpartitioned_contract_keys(
        lots: Iterable[Mapping[str, object]],
        *,
        unpartitioned_keys: frozenset[str],
        protected_lot_keys: frozenset[str] = frozenset(),
    ) -> list[int]:
        """Identify indices of synthetic unpartitioned ``contracted`` lots that duplicate named awarded lots.

        Used as an idempotent ledger guard when reconciling project-level ``lots`` and
        ``award_amount`` totals so historical or fallback ``lot_key="1"`` contract rows
        cannot double-count named awarded lots. Lots backed by a real multi-lot award
        (``protected_lot_keys``) are never deleted.
        """
        lot_list = list(lots)
        if len(lot_list) < 2:
            return []
        named_awards: list[tuple[str, Decimal]] = []
        named_winner_amts: list[tuple[frozenset[str], Decimal]] = []
        candidate_idxs: list[tuple[int, Decimal, frozenset[str]]] = []

        def _winner_set(lot: Mapping[str, object]) -> frozenset[str]:
            ws = lot.get("winners")
            if not isinstance(ws, Sequence) or isinstance(ws, (str, bytes)):
                return frozenset()
            out: set[str] = set()
            for w in ws:
                if isinstance(w, Mapping):
                    nm = str(w.get("name_raw") or w.get("name") or "").strip().lower().replace(" ", "")
                    if nm:
                        out.add(nm)
            return frozenset(out)

        for idx, lot in enumerate(lot_list):
            lk = str(lot.get("lot_key") or "1").strip()
            status = str(lot.get("status") or "").strip()
            amt = _to_positive_decimal(lot.get("award_amount"))
            if amt is None:
                continue
            wset = _winner_set(lot)
            if lk.lower() in unpartitioned_keys and status == "contracted" and lk not in protected_lot_keys:
                candidate_idxs.append((idx, amt, wset))
            elif (lk.lower() not in unpartitioned_keys or lk in protected_lot_keys) and status in ("awarded", "contracted"):
                named_awards.append((lk, amt))
                named_winner_amts.append((wset, amt))
        if not candidate_idxs or not named_awards:
            return []
        named_sum = sum((amt for _, amt in named_awards), Decimal(0))
        redundant: list[int] = []
        for idx, c_amt, c_wset in candidate_idxs:
            if _within_tolerance(c_amt, named_sum):
                redundant.append(idx)
            elif c_wset and any(
                nwset and (c_wset & nwset) and _within_tolerance(c_amt, namt)
                for nwset, namt in named_winner_amts
            ):
                redundant.append(idx)
            elif len(named_awards) >= 2 and _find_unique_subset_match(c_amt, named_awards) is not None:
                redundant.append(idx)
        return redundant

    @staticmethod
    def should_suppress_partial_project_money(
        *,
        lots_with_money_count: int,
        total_confirmed_lots: int,
    ) -> bool:
        """Never promote a single sub-package budget/max_price to project summary on a multi-lot project."""
        return total_confirmed_lots >= 2 and 0 < lots_with_money_count < total_confirmed_lots

    @staticmethod
    def extract_notice_money_amount(notice: Mapping[str, object], lot: Mapping[str, object] | None = None) -> Decimal | None:
        """Read the best positive monetary amount from a contract/award notice or lot dict."""
        if lot is not None:
            for k in ("award_amount", "amount", "contract_amount"):
                if (d := _to_positive_decimal(lot.get(k))) is not None:
                    return d
            win_sum = Decimal(0)
            win_hits = 0
            for br in (lot.get("bid_results") or ()):
                if isinstance(br, Mapping) and br.get("is_winner", True) and br.get("result_kind") != "framework_shortlist":
                    p = _to_positive_decimal(br.get("price"))
                    if p is not None:
                        win_sum += p
                        win_hits += 1
            if win_hits > 0:
                return win_sum
        if (d := _to_positive_decimal(notice.get("award_amount"))) is not None:
            return d
        ctr = notice.get("contract")
        if isinstance(ctr, Mapping) and str(ctr.get("amount_kind") or "").strip().lower() not in ("ceiling", "estimated"):
            if (d := _to_positive_decimal(ctr.get("amount"))) is not None:
                return d
        return None
