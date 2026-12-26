"""Strategy & Factory pattern implementations for notice award-line extraction.

Replaces the 995-line procedural `if stage == ...` monolith in `domain/award_lines.py`
with cohesive, single-responsibility Strategy classes dispatched by `NoticeLineExtractorFactory`.
Zero SQLAlchemy, psycopg, or kernel imports (import-linter R5 safe), zero new compiled regexes.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import extract_explicit_lot_key

from .bidder_merge import BidderMergePolicy
from .notice_projection import (
    MAX_CNY_AMOUNT,
    _bid_entry_total_cny,
    _cny_decimal,
    _extract_items_brands,
    _is_budget_mismatch_tiny_amount,
    _is_implausible_small_facility_amount,
    _is_implausible_tiny_unit_rate,
    _is_implausible_unscaled_works_amount,
    _owner_brands_exact_or_branch,
    _text_value,
    extract_fact_amounts_cny,
)

_VOIDED_ENDINGS: frozenset[str] = frozenset({
    "voided", "failed_bid", "abandoned", "failed", "cancelled", "terminated",
})
_MAINTENANCE_CUES: tuple[str, ...] = ("维保", "维修保养", "维护保养", "保修服务", "运维服务")


@dataclass(frozen=True)
class NoticeLineContext:
    """Immutable normalized context passed to concrete `NoticeLineExtractionStrategy` instances."""

    fact: Mapping[str, Any]
    proj: Mapping[str, Any]
    fact_id: str
    fact_version: int
    source_id: str
    notice_type: str
    stage: str
    stage_rank: int
    title: str
    project_code: str | None
    proc_cat: str | None
    categories: list[str]
    is_medical: bool
    notice_brands: list[str]
    lots: list[dict[str, Any]]
    total_lots: int
    budget_cny: Decimal | None
    max_price_cny: Decimal | None
    notice_award_cny: Decimal | None
    works_floor: Decimal | None
    award_ev_fallback: str | None
    budget_ev_fallback: str | None
    title_ev_fallback: str | None
    make_row: Callable[..., dict[str, Any]]
    effective_lot_key: Callable[..., str]
    canonical_lot_key: Callable[[object], str]
    collect_br_members: Callable[[dict[str, Any]], list[tuple[str, str | None, str | None, bool]]]
    extract_member_list: Callable[[object], list[tuple[str, str | None, str | None]]]
    explicit_item_price_cny: Callable[[dict[str, Any]], tuple[Decimal | None, str | None]]
    item_brand_ev: Callable[..., str | None]
    valid_ev_ref: Callable[[object], str | None]
    safe_org_id: Callable[[str | None, str | None], str | None]
    split_dec: Callable[[Decimal, int], list[Decimal]]
    award_sanitized_rejected: bool = False

    @property
    def is_maintenance_notice(self) -> bool:
        return any(cue in (self.title or "") for cue in _MAINTENANCE_CUES)


class NoticeLineExtractionStrategy(Protocol):
    """Strategy interface for extracting normalized `dom_award_lines` rows from a notice."""

    def extract(self, ctx: NoticeLineContext) -> list[dict[str, Any]]: ...


def _item_signature(ctx: NoticeLineContext, it: dict[str, Any]) -> tuple[str, str, str, str]:
    tp = it.get("total_price")
    up = it.get("unit_price")
    price_raw = (tp.get("raw") if isinstance(tp, dict) else None) or (
        up.get("raw") if isinstance(up, dict) else None
    )
    return (
        _text_value(it.get("name")) or "",
        _text_value(it.get("brand")) or "",
        _text_value(it.get("model")) or "",
        str(price_raw or (ctx.explicit_item_price_cny(it)[0] or "")),
    )


def _merge_unique_awarded_items(
    ctx: NoticeLineContext,
    old_items: list[dict[str, Any]],
    new_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    seen_sigs = {_item_signature(ctx, it) for it in old_items}
    extra = [it for it in new_items if _item_signature(ctx, it) not in seen_sigs]
    return old_items + extra if extra else old_items


def _check_explicit_items_sum(
    ctx: NoticeLineContext,
    items: list[dict[str, Any]],
    reference_price: Decimal | None,
    *,
    require_missing_raw_price_fields: Mapping[str, Any] | None = None,
) -> tuple[bool, Decimal, list[tuple[int, dict[str, Any], Decimal, str | None]]]:
    priced: list[tuple[int, dict[str, Any], Decimal, str | None]] = []
    for it_idx, it in enumerate(items):
        ip, iev = ctx.explicit_item_price_cny(it)
        if ip is not None:
            priced.append((it_idx, it, ip, iev))
    if len(priced) < 2:
        return False, Decimal(0), priced
    items_sum = sum((p[2] for p in priced), Decimal(0))
    if reference_price is not None:
        tol = max(Decimal("1.00"), reference_price * Decimal("0.005"))
        return abs(items_sum - reference_price) <= tol, items_sum, priced
    if require_missing_raw_price_fields is not None:
        if require_missing_raw_price_fields.get("price") is not None or require_missing_raw_price_fields.get("amount") is not None:
            return False, items_sum, priced
    return items_sum <= MAX_CNY_AMOUNT, items_sum, priced


class AwardStageLineStrategy:
    """Extract winner/consortium share rows for `stage == 'award'` notices."""

    def extract(self, ctx: NoticeLineContext) -> list[dict[str, Any]]:
        winning_entries = self._collect_winning_entries(ctx)
        if not winning_entries:
            return self._build_empty_award_fallback(ctx)
        winning_entries = self._reconcile_notice_award_ceiling(ctx, winning_entries)
        return self._emit_winning_rows(ctx, winning_entries)

    def _collect_winning_entries(self, ctx: NoticeLineContext) -> list[tuple]:
        winning_entries: list[tuple] = []
        seen_lot_entry_pos: dict[tuple[str, str, str], tuple[list, int]] = {}
        for lot_idx, lot in enumerate(ctx.lots):
            lot_ending = lot.get("ending")
            if isinstance(lot_ending, dict) and lot_ending.get("ending_type") in _VOIDED_ENDINGS:
                continue
            lot_name = _text_value(lot.get("name"))
            lkey = ctx.effective_lot_key(
                lot.get("lot_key"),
                total_lots=ctx.total_lots,
                title=ctx.title,
                project_code=ctx.project_code,
                lot_name=lot_name,
            )
            lot_entries = self._collect_single_lot_entries(ctx, lot, lkey, seen_lot_entry_pos)
            for b_idx, br, members, br_price, br_price_ev in lot_entries:
                winning_entries.append((lot_idx, lkey, lot_name, b_idx, br, members, br_price, br_price_ev))
        return winning_entries

    def _collect_single_lot_entries(
        self,
        ctx: NoticeLineContext,
        lot: dict[str, Any],
        lkey: str,
        seen_lot_entry_pos: dict[tuple[str, str, str], tuple[list, int]],
    ) -> list[tuple]:
        br_list = list(lot.get("bid_results") or ())
        has_explicit_contract_award = (
            any(isinstance(b, dict) and b.get("result_kind") == "contract_award" for b in br_list)
            and any(isinstance(b, dict) and b.get("result_kind") is None and b.get("rank") is not None for b in br_list)
        )
        raw_award_entries: list[tuple[int, dict[str, Any]]] = []
        for br_idx, br in enumerate(br_list):
            if not isinstance(br, dict):
                continue
            if has_explicit_contract_award and br.get("result_kind") != "contract_award":
                continue
            is_award_win = (
                br.get("stage") == "award" and br.get("is_winner") is not False and br.get("result_kind") != "framework_shortlist"
            ) or br.get("is_winner") is True
            if is_award_win:
                raw_award_entries.append((br_idx, br))
        w_offset = len(br_list)
        for w_idx, w_entry in enumerate(lot.get("winners") or ()):
            if isinstance(w_entry, dict) and w_entry.get("result_kind") != "framework_shortlist":
                raw_award_entries.append((w_offset + w_idx, w_entry))

        if ctx.total_lots == 1 and len(raw_award_entries) >= 2:
            lot_aw_raw = lot.get("award_amount") if isinstance(lot.get("award_amount"), dict) else None
            notice_aw_raw = ctx.fact.get("award_amount") if isinstance(ctx.fact.get("award_amount"), dict) else None
            has_cp = isinstance((lot.get("conditions") or {}).get("contract_pricing"), dict)
            folded = BidderMergePolicy.fold_single_lot_award_consortiums(
                [e for _, e in raw_award_entries],
                title=ctx.title,
                procurement_category=ctx.proc_cat,
                total_lots=ctx.total_lots,
                notice_award_amount=lot_aw_raw or notice_aw_raw,
                has_contract_pricing=has_cp,
            )
            if len(folded) < len(raw_award_entries):
                raw_award_entries = [(raw_award_entries[i][0], e) for i, e in enumerate(folded)]

        lot_entries: list[tuple] = []
        for raw_idx, raw_entry in raw_award_entries:
            members = ctx.collect_br_members(raw_entry)
            if not members:
                continue
            br_price = _bid_entry_total_cny(raw_entry, ctx.title, allow_emall=True, min_amount=ctx.works_floor)
            if br_price is not None and (
                _is_budget_mismatch_tiny_amount(br_price, dict(ctx.fact))
                or _is_implausible_unscaled_works_amount(br_price, raw_entry.get("price"), ctx.title, dict(ctx.fact))
            ):
                br_price = None
            br_price_ev = ctx.valid_ev_ref(raw_entry.get("price")) if br_price is not None else None
            dedup_k = (
                lkey,
                (_canon.clean_org_name(members[0][0]) or members[0][0]).strip().lower(),
                str(br_price or ""),
            )
            existing_holder = seen_lot_entry_pos.get(dedup_k)
            if existing_holder is not None:
                holder_list, pos = existing_holder
                new_items = [it for it in (raw_entry.get("awarded_items") or ()) if isinstance(it, dict)]
                if new_items:
                    k_idx, k_entry, k_members, k_price, k_ev = holder_list[pos]
                    old_items = [it for it in (k_entry.get("awarded_items") or ()) if isinstance(it, dict)]
                    merged = _merge_unique_awarded_items(ctx, old_items, new_items)
                    if len(merged) > len(old_items):
                        holder_list[pos] = (k_idx, {**k_entry, "awarded_items": merged}, k_members, k_price, k_ev)
                continue
            seen_lot_entry_pos[dedup_k] = (lot_entries, len(lot_entries))
            lot_entries.append((raw_idx, raw_entry, members, br_price, br_price_ev))

        if len(lot_entries) == 1 and lot_entries[0][3] is None:
            lot_aw = _cny_decimal(lot.get("award_amount"), allow_multi_lot=True)
            if lot_aw is not None and not (
                _is_implausible_small_facility_amount(lot_aw, ctx.title)
                or _is_implausible_tiny_unit_rate(lot_aw, ctx.title, allow_emall=True)
                or _is_implausible_unscaled_works_amount(lot_aw, lot.get("award_amount"), ctx.title, dict(ctx.fact))
                or _is_budget_mismatch_tiny_amount(lot_aw, dict(ctx.fact))
            ):
                b0, br0, m0, _, _ = lot_entries[0]
                lot_entries[0] = (b0, br0, m0, lot_aw, ctx.valid_ev_ref(lot.get("award_amount")))
        return lot_entries

    def _build_empty_award_fallback(self, ctx: NoticeLineContext) -> list[dict[str, Any]]:
        non_voided = [
            (i, l) for i, l in enumerate(ctx.lots)
            if not (isinstance(l.get("ending"), dict) and l["ending"].get("ending_type") in _VOIDED_ENDINGS)
        ]
        if ctx.lots and not non_voided:
            v_lot = ctx.lots[0]
            v_name = _text_value(v_lot.get("name"))
            v_key = ctx.effective_lot_key(
                v_lot.get("lot_key"),
                total_lots=max(ctx.total_lots, 1),
                title=ctx.title,
                project_code=ctx.project_code,
                lot_name=v_name,
            )
            return [ctx.make_row(
                lot_key_norm=v_key, lot_name=v_name, lot_idx=0, br_idx=0, member_idx=0, item_idx=0,
                allocation_method="unallocated", is_budget_active=False, stage_override=("other", 0),
            )]
        first_idx, first_lot = non_voided[0] if non_voided else (0, {})
        first_name = _text_value(first_lot.get("name"))
        lkey = ctx.effective_lot_key(
            first_lot.get("lot_key"),
            total_lots=max(ctx.total_lots, 1),
            title=ctx.title,
            project_code=ctx.project_code,
            lot_name=first_name,
        )
        amt = ctx.notice_award_cny
        alloc = "lot_total" if amt is not None else ("budget_estimate" if (ctx.budget_cny or ctx.max_price_cny) is not None else "unallocated")
        return [ctx.make_row(
            lot_key_norm=lkey, lot_name=first_name, lot_idx=first_idx, br_idx=0, member_idx=0, item_idx=0,
            row_budget_cny=ctx.budget_cny, row_max_price_cny=ctx.max_price_cny,
            lot_amount_cny=amt, full_lot_award_cny=amt, pro_rata_amount_cny=amt,
            effective_amount_cny=amt or ctx.budget_cny or ctx.max_price_cny,
            allocation_method=alloc,
            amount_evidence_ref=ctx.award_ev_fallback if amt is not None else ctx.budget_ev_fallback,
        )]

    def _reconcile_notice_award_ceiling(self, ctx: NoticeLineContext, entries: list[tuple]) -> list[tuple]:
        n_aw = ctx.notice_award_cny
        if n_aw is None or n_aw <= 0:
            return entries
        if len(entries) == 1:
            e0 = entries[0]
            if e0[6] is not None and e0[6] > n_aw * Decimal("1.05"):
                return [(*e0[:6], n_aw, ctx.award_ev_fallback or e0[7])]
            return entries

        priced_sum = sum((e[6] for e in entries if e[6] is not None), Decimal(0))
        if priced_sum <= n_aw * Decimal("1.05"):
            return entries

        deduped: list[tuple] = []
        clone_pos: dict[tuple[str, Decimal], int] = {}
        for e in entries:
            if e[6] is not None:
                nm = e[5][0][0]
                ck = ((_canon.clean_org_name(nm) or nm).strip().lower(), e[6].quantize(Decimal("0.01")))
                if ck in clone_pos:
                    kpos = clone_pos[ck]
                    kept = deduped[kpos]
                    new_items = [it for it in (e[4].get("awarded_items") or ()) if isinstance(it, dict)]
                    if new_items:
                        old_items = [it for it in (kept[4].get("awarded_items") or ()) if isinstance(it, dict)]
                        merged = _merge_unique_awarded_items(ctx, old_items, new_items)
                        if len(merged) > len(old_items):
                            deduped[kpos] = (*kept[:4], {**kept[4], "awarded_items": merged}, *kept[5:])
                    continue
                clone_pos[ck] = len(deduped)
            deduped.append(e)

        priced_sum = sum((e[6] for e in deduped if e[6] is not None), Decimal(0))
        if priced_sum > n_aw * Decimal("1.05") and len({e[0] for e in deduped}) == 1:
            for rel in (Decimal("0.001"), Decimal("0.01")):
                tol = max(Decimal("1.00"), n_aw * rel)
                exact = [e for e in deduped if e[6] is not None and abs(e[6] - n_aw) <= tol]
                if exact:
                    return exact if len(exact) == 1 else [(*e[:6], None, None) for e in deduped]
            return [(*e[:6], None, None) for e in deduped]
        return deduped

    def _resolve_entry_brands(
        self,
        ctx: NoticeLineContext,
        *,
        br: dict[str, Any],
        aw_items: list[dict[str, Any]],
        members: list[tuple],
        lot_idx: int,
        lot_name: str | None,
        total_winning_entries: int,
        lot_winner_counts: Mapping[int, int],
        lot_name_counts: Mapping[str, int],
    ) -> list[str]:
        own_brands = _extract_items_brands(aw_items, is_medical=ctx.is_medical, is_awarded=True)
        if total_winning_entries <= 1:
            return _canon.filter_oem_single_winner_brands(
                own_brands or ctx.notice_brands,
                winner_names=[m[0] for m in members],
                awarded_item_brands=own_brands,
                is_maintenance=ctx.is_maintenance_notice,
            )
        oem_brands: list[str] = []
        if not ctx.is_maintenance_notice:
            for org_node in (br.get("bidder"), *(br.get("consortium_members") or ())):
                for bc in _owner_brands_exact_or_branch(org_node, allow_branch_strip=False):
                    if bc not in oem_brands:
                        oem_brands.append(bc)
        lot_brands: list[str] = []
        if lot_winner_counts.get(lot_idx, 0) == 1 and 0 <= lot_idx < len(ctx.lots):
            lot_obj = ctx.lots[lot_idx]
            lot_items = [it for it in (lot_obj.get("items") or ()) if isinstance(it, dict)]
            lot_brands.extend(_extract_items_brands(lot_items, is_medical=ctx.is_medical, is_awarded=False))
            if lot_name and lot_name_counts.get(lot_name, 0) == 1:
                for bc in _canon.extract_brands_from_text(lot_name, strong_only=True, is_medical=ctx.is_medical):
                    if bc not in lot_brands:
                        lot_brands.append(bc)
        return list(dict.fromkeys([*own_brands, *oem_brands, *lot_brands]))

    def _emit_winning_rows(self, ctx: NoticeLineContext, winning_entries: list[tuple]) -> list[dict[str, Any]]:
        unpriced = [e for e in winning_entries if e[6] is None]
        priced_sum = sum((e[6] for e in winning_entries if e[6] is not None), Decimal(0))
        equal_shares: list[Decimal] | None = None
        equal_idx = 0
        if unpriced and ctx.notice_award_cny is not None:
            if len(unpriced) == len(winning_entries):
                equal_shares = ctx.split_dec(ctx.notice_award_cny, len(unpriced))
            elif ctx.notice_award_cny > priced_sum:
                equal_shares = ctx.split_dec(ctx.notice_award_cny - priced_sum, len(unpriced))

        lot_winner_counts: dict[int, int] = {}
        lot_name_counts: dict[str, int] = {}
        lkey_entries: dict[str, list[tuple[list[tuple], Decimal | None]]] = {}
        for lot_obj in ctx.lots:
            ln = _text_value(lot_obj.get("name")) or ""
            if ln:
                lot_name_counts[ln] = lot_name_counts.get(ln, 0) + 1
        for l_idx, lk_e, _ln_e, _b_idx, _br_e, mem_e, bp_e, _bev_e in winning_entries:
            lot_winner_counts[l_idx] = lot_winner_counts.get(l_idx, 0) + 1
            lkey_entries.setdefault(lk_e, []).append((mem_e, bp_e))

        def _is_true_hybrid_lot(lk_k: str) -> bool:
            ents = lkey_entries.get(lk_k) or []
            if len(ents) < 2 or not any(len(m) >= 2 for m, _ in ents):
                return False
            if any(bp is None or bp <= 0 for _, bp in ents):
                return False
            seen_m: set[str] = set()
            for mems, _ in ents:
                cur_m = {(_canon.clean_org_name(m[0]) or m[0]).strip().lower() for m in mems if m[0]}
                if not cur_m.isdisjoint(seen_m):
                    return False
                seen_m.update(cur_m)
            return True

        hybrid_lkeys = {lk_k for lk_k in lkey_entries if _is_true_hybrid_lot(lk_k)}
        lkey_bid_seq: dict[str, int] = {}
        rows: list[dict[str, Any]] = []
        for lot_idx, lkey, lot_name, br_idx, br, members, br_price, br_price_ev in winning_entries:
            if lkey in hybrid_lkeys:
                b_ord = lkey_bid_seq.get(lkey, 0) + 1
                lkey_bid_seq[lkey] = b_ord
                eff_lkey = f"{lkey}::b{b_ord}"
            else:
                eff_lkey = lkey
            k_size = len(members)
            aw_items = [it for it in (br.get("awarded_items") or ()) if isinstance(it, dict)]
            use_exp, items_sum, priced_items = _check_explicit_items_sum(
                ctx, aw_items, br_price, require_missing_raw_price_fields=br
            )
            br_brands = self._resolve_entry_brands(
                ctx, br=br, aw_items=aw_items, members=members, lot_idx=lot_idx,
                lot_name=lot_name, total_winning_entries=len(winning_entries),
                lot_winner_counts=lot_winner_counts, lot_name_counts=lot_name_counts,
            )
            first_name = _text_value(aw_items[0].get("name")) if aw_items else None
            first_model = (_text_value(aw_items[0].get("model")) or _text_value(aw_items[0].get("spec"))) if aw_items else None
            br_brand_ev = ctx.item_brand_ev(aw_items[0], is_awarded=True) if aw_items else None
            if br_brand_ev is None and br_brands and len(winning_entries) > 1 and 0 <= lot_idx < len(ctx.lots):
                br_brand_ev = ctx.valid_ev_ref(ctx.lots[lot_idx].get("name")) or ctx.valid_ev_ref(br.get("bidder")) or ctx.title_ev_fallback

            if use_exp:
                auth_amt = br_price if br_price is not None else items_sum
                shares = ctx.split_dec(auth_amt, k_size)
                alloc = "consortium_pro_rata" if k_size > 1 else "explicit_line_price"
                lot_amt_val: Decimal | None = auth_amt
                amt_ev = (br_price_ev if br_price is not None else None) or priced_items[0][3] or ctx.award_ev_fallback
            elif br_price is not None:
                shares = ctx.split_dec(br_price, k_size)
                alloc = "consortium_pro_rata" if k_size > 1 else "lot_total"
                lot_amt_val = br_price
                amt_ev = br_price_ev or ctx.award_ev_fallback
            elif equal_shares is not None:
                entry_share = equal_shares[equal_idx]
                equal_idx += 1
                shares = ctx.split_dec(entry_share, k_size)
                is_solo_notice = len(winning_entries) == 1
                alloc = ("consortium_pro_rata" if k_size > 1 else "lot_total") if is_solo_notice else "equal_split"
                lot_amt_val = ctx.notice_award_cny if is_solo_notice else entry_share
                amt_ev = ctx.award_ev_fallback
            else:
                shares, alloc, lot_amt_val, amt_ev = [], "unallocated", None, None

            for m_idx, (w_name, w_uscc, w_ev, is_lead) in enumerate(members):
                pr_amt = shares[m_idx] if m_idx < len(shares) else None
                is_first = not rows
                rows.append(ctx.make_row(
                    lot_key_norm=eff_lkey, lot_name=lot_name, lot_idx=lot_idx, br_idx=br_idx, member_idx=m_idx, item_idx=0,
                    winner_name=w_name, winner_uscc=w_uscc, winner_org_id=ctx.safe_org_id(w_name, w_uscc),
                    winner_role="winner" if is_lead else "consortium_member",
                    consortium_size=k_size, is_lead=is_lead, brands=br_brands,
                    item_name=first_name, model_spec=first_model,
                    row_budget_cny=ctx.budget_cny if is_first else None,
                    row_max_price_cny=ctx.max_price_cny if is_first else None,
                    lot_amount_cny=lot_amt_val, full_lot_award_cny=lot_amt_val,
                    pro_rata_amount_cny=pr_amt, effective_amount_cny=pr_amt,
                    allocation_method=alloc, winner_evidence_ref=w_ev,
                    amount_evidence_ref=amt_ev, brand_evidence_ref=br_brand_ev,
                ))
        return rows


class ContractStageLineStrategy:
    """Extract contract signatory/consortium share rows for `stage == 'contract'` notices."""

    def extract(self, ctx: NoticeLineContext) -> list[dict[str, Any]]:
        contract = ctx.fact.get("contract") if isinstance(ctx.fact.get("contract"), dict) else {}
        first_lot = ctx.lots[0] if ctx.lots else {}
        first_name = _text_value(first_lot.get("name"))
        lkey = ctx.effective_lot_key(
            first_lot.get("lot_key"),
            total_lots=max(ctx.total_lots, 1),
            title=ctx.title,
            project_code=ctx.project_code,
            lot_name=first_name,
        )
        members = [
            (nm, us, ev, idx == 0)
            for idx, (nm, us, ev) in enumerate(ctx.extract_member_list(contract.get("supplier")))
        ]
        c_amt, c_amt_ev = self._resolve_contract_amount(ctx, contract)
        c_items = [it for it in (contract.get("items") or ()) if isinstance(it, dict)]
        use_exp, items_sum, priced_items = _check_explicit_items_sum(ctx, c_items, c_amt)
        own_c_brands = _extract_items_brands(c_items, is_medical=ctx.is_medical, is_awarded=True)
        c_brands = _canon.filter_oem_single_winner_brands(
            own_c_brands or ctx.notice_brands,
            winner_names=[m[0] for m in members],
            awarded_item_brands=own_c_brands,
            is_maintenance=ctx.is_maintenance_notice,
        )
        if not members:
            return [ctx.make_row(
                lot_key_norm=lkey, lot_name=first_name, lot_idx=0, br_idx=0, member_idx=0, item_idx=0,
                brands=c_brands, row_budget_cny=ctx.budget_cny, row_max_price_cny=ctx.max_price_cny,
                lot_amount_cny=c_amt, full_lot_award_cny=c_amt, pro_rata_amount_cny=c_amt,
                effective_amount_cny=c_amt,
                allocation_method="lot_total" if c_amt is not None else "unallocated",
                amount_evidence_ref=c_amt_ev,
            )]
        return self._emit_contract_member_rows(
            ctx, lkey=lkey, first_name=first_name, members=members, c_brands=c_brands,
            c_items=c_items, c_amt=c_amt, c_amt_ev=c_amt_ev,
            use_exp=use_exp, items_sum=items_sum, priced_items=priced_items,
        )

    def _resolve_contract_amount(self, ctx: NoticeLineContext, contract: Mapping[str, Any]) -> tuple[Decimal | None, str | None]:
        if ctx.award_sanitized_rejected:
            return None, None
        c_kind = str(contract.get("amount_kind") or "").strip().lower()
        c_raw_amt = None if c_kind in ("ceiling", "estimated") else _cny_decimal(contract.get("amount"))
        if ctx.notice_award_cny is not None:
            c_amt = ctx.notice_award_cny
            c_amt_ev = ctx.award_ev_fallback or ctx.valid_ev_ref(contract.get("amount"))
        else:
            c_amt = c_raw_amt
            c_amt_ev = ctx.valid_ev_ref(contract.get("amount")) or ctx.award_ev_fallback
        if c_amt is not None and (
            _is_implausible_small_facility_amount(c_amt, ctx.title)
            or _is_implausible_tiny_unit_rate(c_amt, ctx.title, allow_emall=True)
            or _is_implausible_unscaled_works_amount(c_amt, contract.get("amount"), ctx.title, dict(ctx.fact))
        ):
            return None, None
        return c_amt, c_amt_ev

    def _emit_contract_member_rows(
        self,
        ctx: NoticeLineContext,
        *,
        lkey: str,
        first_name: str | None,
        members: list[tuple[str, str | None, str | None, bool]],
        c_brands: list[str],
        c_items: list[dict[str, Any]],
        c_amt: Decimal | None,
        c_amt_ev: str | None,
        use_exp: bool,
        items_sum: Decimal,
        priced_items: list[tuple],
    ) -> list[dict[str, Any]]:
        k_size = len(members)
        first_it_name = _text_value(c_items[0].get("name")) if c_items else None
        first_it_model = (_text_value(c_items[0].get("model")) or _text_value(c_items[0].get("spec"))) if c_items else None
        c_brand_ev = ctx.item_brand_ev(c_items[0], is_awarded=True) if c_items else None
        if use_exp:
            auth_amt = c_amt if c_amt is not None else items_sum
            shares = ctx.split_dec(auth_amt, k_size)
            alloc = "consortium_pro_rata" if k_size > 1 else "explicit_line_price"
            c_lot_val: Decimal | None = auth_amt
            c_ev_final = (c_amt_ev if c_amt is not None else None) or priced_items[0][3]
        elif c_amt is not None:
            shares = ctx.split_dec(c_amt, k_size)
            alloc = "consortium_pro_rata" if k_size > 1 else "lot_total"
            c_lot_val = c_amt
            c_ev_final = c_amt_ev
        else:
            shares, alloc, c_lot_val, c_ev_final = [], "unallocated", None, None

        rows: list[dict[str, Any]] = []
        for m_idx, (w_name, w_uscc, w_ev, is_lead) in enumerate(members):
            pr_amt = shares[m_idx] if m_idx < len(shares) else None
            is_first = not rows
            rows.append(ctx.make_row(
                lot_key_norm=lkey, lot_name=first_name, lot_idx=0, br_idx=0, member_idx=m_idx, item_idx=0,
                winner_name=w_name, winner_uscc=w_uscc, winner_org_id=ctx.safe_org_id(w_name, w_uscc),
                winner_role="supplier" if is_lead else "consortium_member",
                consortium_size=k_size, is_lead=is_lead, brands=c_brands,
                item_name=first_it_name, model_spec=first_it_model,
                row_budget_cny=ctx.budget_cny if is_first else None,
                row_max_price_cny=ctx.max_price_cny if is_first else None,
                lot_amount_cny=c_lot_val, full_lot_award_cny=c_lot_val,
                pro_rata_amount_cny=pr_amt, effective_amount_cny=pr_amt,
                allocation_method=alloc, winner_evidence_ref=w_ev,
                amount_evidence_ref=c_ev_final, brand_evidence_ref=c_brand_ev,
            ))
        return rows


class CandidateStageLineStrategy:
    """Extract rank-aware candidate bid rows for `stage == 'candidate'` notices."""

    def extract(self, ctx: NoticeLineContext) -> list[dict[str, Any]]:
        merged_cands, cand_order = self._merge_candidates(ctx)
        rows = self._emit_candidate_rows(ctx, merged_cands, cand_order)
        if rows:
            return rows
        first_lot = ctx.lots[0] if ctx.lots else {}
        first_name = _text_value(first_lot.get("name"))
        lkey = ctx.effective_lot_key(
            first_lot.get("lot_key"),
            total_lots=max(ctx.total_lots, 1),
            title=ctx.title,
            project_code=ctx.project_code,
            lot_name=first_name,
        )
        c_r1 = ctx.proj.get("candidate_rank1_amount_cny")
        alloc = "lot_total" if c_r1 is not None else ("budget_estimate" if (ctx.budget_cny or ctx.max_price_cny) is not None else "unallocated")
        return [ctx.make_row(
            lot_key_norm=lkey, lot_name=first_name, lot_idx=0, br_idx=0, member_idx=0, item_idx=0,
            row_budget_cny=ctx.budget_cny, row_max_price_cny=ctx.max_price_cny,
            lot_amount_cny=c_r1, pro_rata_amount_cny=c_r1,
            effective_amount_cny=c_r1 or ctx.budget_cny or ctx.max_price_cny,
            candidate_rank1_amount_cny=c_r1, allocation_method=alloc,
            amount_evidence_ref=ctx.budget_ev_fallback,
        )]

    def _merge_candidates(self, ctx: NoticeLineContext) -> tuple[dict[tuple[str, str], dict], list[tuple[str, str]]]:
        merged_cands: dict[tuple[str, str], dict] = {}
        cand_order: list[tuple[str, str]] = []
        for lot_idx, lot in enumerate(ctx.lots):
            if isinstance(lot.get("ending"), dict):
                continue
            lot_name = _text_value(lot.get("name"))
            lkey = ctx.effective_lot_key(
                lot.get("lot_key"),
                total_lots=ctx.total_lots,
                title=ctx.title,
                project_code=ctx.project_code,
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
                members = ctx.collect_br_members(br)
                if not members:
                    continue
                cand_price = _bid_entry_total_cny(br, ctx.title, allow_emall=False, min_amount=ctx.works_floor)
                if cand_price is not None and _is_budget_mismatch_tiny_amount(cand_price, dict(ctx.fact)):
                    cand_price = None
                cand_ev = ctx.valid_ev_ref(br.get("price")) if cand_price is not None else None
                lead_key = (_canon.clean_org_name(members[0][0]) or members[0][0]).strip().lower()
                cand_key = (lkey, lead_key)
                self._upsert_candidate(
                    merged_cands, cand_order, cand_key,
                    lot_idx=lot_idx, lkey=lkey, lot_name=lot_name, br_idx=br_idx,
                    eff_rank=eff_rank, members=members, cand_price=cand_price, cand_ev=cand_ev,
                )
        return merged_cands, cand_order

    def _upsert_candidate(
        self,
        merged_cands: dict[tuple[str, str], dict],
        cand_order: list[tuple[str, str]],
        cand_key: tuple[str, str],
        *,
        lot_idx: int,
        lkey: str,
        lot_name: str | None,
        br_idx: int,
        eff_rank: int,
        members: list[tuple[str, str | None, str | None, bool]],
        cand_price: Decimal | None,
        cand_ev: str | None,
    ) -> None:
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
                "lot_idx": lot_idx, "lkey": lkey, "lot_name": lot_name, "br_idx": br_idx,
                "eff_rank": eff_rank, "members": uniq_members, "seen_m": seen_m,
                "cand_price": cand_price, "cand_ev": cand_ev,
            }
            cand_order.append(cand_key)
            return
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

    def _emit_candidate_rows(
        self,
        ctx: NoticeLineContext,
        merged_cands: Mapping[tuple[str, str], dict],
        cand_order: list[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen_member_by_lot: dict[str, set[str]] = {}
        rank1_priced_by_lot: set[str] = set()
        for cand_key in cand_order:
            entry = merged_cands[cand_key]
            lkey = entry["lkey"]
            lot_seen = seen_member_by_lot.setdefault(lkey, set())
            emitted = []
            for m_name, m_uscc, m_ev, m_lead in entry["members"]:
                m_key = (_canon.clean_org_name(m_name) or m_name).strip().lower()
                if m_key not in lot_seen:
                    lot_seen.add(m_key)
                    emitted.append((m_name, m_uscc, m_ev, m_lead))
            if not emitted:
                continue
            eff_rank = entry["eff_rank"]
            cand_price = entry["cand_price"]
            k_size = len(emitted)
            if eff_rank == 1 and lkey not in rank1_priced_by_lot and cand_price is not None:
                rank1_priced_by_lot.add(lkey)
                shares = ctx.split_dec(cand_price, k_size)
                alloc = "consortium_pro_rata" if k_size > 1 else "lot_total"
                row_lot_amt: Decimal | None = cand_price
                row_amt_ev = entry["cand_ev"]
            else:
                shares, alloc, row_lot_amt, row_amt_ev = [], "unallocated", None, None

            for m_idx, (c_name, c_uscc, c_ev, is_lead) in enumerate(emitted):
                pr_amt = shares[m_idx] if m_idx < len(shares) else None
                is_first = not rows
                rows.append(ctx.make_row(
                    lot_key_norm=lkey, lot_name=entry["lot_name"], lot_idx=entry["lot_idx"],
                    br_idx=entry["br_idx"], member_idx=m_idx, item_idx=0,
                    winner_name=c_name, winner_uscc=c_uscc, winner_org_id=ctx.safe_org_id(c_name, c_uscc),
                    winner_role="candidate", candidate_rank=eff_rank, consortium_size=k_size, is_lead=is_lead,
                    row_budget_cny=ctx.budget_cny if is_first else None,
                    row_max_price_cny=ctx.max_price_cny if is_first else None,
                    lot_amount_cny=row_lot_amt, pro_rata_amount_cny=pr_amt,
                    effective_amount_cny=pr_amt, candidate_rank1_amount_cny=pr_amt,
                    allocation_method=alloc, winner_evidence_ref=c_ev, amount_evidence_ref=row_amt_ev,
                ))
        return rows


class OpenOrTerminalStageLineStrategy:
    """Extract lot-budget, terminal ending, or summary rows for tender / amendment / termination / other notices."""

    def extract(self, ctx: NoticeLineContext) -> list[dict[str, Any]]:
        if ctx.stage == "tender":
            multi_lot_rows = self._try_extract_multi_lot_budgets(ctx)
            if multi_lot_rows:
                return multi_lot_rows
        terminal_rows = self._try_extract_terminal_ending_lots(ctx)
        if terminal_rows:
            return terminal_rows
        return self._extract_summary_row(ctx)

    def _try_extract_multi_lot_budgets(self, ctx: NoticeLineContext) -> list[dict[str, Any]]:
        if len(ctx.lots) < 2:
            return []
        lot_budgets: list[tuple[int, str, str | None, Decimal | None, str | None, Decimal | None, list[str]]] = []
        for lot_idx, lot in enumerate(ctx.lots):
            lot_name = _text_value(lot.get("name"))
            lkey = ctx.effective_lot_key(
                lot.get("lot_key"),
                total_lots=ctx.total_lots,
                title=ctx.title,
                project_code=ctx.project_code,
                lot_name=lot_name,
            )
            lb = _cny_decimal(lot.get("budget"))
            lb_ev = ctx.valid_ev_ref(lot.get("budget"))
            lmp = _cny_decimal(lot.get("max_price"))
            if lb is not None and (
                lb < Decimal("1000")
                or _is_implausible_small_facility_amount(lb, ctx.title)
                or _is_implausible_tiny_unit_rate(lb, ctx.title)
            ):
                lb = None
            if lmp is not None and (
                lmp < Decimal("1000")
                or _is_implausible_small_facility_amount(lmp, ctx.title)
                or _is_implausible_tiny_unit_rate(lmp, ctx.title)
                or _is_budget_mismatch_tiny_amount(lmp, dict(ctx.fact))
            ):
                lmp = None
            l_brands = _extract_items_brands(lot.get("items"), is_medical=ctx.is_medical, is_awarded=False) or ctx.notice_brands
            lot_budgets.append((lot_idx, lkey, lot_name, lb, lb_ev, lmp, l_brands))

        priced_lots = [x for x in lot_budgets if x[3] is not None]
        if len(priced_lots) != len(lot_budgets) or len({x[1] for x in priced_lots}) < 2:
            return []
        sum_lb = sum((x[3] for x in priced_lots if x[3] is not None), Decimal(0))
        if ctx.budget_cny is not None and sum_lb > ctx.budget_cny * Decimal("1.05"):
            return []

        return [
            ctx.make_row(
                lot_key_norm=lkey, lot_name=lot_name, lot_idx=lot_idx, br_idx=0, member_idx=0, item_idx=0,
                brands=l_brands, row_budget_cny=lb, row_max_price_cny=lmp,
                lot_amount_cny=(lmp if (lb is not None and lmp is not None and lb > lmp * Decimal("1.5")) else (lb or lmp)),
                pro_rata_amount_cny=(lmp if (lb is not None and lmp is not None and lb > lmp * Decimal("1.5")) else (lb or lmp)),
                effective_amount_cny=(lmp if (lb is not None and lmp is not None and lb > lmp * Decimal("1.5")) else (lb or lmp)),
                allocation_method="budget_estimate" if (lb or lmp) is not None else "unallocated",
                is_budget_active=(lb is not None or lmp is not None),
                amount_evidence_ref=lb_ev or ctx.budget_ev_fallback,
            )
            for lot_idx, lkey, lot_name, lb, lb_ev, lmp, l_brands in lot_budgets
        ]

    def _try_extract_terminal_ending_lots(self, ctx: NoticeLineContext) -> list[dict[str, Any]]:
        ending_obj = ctx.fact.get("ending") if isinstance(ctx.fact.get("ending"), dict) else None
        if ctx.notice_type not in ("termination", "failure") or ending_obj is None:
            return []
        raw_end_lots = [str(k).strip() for k in (ending_obj.get("lot_keys") or ()) if str(k).strip()]
        end_reason_txt = _text_value(ending_obj.get("reason")) or ""
        if not raw_end_lots and end_reason_txt:
            exp_r = extract_explicit_lot_key(end_reason_txt, ctx.project_code, None)
            if exp_r and not exp_r.startswith("phase:"):
                raw_end_lots = [exp_r]
        if not raw_end_lots:
            return []
        eff_end_lots = sorted({ctx.canonical_lot_key(k) for k in raw_end_lots if ctx.canonical_lot_key(k)})
        return [
            ctx.make_row(
                lot_key_norm=e_lk, lot_name=None, lot_idx=e_idx, br_idx=0, member_idx=0, item_idx=0,
                row_budget_cny=ctx.budget_cny if e_idx == 0 else None,
                row_max_price_cny=ctx.max_price_cny if e_idx == 0 else None,
                allocation_method="unallocated", is_budget_active=False, amount_evidence_ref=None,
            )
            for e_idx, e_lk in enumerate(eff_end_lots)
        ]

    def _extract_summary_row(self, ctx: NoticeLineContext) -> list[dict[str, Any]]:
        first_lot = ctx.lots[0] if ctx.lots else {}
        first_name = _text_value(first_lot.get("name"))
        lkey = ctx.effective_lot_key(
            first_lot.get("lot_key"),
            total_lots=max(ctx.total_lots, 1),
            title=ctx.title,
            project_code=ctx.project_code,
            lot_name=first_name,
        )
        eff_amts_ssot = extract_fact_amounts_cny(dict(ctx.fact), norm_proc_cat=ctx.proc_cat)
        eff_raw = eff_amts_ssot.get("effective_amount_cny")
        if eff_raw is not None:
            eff: Decimal | None = Decimal(str(eff_raw))
        else:
            eff = ctx.budget_cny if ctx.budget_cny is not None else (
                ctx.max_price_cny if ctx.max_price_cny is not None else ctx.notice_award_cny
            )
        if eff is not None and (
            eff <= Decimal(0) or (ctx.budget_cny is not None and eff == ctx.budget_cny and eff < Decimal("1000"))
        ):
            eff = None
        if ctx.stage == "other" and ctx.notice_type in ("award", "contract"):
            # Rejected/voided award/contract notices (`未入围公示` / `流标`) never carry active amounts.
            eff = None
        alloc = "budget_estimate" if eff is not None else "unallocated"
        return [ctx.make_row(
            lot_key_norm=lkey, lot_name=first_name, lot_idx=0, br_idx=0, member_idx=0, item_idx=0,
            row_budget_cny=ctx.budget_cny, row_max_price_cny=ctx.max_price_cny,
            lot_amount_cny=ctx.notice_award_cny if ctx.stage != "other" else None,
            full_lot_award_cny=ctx.notice_award_cny if ctx.stage in ("award", "contract") else None,
            pro_rata_amount_cny=eff, effective_amount_cny=eff,
            allocation_method=alloc,
            is_budget_active=(ctx.stage == "tender" and (ctx.budget_cny is not None or ctx.max_price_cny is not None)),
            amount_evidence_ref=ctx.budget_ev_fallback or ctx.award_ev_fallback,
        )]


class NoticeLineExtractorFactory:
    """Dictionary-backed Factory dispatching `NoticeLineExtractionStrategy` by canonical stage."""

    _STRATEGIES: Mapping[str, NoticeLineExtractionStrategy] = {
        "award": AwardStageLineStrategy(),
        "contract": ContractStageLineStrategy(),
        "candidate": CandidateStageLineStrategy(),
    }
    _DEFAULT_STRATEGY: NoticeLineExtractionStrategy = OpenOrTerminalStageLineStrategy()

    @classmethod
    def for_stage(cls, stage: str) -> NoticeLineExtractionStrategy:
        return cls._STRATEGIES.get(stage, cls._DEFAULT_STRATEGY)
