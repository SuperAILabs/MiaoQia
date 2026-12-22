"""Pure domain policy for bidder, candidate, consortium, and per-winner price merging.

Zero database or subsystem imports (R5 pure).
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re

from miaoqia.sdk import canon as _canon


_MULTI_WINNER_OR_FRAMEWORK_TITLE_RE = re.compile(
    r"框架|入围|框采|多名|多家|份额|备选|名录|供应商库|短名单|集采|集中采购|分包确定|按比例分配"
)


def _positive_cny_decimal(raw: object) -> Decimal | None:
    if not isinstance(raw, dict):
        return None
    val = raw.get("value")
    if val is None or isinstance(val, bool):
        return None
    try:
        dec = Decimal(str(val).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not dec.is_finite() or dec <= Decimal(0):
        return None
    return dec


def _format_decimal_str(d: Decimal) -> str:
    val_str = format(d.normalize(), "f")
    if "." in val_str:
        val_str = val_str.rstrip("0").rstrip(".") or "0"
    return val_str


def _norm_pos_rank(raw: object) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return None


_WINNER_STAGE_PRIORITY: dict[str, int] = {
    "candidate": 1,
    "award": 2,
    "contract": 3,
}


class BidderMergePolicy:
    """Cohesive domain rules for merging duplicate candidate and winner bid_result rows within a lot."""

    @staticmethod
    def is_multi_winner_or_framework_title(title: str | None) -> bool:
        return bool(_MULTI_WINNER_OR_FRAMEWORK_TITLE_RE.search(title or ""))

    @staticmethod
    def canonical_lead_org_key(name_raw: str, *, has_consortium: bool = False) -> str:
        raw = (name_raw or "").strip()
        if not raw:
            return ""
        parts = _canon.split_consortium_orgs(raw)
        if len(parts) >= 2 or has_consortium or _canon.has_explicit_consortium_cue(raw):
            lead = parts[0] if parts else (_canon.clean_org_name(raw) or raw)
        else:
            lead = _canon.clean_org_name(raw) or raw
        return re.sub(r"[\s()（）]+", "", _canon.to_halfwidth_ascii(lead))

    @staticmethod
    def has_usable_total_price(entry: dict) -> bool:
        pr = entry.get("price")
        if not isinstance(pr, dict):
            return False
        val = pr.get("value")
        if val is None or not str(val).strip():
            return False
        pk = entry.get("price_kind")
        return pk in (None, "", "total")

    @staticmethod
    def derive_explicit_awarded_items_price(entry: dict) -> dict | None:
        """Sum explicit per-item line prices when lot/winner top-level total price is absent."""
        items = entry.get("awarded_items")
        if not isinstance(items, list) or not items:
            return None
        total = Decimal(0)
        currency: str | None = None
        first_prov: dict | None = None
        counted = 0
        for item in items:
            if not isinstance(item, dict):
                return None
            tp = item.get("total_price")
            item_dec = _positive_cny_decimal(tp)
            item_cur = (tp.get("currency") if isinstance(tp, dict) else None) or "CNY"
            item_prov = tp.get("prov") if isinstance(tp, dict) else None
            if item_dec is None:
                up = item.get("unit_price")
                up_dec = _positive_cny_decimal(up)
                qty_raw = item.get("quantity")
                try:
                    qty_dec = (
                        Decimal(str(qty_raw).strip())
                        if qty_raw is not None and not isinstance(qty_raw, bool)
                        else None
                    )
                except (InvalidOperation, TypeError, ValueError):
                    qty_dec = None
                if up_dec is not None and qty_dec is not None and qty_dec.is_finite() and qty_dec > Decimal(0):
                    item_dec = (up_dec * qty_dec).quantize(Decimal("0.01"))
                    item_cur = (up.get("currency") if isinstance(up, dict) else None) or "CNY"
                    item_prov = up.get("prov") if isinstance(up, dict) else None
            if item_dec is None:
                return None
            if currency is None:
                currency = str(item_cur)
            elif str(item_cur) != currency:
                return None
            if first_prov is None and isinstance(item_prov, dict):
                first_prov = item_prov
            total += item_dec
            counted += 1
        if counted == 0 or total <= Decimal(0) or not currency or not isinstance(first_prov, dict):
            return None
        return {"value": _format_decimal_str(total), "currency": currency, "prov": first_prov}

    @classmethod
    def _merge_entry_fields(
        cls,
        prev: dict,
        incoming: dict,
        *,
        allow_rank_upgrade: bool = False,
        incoming_supersedes_price: bool = False,
    ) -> tuple[dict, bool]:
        updated = dict(prev)
        changed = False

        if allow_rank_upgrade:
            prev_rank = _norm_pos_rank(updated.get("rank"))
            inc_rank = _norm_pos_rank(incoming.get("rank"))
            if inc_rank is not None and (prev_rank is None or inc_rank < prev_rank):
                updated["rank"] = inc_rank
                changed = True

        if cls.has_usable_total_price(incoming) and (
            incoming_supersedes_price or not cls.has_usable_total_price(updated)
        ):
            if updated.get("price") != incoming["price"]:
                updated["price"] = incoming["price"]
                changed = True
            for pk in ("price_kind", "price_kind_prov"):
                if pk in incoming:
                    if updated.get(pk) != incoming[pk]:
                        updated[pk] = incoming[pk]
                        changed = True
                elif pk in updated:
                    updated.pop(pk, None)
                    changed = True
        elif not cls.has_usable_total_price(updated) and updated.get("price") is None and isinstance(incoming.get("price"), dict):
            updated["price"] = incoming["price"]
            for pk in ("price_kind", "price_kind_prov"):
                if pk in incoming:
                    updated[pk] = incoming[pk]
            changed = True

        prev_bidder = updated.get("bidder") if isinstance(updated.get("bidder"), dict) else None
        inc_bidder = incoming.get("bidder") if isinstance(incoming.get("bidder"), dict) else None
        if prev_bidder is not None and inc_bidder is not None:
            if not prev_bidder.get("uscc") and inc_bidder.get("uscc"):
                b_copy = dict(prev_bidder)
                b_copy["uscc"] = inc_bidder["uscc"]
                updated["bidder"] = b_copy
                changed = True

        if not updated.get("awarded_items") and isinstance(incoming.get("awarded_items"), list) and incoming.get("awarded_items"):
            updated["awarded_items"] = incoming["awarded_items"]
            changed = True

        if incoming.get("consortium_members"):
            lead_name = ((updated.get("bidder") or {}).get("name_raw") or "").strip()
            lead_key = cls.canonical_lead_org_key(lead_name, has_consortium=True) if lead_name else ""
            prev_m = list(updated.get("consortium_members") or ())
            prev_keys: set[str] = {lead_key} if lead_key else set()
            for cm in prev_m:
                if isinstance(cm, dict) and (cn := (cm.get("name_raw") or "").strip()):
                    prev_keys.add(cls.canonical_lead_org_key(cn))
            added_m: list[dict] = []
            for cm in incoming["consortium_members"]:
                if not isinstance(cm, dict):
                    continue
                cn = (cm.get("name_raw") or "").strip()
                ck = cls.canonical_lead_org_key(cn) if cn else ""
                if cn and ck and ck not in prev_keys:
                    prev_keys.add(ck)
                    added_m.append(cm)
            if added_m:
                updated["consortium_members"] = prev_m + added_m
                changed = True

        if not cls.has_usable_total_price(updated) and updated.get("price") is None:
            if derived := cls.derive_explicit_awarded_items_price(updated):
                updated["price"] = derived
                updated["price_kind"] = "total"
                changed = True

        return updated, changed

    @classmethod
    def merge_candidate_row(
        cls,
        candidates: list[dict],
        index_by_key: dict[str, int],
        incoming: dict,
        *,
        source_notice_id: str,
        orig_lot_key: str,
    ) -> None:
        bidder_name = ((incoming.get("bidder") or {}).get("name_raw") or "").strip()
        norm_key = cls.canonical_lead_org_key(
            bidder_name,
            has_consortium=bool(incoming.get("consortium_members")),
        )
        enriched = {**incoming, "_source_notice_id": source_notice_id, "_orig_lot_key": orig_lot_key}
        if not cls.has_usable_total_price(enriched) and enriched.get("price") is None:
            if derived := cls.derive_explicit_awarded_items_price(enriched):
                enriched["price"] = derived
                enriched["price_kind"] = "total"
        if norm_key and norm_key in index_by_key:
            idx = index_by_key[norm_key]
            prev = candidates[idx]
            prev_val = (prev.get("price") or {}).get("value") if cls.has_usable_total_price(prev) else None
            inc_val = (enriched.get("price") or {}).get("value") if cls.has_usable_total_price(enriched) else None
            # Only preserve multiple rows for the same bidder when both carry distinct positive priced quotes.
            if prev_val is None or inc_val is None or str(prev_val).strip() == str(inc_val).strip():
                updated, changed = cls._merge_entry_fields(prev, enriched, allow_rank_upgrade=True)
                if changed:
                    candidates[idx] = updated
                return
            quote_key = f"{norm_key}|{str(inc_val).strip()}"
            if quote_key in index_by_key:
                qidx = index_by_key[quote_key]
                updated, changed = cls._merge_entry_fields(candidates[qidx], enriched, allow_rank_upgrade=True)
                if changed:
                    candidates[qidx] = updated
                return
            index_by_key[quote_key] = len(candidates)
            candidates.append(enriched)
            return
        if norm_key:
            index_by_key[norm_key] = len(candidates)
        candidates.append(enriched)

    @classmethod
    def merge_winner_row(
        cls,
        winners: list[dict],
        index_by_key: dict[str, int],
        win_seen: set[tuple],
        flat_indices: set[int],
        incoming: dict,
        *,
        is_flattened_default_award: bool = False,
        source_stage: str = "award",
        source_notice_id: str | None = None,
    ) -> None:
        bidder_name = ((incoming.get("bidder") or {}).get("name_raw") or "").strip()
        norm_w_key = cls.canonical_lead_org_key(
            bidder_name,
            has_consortium=bool(incoming.get("consortium_members")),
        )
        candidate = dict(incoming)
        eff_src_nid = source_notice_id or str(candidate.get("_source_notice_id") or "")
        if eff_src_nid:
            candidate["_source_notice_id"] = eff_src_nid
        if not cls.has_usable_total_price(candidate) and candidate.get("price") is None:
            if derived := cls.derive_explicit_awarded_items_price(candidate):
                candidate["price"] = derived
                candidate["price_kind"] = "total"
        existing_idx = index_by_key.get(norm_w_key) if norm_w_key else None
        inc_prio = _WINNER_STAGE_PRIORITY.get(source_stage, 2)
        if existing_idx is not None:
            prev = winners[existing_idx]
            prev_src_nid = str(prev.get("_source_notice_id") or "")
            prev_stage = str(prev.get("_source_stage") or "award")
            if eff_src_nid and prev_src_nid == eff_src_nid and source_stage == prev_stage == "award":
                prev_dec = _positive_cny_decimal(prev.get("price")) if cls.has_usable_total_price(prev) else None
                inc_dec = _positive_cny_decimal(candidate.get("price")) if cls.has_usable_total_price(candidate) else None
                if prev_dec is not None and inc_dec is not None and prev_dec != inc_dec:
                    quote_key = f"{norm_w_key}|{_format_decimal_str(inc_dec)}"
                    if quote_key in index_by_key:
                        qidx = index_by_key[quote_key]
                        updated, changed = cls._merge_entry_fields(
                            winners[qidx],
                            candidate,
                            allow_rank_upgrade=False,
                            incoming_supersedes_price=False,
                        )
                        if changed:
                            winners[qidx] = updated
                        return
                    candidate["_source_stage"] = source_stage
                    candidate["_source_notice_id"] = eff_src_nid
                    index_by_key[quote_key] = len(winners)
                    if is_flattened_default_award:
                        flat_indices.add(len(winners))
                    winners.append(candidate)
                    return
            prev_prio = _WINNER_STAGE_PRIORITY.get(prev_stage, 2)
            supersedes_price = inc_prio > prev_prio
            updated, changed = cls._merge_entry_fields(
                prev,
                candidate,
                allow_rank_upgrade=False,
                incoming_supersedes_price=supersedes_price,
            )
            if supersedes_price:
                updated["_source_stage"] = source_stage
                changed = True
            if changed:
                winners[existing_idx] = updated
            return
        br_key = (candidate.get("stage"), bidder_name, candidate.get("rank"))
        if br_key in win_seen:
            return
        win_seen.add(br_key)
        candidate["_source_stage"] = source_stage
        new_idx = len(winners)
        if norm_w_key:
            index_by_key[norm_w_key] = new_idx
            if cls.has_usable_total_price(candidate):
                c_dec = _positive_cny_decimal(candidate.get("price"))
                if c_dec is not None:
                    quote_key = f"{norm_w_key}|{_format_decimal_str(c_dec)}"
                    index_by_key.setdefault(quote_key, new_idx)
        if is_flattened_default_award:
            flat_indices.add(new_idx)
        winners.append(candidate)

    @classmethod
    def merge_contract_supplier_row(
        cls,
        winners: list[dict],
        index_by_key: dict[str, int],
        win_seen: set[tuple],
        *,
        entry_id: str,
        supplier: dict,
        ctr_price: dict | None,
        ctr_pk: str | None,
        ctr_pk_prov: dict | None,
        ctr_items: list | None,
        row_id_fn,
        is_multi_winner_title: bool = False,
    ) -> None:
        """SSOT merge for a contract notice supplier into lot winners (contract supersedes award, never sums)."""
        sup_name = (supplier.get("name_raw") or "").strip()
        if not sup_name:
            return
        norm_sup_key = cls.canonical_lead_org_key(sup_name)
        existing_idx = index_by_key.get(norm_sup_key) if norm_sup_key else None
        if existing_idx is None:
            for idx_w, w in enumerate(winners):
                wn = ((w.get("bidder") or {}).get("name_raw") or "").strip()
                if wn == sup_name or wn.startswith((sup_name + "（", sup_name + "(")):
                    existing_idx = idx_w
                    break
        if (
            existing_idx is None
            and len(winners) == 1
            and winners[0].get("_source_stage") == "award"
            and not is_multi_winner_title
        ):
            prev_dec = _positive_cny_decimal(winners[0].get("price"))
            ctr_dec = _positive_cny_decimal(ctr_price)
            if prev_dec is not None and ctr_dec is not None and (
                prev_dec == ctr_dec
                or abs(ctr_dec - prev_dec) / max(prev_dec, ctr_dec) <= Decimal("0.05")
            ):
                updated = dict(winners[0])
                updated["bidder"] = supplier
                updated["price"] = ctr_price
                if ctr_pk and isinstance(ctr_pk_prov, dict):
                    updated["price_kind"] = ctr_pk
                    updated["price_kind_prov"] = ctr_pk_prov
                if not updated.get("awarded_items") and ctr_items:
                    updated["awarded_items"] = ctr_items
                updated["_source_stage"] = "contract"
                winners[0] = updated
                if norm_sup_key:
                    index_by_key[norm_sup_key] = 0
                return
        if existing_idx is not None:
            prev_w = winners[existing_idx]
            updated = dict(prev_w)
            changed = False
            prev_prio = _WINNER_STAGE_PRIORITY.get(str(prev_w.get("_source_stage") or "award"), 2)
            # Contract supersedes award when it carries a positive usable total price (never adds).
            if ctr_price is not None and (
                not cls.has_usable_total_price(updated)
                or (_WINNER_STAGE_PRIORITY["contract"] > prev_prio and _positive_cny_decimal(ctr_price) is not None)
            ):
                if updated.get("price") != ctr_price:
                    updated["price"] = ctr_price
                    changed = True
                if ctr_pk and isinstance(ctr_pk_prov, dict):
                    updated["price_kind"] = ctr_pk
                    updated["price_kind_prov"] = ctr_pk_prov
                    changed = True
                updated["_source_stage"] = "contract"
            if not updated.get("awarded_items") and ctr_items:
                updated["awarded_items"] = ctr_items
                changed = True
            if changed:
                winners[existing_idx] = updated
            return
        br_key = ("contract_supplier", sup_name, None)
        if br_key in win_seen:
            return
        win_seen.add(br_key)
        if norm_sup_key:
            index_by_key[norm_sup_key] = len(winners)
        win_entry: dict = {
            "id": row_id_fn(f"{entry_id}|{sup_name}"),
            "stage": "award",
            "is_winner": True,
            "bidder": supplier,
            "_source_stage": "contract",
        }
        if ctr_price is not None:
            win_entry["price"] = ctr_price
            if ctr_pk and isinstance(ctr_pk_prov, dict):
                win_entry["price_kind"] = ctr_pk
                win_entry["price_kind_prov"] = ctr_pk_prov
        if ctr_items:
            win_entry["awarded_items"] = ctr_items
        winners.append(win_entry)

    @staticmethod
    def strip_internal_winner_keys(winners: list[dict]) -> list[dict]:
        """Remove private merge metadata (_source_stage, _source_notice_id) before emitting contract JSON."""
        out: list[dict] = []
        for w in winners:
            if "_source_stage" in w or "_source_notice_id" in w:
                out.append({k: v for k, v in w.items() if k not in ("_source_stage", "_source_notice_id")})
            else:
                out.append(w)
        return out

    @staticmethod
    def _strip_cand_internal_keys(c: dict) -> dict:
        if "_source_notice_id" not in c and "_orig_lot_key" not in c:
            return c
        return {k: v for k, v in c.items() if k not in ("_source_notice_id", "_orig_lot_key")}

    @classmethod
    def fold_same_rank_candidate_consortiums(cls, cands: list[dict]) -> list[dict]:
        """Fold same-notice, same-lot, same-rank candidate rows representing consortium partners."""
        if len(cands) < 2:
            return [cls._strip_cand_internal_keys(c) for c in cands]
        by_rank: dict[tuple[int, str, str], list[int]] = {}
        for idx, c in enumerate(cands):
            r = c.get("rank")
            if isinstance(r, int) and not isinstance(r, bool) and r >= 1 and c.get("stage") == "candidate":
                src_nid = str(c.get("_source_notice_id") or "")
                orig_lk = str(c.get("_orig_lot_key") or "")
                by_rank.setdefault((r, src_nid, orig_lk), []).append(idx)
        fold_groups: dict[int, dict] = {}
        skip_indices: set[int] = set()
        for _, idxs in by_rank.items():
            if len(idxs) < 2:
                continue
            group = [cands[i] for i in idxs]
            all_no_price = all(g.get("price") is None for g in group)
            has_consortium_cue = any(bool(g.get("consortium_members")) for g in group)
            prices: set[str] = set()
            all_have_price = True
            for g in group:
                pr = g.get("price")
                val = pr.get("value") if isinstance(pr, dict) else None
                if val is None or isinstance(val, bool):
                    all_have_price = False
                    continue
                dec = _positive_cny_decimal(pr)
                prices.add(_format_decimal_str(dec) if dec is not None else str(val).strip())
            if len(prices) > 1:
                continue
            shared_same_price = len(prices) == 1 and all_have_price
            if not (all_no_price or has_consortium_cue or shared_same_price):
                continue
            lead_idx = idxs[0]
            lead = dict(cls._strip_cand_internal_keys(cands[lead_idx]))
            lead_name = ((lead.get("bidder") or {}).get("name_raw") or "").strip()
            seen_names: set[str] = {_canon.clean_org_name(lead_name) or lead_name} if lead_name else set()
            members = list(lead.get("consortium_members") or ())
            for m in members:
                if isinstance(m, dict):
                    mn = (m.get("name_raw") or "").strip()
                    mk = _canon.clean_org_name(mn) or mn
                    if mk:
                        seen_names.add(mk)
            for extra_idx in idxs[1:]:
                skip_indices.add(extra_idx)
                eb = cands[extra_idx].get("bidder")
                if isinstance(eb, dict):
                    en = (eb.get("name_raw") or "").strip()
                    ek = _canon.clean_org_name(en) or en
                    if en and ek not in seen_names:
                        seen_names.add(ek)
                        members.append(eb)
                for em in cands[extra_idx].get("consortium_members") or ():
                    if isinstance(em, dict):
                        mn = (em.get("name_raw") or "").strip()
                        mk = _canon.clean_org_name(mn) or mn
                        if mn and mk not in seen_names:
                            seen_names.add(mk)
                            members.append(em)
                if not cls.has_usable_total_price(lead) and cls.has_usable_total_price(cands[extra_idx]):
                    lead["price"] = cands[extra_idx]["price"]
                    for pk in ("price_kind", "price_kind_prov"):
                        if pk in cands[extra_idx]:
                            lead[pk] = cands[extra_idx][pk]
                elif lead.get("price") is None and isinstance(cands[extra_idx].get("price"), dict):
                    lead["price"] = cands[extra_idx]["price"]
                    for pk in ("price_kind", "price_kind_prov"):
                        if pk in cands[extra_idx]:
                            lead[pk] = cands[extra_idx][pk]
            if members:
                lead["consortium_members"] = members
            fold_groups[lead_idx] = lead
        out: list[dict] = []
        for idx, c in enumerate(cands):
            if idx in skip_indices:
                continue
            out.append(cls._strip_cand_internal_keys(fold_groups.get(idx, c)))
        # Ensure non-consortium candidate rows merged from multiple notices/tables do not collide on rank (e.g. 1,1,3,3,4).
        raw_ranks = [
            r for c in out
            if isinstance(c, dict) and c.get("stage") == "candidate"
            and (r := _norm_pos_rank(c.get("rank"))) is not None
        ]
        if len(raw_ranks) >= 2 and len(raw_ranks) != len(set(raw_ranks)):
            used_ranks: set[int] = set()
            normalized: list[dict] = []
            for c in out:
                if not isinstance(c, dict) or c.get("stage") != "candidate":
                    normalized.append(c)
                    continue
                r = _norm_pos_rank(c.get("rank"))
                if r is None:
                    normalized.append(c)
                    continue
                if r not in used_ranks:
                    used_ranks.add(r)
                    normalized.append(c)
                else:
                    nxt = r + 1
                    while nxt in used_ranks:
                        nxt += 1
                    used_ranks.add(nxt)
                    normalized.append({**c, "rank": nxt})
            return normalized
        return out

    @classmethod
    def fold_single_lot_award_consortiums(
        cls,
        winners: list[dict],
        *,
        title: str = "",
        procurement_category: str | None = None,
        total_lots: int = 1,
        notice_award_amount: dict | None = None,
        positive_doc_cue: bool = False,
        has_contract_pricing: bool = False,
    ) -> list[dict]:
        """Fold unfolded single-lot works/consortium award winners into lead + consortium_members."""
        if total_lots != 1 or not isinstance(winners, list) or not (2 <= len(winners) <= 10):
            return winners
        if any(
            not isinstance(w, dict)
            or w.get("stage") not in (None, "", "award")
            or w.get("is_winner") is False
            or w.get("result_kind") == "framework_shortlist"
            or bool(w.get("consortium_members"))
            or bool(w.get("awarded_items"))
            for w in winners
        ):
            return winners
        if _MULTI_WINNER_OR_FRAMEWORK_TITLE_RE.search(title or ""):
            return winners
        prices: set[str] = set()
        for w in winners:
            pr = w.get("price")
            if isinstance(pr, dict):
                dec = _positive_cny_decimal(pr)
                if dec is not None:
                    prices.add(_format_decimal_str(dec))
                elif pr.get("value") is not None and not isinstance(pr.get("value"), bool):
                    s = str(pr["value"]).strip()
                    if s:
                        prices.add(s)
        if len(prices) > 1:
            return winners
        is_works = _canon.normalize_procurement_category(procurement_category, title or "") == "works"
        has_single_monetary_award = (len(prices) == 1) or (_positive_cny_decimal(notice_award_amount) is not None)
        first_name = str(((winners[0].get("bidder") or {}).get("name_raw")) or "").strip()
        last_name = str(((winners[-1].get("bidder") or {}).get("name_raw")) or "").strip()
        unbalanced_consortium_parens = (
            (first_name.count("(") > first_name.count(")") or first_name.count("（") > first_name.count("）"))
            and (last_name.endswith(")") or last_name.endswith("）"))
        )
        title_up = (title or "").upper()
        is_epc_or_survey_design = len(prices) <= 1 and any(
            tok in title_up for tok in ("EPC", "总承包", "勘察设计")
        )
        if has_contract_pricing:
            if not (unbalanced_consortium_parens or positive_doc_cue):
                return winners
        elif not (
            (is_works and has_single_monetary_award)
            or unbalanced_consortium_parens
            or is_epc_or_survey_design
            or positive_doc_cue
        ):
            return winners

        lead = dict(winners[0])
        lead_name = ((lead.get("bidder") or {}).get("name_raw") or "").strip()
        seen: set[str] = {cls.canonical_lead_org_key(lead_name)} if lead_name else set()
        members: list[dict] = []
        for extra in winners[1:]:
            eb = extra.get("bidder")
            if isinstance(eb, dict):
                en = (eb.get("name_raw") or "").strip()
                ek = cls.canonical_lead_org_key(en) if en else ""
                if en and ek and ek not in seen:
                    seen.add(ek)
                    members.append(eb)
            if "price" not in lead and isinstance(extra.get("price"), dict):
                lead["price"] = extra["price"]
                for pk in ("price_kind", "price_kind_prov"):
                    if pk in extra:
                        lead[pk] = extra[pk]
        if not members:
            return winners
        lead["consortium_members"] = members
        if "price" not in lead and isinstance(notice_award_amount, dict) and _positive_cny_decimal(notice_award_amount) is not None:
            lead["price"] = notice_award_amount
            lead["price_kind"] = "total"
            if isinstance(notice_award_amount.get("prov"), dict):
                lead["price_kind_prov"] = notice_award_amount["prov"]
        return [lead]
