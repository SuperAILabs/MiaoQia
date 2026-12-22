"""Unified NoticeInvariantSpec shared by deterministic extractors, LLM micro-arbiters, and overlays.

Zero regexes: purely verbatim span anchoring and algebraic/topological invariants.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from miaoqia.sdk import Document
from miaoqia.sdk.document import Span
from miaoqia.sdk.extraction import verify_quote_span as _sdk_verify_quote_span
from miaoqia.sdk.zh import parse_strict_grouped_decimal

_MAX_PRICE_BUDGET_RATIO = Decimal("1.2")
_WAN_SCALE_LO = Decimal("9000")
_WAN_SCALE_HI = Decimal("11000")


def _cny_money_decimal(obj: object) -> Decimal | None:
    if not isinstance(obj, Mapping):
        return None
    currency = str(obj.get("currency") or "CNY").strip().upper()
    if currency not in ("", "CNY"):
        return None
    d = parse_strict_grouped_decimal(obj.get("value"))
    if d is None or d <= 0:
        return None
    return d


@dataclass
class NoticeInvariantResult:
    """Outcome of checking/enforcing NoticeInvariantSpec on a candidate notice fact."""

    ok: bool = True
    violations: list[dict[str, Any]] = field(default_factory=list)
    repairs: list[str] = field(default_factory=list)
    origin_typo_fields: list[str] = field(default_factory=list)


class NoticeInvariantSpec:
    """Single source of truth for verbatim grounding, table-row locality, and money algebra."""

    @staticmethod
    def verify_quote_span(
        doc: Document,
        quote: str,
        *,
        block: int | None = None,
        row: int | None = None,
    ) -> Span | None:
        """Anchor ``quote`` verbatim in ``doc`` with optional ``block`` and table ``row`` constraints."""
        sp = _sdk_verify_quote_span(doc, quote, hint_block=block)
        if sp is None:
            return None
        if block is not None and sp.block != block:
            return None
        if row is not None and getattr(sp, "row", None) != row:
            return None
        return sp

    @staticmethod
    def check_table_row_locality(
        doc: Document,
        spans_by_field: Mapping[str, Span | None],
    ) -> bool:
        """Ensure spans bound to the same table block share the exact same ``row`` index."""
        row_by_table_block: dict[int, int] = {}
        for sp in spans_by_field.values():
            if sp is None:
                continue
            r_idx = getattr(sp, "row", None)
            if r_idx is None:
                continue
            if 0 <= sp.block < len(doc.blocks) and doc.blocks[sp.block].get("kind") != "table":
                continue
            prev_row = row_by_table_block.get(sp.block)
            if prev_row is not None and prev_row != r_idx:
                return False
            row_by_table_block[sp.block] = r_idx
        return True

    @staticmethod
    def check_max_price_vs_budget(
        budget_cny: Decimal | None,
        max_price_cny: Decimal | None,
        *,
        ratio_limit: Decimal = _MAX_PRICE_BUDGET_RATIO,
    ) -> str | None:
        """Return violation code when ``max_price_cny > budget_cny * ratio_limit``, else ``None``."""
        if budget_cny is None or max_price_cny is None or budget_cny <= 0 or max_price_cny <= 0:
            return None
        ratio = max_price_cny / budget_cny
        if _WAN_SCALE_LO <= ratio <= _WAN_SCALE_HI:
            return "max_price_10000x_wan_scale"
        if max_price_cny > budget_cny * ratio_limit:
            return "max_price_exceeds_budget_1_2x"
        return None

    @staticmethod
    def check_lot_award_conservation(
        notice_award_cny: Decimal | None,
        lot_awards_cny: Sequence[Decimal],
        *,
        tolerance: Decimal = Decimal("1.05"),
    ) -> bool:
        """Verify ``sum(lot_awards_cny) <= notice_award_cny * tolerance`` when both sides are positive."""
        if notice_award_cny is None or notice_award_cny <= 0:
            return True
        pos = [x for x in lot_awards_cny if x is not None and x > 0]
        if not pos:
            return True
        return sum(pos, Decimal(0)) <= notice_award_cny * tolerance

    @staticmethod
    def check_item_price_arithmetic(
        unit_price: Decimal | None,
        qty: Decimal | None,
        total_price: Decimal | None,
        *,
        rel_tol: Decimal = Decimal("0.015"),
    ) -> bool | None:
        """Verify ``unit_price * qty ≈ total_price`` when all three values are positive."""
        if (
            unit_price is None
            or qty is None
            or total_price is None
            or unit_price <= 0
            or qty <= 0
            or total_price <= 0
        ):
            return None
        expected = unit_price * qty
        tol = max(Decimal("1"), total_price * rel_tol)
        return abs(expected - total_price) <= tol

    @classmethod
    def enforce_notice_money_invariants(
        cls,
        fact: dict[str, Any],
        *,
        ratio_limit: Decimal = _MAX_PRICE_BUDGET_RATIO,
    ) -> list[str]:
        """Drop corrupt lot-level and notice-level ``max_price`` values exceeding ``budget * 1.2``."""
        repairs: list[str] = []
        lots = [lot for lot in (fact.get("lots") or ()) if isinstance(lot, dict)]
        for idx, lot in enumerate(lots):
            l_bgt = _cny_money_decimal(lot.get("budget"))
            l_mp = _cny_money_decimal(lot.get("max_price"))
            code = cls.check_max_price_vs_budget(l_bgt, l_mp, ratio_limit=ratio_limit)
            if code is not None:
                lot.pop("max_price", None)
                lk = str(lot.get("lot_key") or idx + 1)
                repairs.append(f"dropped_lot_max_price:{lk}:{code}")

        # Compute effective budget: prefer top-level, else sum non-"all" lot budgets (mirrors projection).
        eff_bgt = _cny_money_decimal(fact.get("budget"))
        if eff_bgt is None:
            real_lots = [lot for lot in lots if lot.get("lot_key") != "all"]
            lot_bgts: list[Decimal] = []
            all_valid = bool(real_lots)
            for lot in real_lots:
                lb = _cny_money_decimal(lot.get("budget"))
                if lb is None:
                    all_valid = False
                    break
                lot_bgts.append(lb)
            if all_valid and lot_bgts:
                eff_bgt = sum(lot_bgts, Decimal(0))

        n_mp = _cny_money_decimal(fact.get("max_price"))
        code = cls.check_max_price_vs_budget(eff_bgt, n_mp, ratio_limit=ratio_limit)
        if code is not None:
            fact.pop("max_price", None)
            repairs.append(f"dropped_notice_max_price:{code}")

        # Lot-sum ceiling check when effective budget exists and top-level max_price is absent.
        if eff_bgt is not None and fact.get("max_price") is None:
            # Pass (a): drop individual unbudgeted lot max_price exceeding notice effective budget.
            for idx, lot in enumerate(lots):
                if lot.get("lot_key") == "all" or lot.get("budget") is not None:
                    continue
                l_mp = _cny_money_decimal(lot.get("max_price"))
                if l_mp is None:
                    continue
                l_code = cls.check_max_price_vs_budget(eff_bgt, l_mp, ratio_limit=ratio_limit)
                if l_code is not None:
                    lot.pop("max_price", None)
                    lk = str(lot.get("lot_key") or idx + 1)
                    repairs.append(f"dropped_lot_max_price_vs_notice_budget:{lk}:{l_code}")

            # Pass (b): detect summary/total-row double-count or excessive multi-lot max_price sum.
            def _remaining_lot_mps() -> list[tuple[int, dict[str, Any], Decimal]]:
                out: list[tuple[int, dict[str, Any], Decimal]] = []
                for idx, lot in enumerate(lots):
                    if lot.get("lot_key") == "all":
                        continue
                    l_mp = _cny_money_decimal(lot.get("max_price"))
                    if l_mp is not None:
                        out.append((idx, lot, l_mp))
                return out

            rem_mps = _remaining_lot_mps()
            if len(rem_mps) >= 2 and sum((x[2] for x in rem_mps), Decimal(0)) > eff_bgt * ratio_limit:
                bgt_tol = max(Decimal("1"), eff_bgt * Decimal("0.02"))
                total_mp = sum((x[2] for x in rem_mps), Decimal(0))
                for idx, lot, l_mp in list(rem_mps):
                    if abs(l_mp - eff_bgt) <= bgt_tol and (total_mp - l_mp) <= eff_bgt * Decimal("1.05"):
                        lot.pop("max_price", None)
                        lk = str(lot.get("lot_key") or idx + 1)
                        repairs.append(f"dropped_lot_summary_max_price_dup:{lk}")
                        total_mp -= l_mp
                        break
                rem_mps = _remaining_lot_mps()
                if len(rem_mps) >= 2 and sum((x[2] for x in rem_mps), Decimal(0)) > eff_bgt * ratio_limit:
                    for idx, lot, _ in rem_mps:
                        lot.pop("max_price", None)
                        lk = str(lot.get("lot_key") or idx + 1)
                        repairs.append(f"dropped_lot_max_price_sum_exceeds_budget:{lk}")
        return repairs
