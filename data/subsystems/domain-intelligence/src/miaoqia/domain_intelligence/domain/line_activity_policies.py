"""Strategy, Factory & Invariant Policy Pipeline for `apply_reduced_project_to_award_lines`.

Replaces the 892-line procedural `if/elif/else` monolith in `project_ledger_reducer.py`
with:
  1. `ClusterActivityStrategyFactory` dispatching lifecycle-specific activation strategies
  2. `DEFAULT_LINE_INVARIANT_POLICIES` enforcing orthogonal `LAW-01..08` & `INV-07` post-conditions.
Zero SQLAlchemy, psycopg, or kernel imports (import-linter R5 safe), zero new compiled regexes.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import _PUNCT_SPACE_RE

from .typed_project_codes import MAX_CNY_AMOUNT, ONE_CENT, ZERO, parse_dt_utc, parse_money_decimal, to_halfwidth, within_rel


@dataclass
class LineActivityContext:
    """Typed context flowing through the cluster activity Strategy and Invariant Policy chain."""

    reduced: Any
    out: list[dict[str, Any]]
    excluded_sources: frozenset[str]
    reopened_stage: str | None
    cluster_uscc_map: dict[str, str]
    canonical_db_lot_key: Callable[[str | None], str]
    row_winner_key_fn: Callable[[Mapping[str, Any], Mapping[str, str] | None], str]
    row_winner_norm_name_fn: Callable[[Mapping[str, Any]], str]
    row_has_valid_amount_fn: Callable[..., Decimal | None]
    split_dec_fn: Callable[[Decimal, int], list[Decimal]]
    projection_rule_ver: str
    eligible_idxs: list[int] = field(default_factory=list)
    usable_idxs: list[int] = field(default_factory=list)
    by_fid: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))
    activated_idxs: set[int] = field(default_factory=set)
    active_cov_by_fid: dict[str, list[tuple[frozenset[str], str]]] = field(default_factory=lambda: defaultdict(list))

    @property
    def is_terminal_cluster(self) -> bool:
        return self.reduced.stage in ("failed", "terminated")

    @property
    def is_reopened_cluster(self) -> bool:
        if self.is_terminal_cluster:
            return False
        if len(self.reduced.atomic_basis) >= 2 and (self.reduced.active_winner_lines or self.reduced.award_cover):
            return False
        return self.reopened_stage in ("announced", "amended")

    def row_pub_ts(self, idx: int) -> float:
        dt = parse_dt_utc(self.out[idx].get("published_at"))
        return dt.timestamp() if dt is not None else 0.0

    def fact_is_single_unnumbered_lot(self, fid: str) -> bool:
        idxs = self.by_fid.get(fid, ())
        return bool(idxs) and all(
            (lk := str(self.out[j].get("lot_key_norm") or "1").strip()) == "1" or lk.startswith("1::")
            for j in idxs
        )

    def resolved_row_lot_key(self, idx: int) -> str:
        cur_lk = str(self.out[idx].get("lot_key_norm") or "1").strip()
        fid = str(self.out[idx]["fact_id"])
        if (cur_lk == "1" or cur_lk.startswith("1::")) and self.reduced.cell_lot_keys and self.fact_is_single_unnumbered_lot(fid):
            mapped_lk = self.reduced.cell_lot_keys.get(fid)
            if mapped_lk:
                return self.canonical_db_lot_key(mapped_lk)
        return self.canonical_db_lot_key(cur_lk)

    def prepare_rows(self) -> bool:
        """Reset transient flags, filter excluded sources, and select usable non-dup rows."""
        for r in self.out:
            old_lk = str(r.get("lot_key_norm") or "1").strip()
            old_lk_low = old_lk.lower()
            if (
                "::w:" in old_lk_low
                or "::d:" in old_lk_low
                or old_lk_low.startswith(("a:l", "u:", "name:", "uscc:"))
                or ":name:" in old_lk_low
                or ":uscc:" in old_lk_low
            ):
                r["lot_key_norm"] = "1"
            for mcol in ("full_lot_award_cny", "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny", "budget_cny", "max_price_cny"):
                raw_m = r.get(mcol)
                if raw_m is not None:
                    try:
                        dm = Decimal(str(raw_m))
                    except Exception:
                        dm = None
                    if dm is not None and dm > MAX_CNY_AMOUNT:
                        r[mcol] = None
            r["is_stage_active"] = False
            r["is_project_active"] = False
            r["is_budget_active"] = False
            r["superseded_by_line_id"] = None
            r["superseded_reason"] = None
            r["projection_rule_ver"] = self.projection_rule_ver
            if not r.get("attribution_scope"):
                r["attribution_scope"] = "lot_exact"

        for idx, r in enumerate(self.out):
            if self.excluded_sources and str(r.get("source_id") or "") in self.excluded_sources:
                r["superseded_reason"] = "source_excluded"
            else:
                self.eligible_idxs.append(idx)
        if not self.eligible_idxs:
            return False

        max_fail_ts: float | None = None
        for i in self.eligible_idxs:
            if str(self.out[i].get("notice_type") or "") in ("failure", "termination"):
                t = self.row_pub_ts(i)
                max_fail_ts = t if max_fail_ts is None or t > max_fail_ts else max_fail_ts

        non_dup_stages = {str(self.out[i].get("stage") or "other") for i in self.eligible_idxs if not bool(self.out[i].get("is_content_dup"))}
        for i in self.eligible_idxs:
            r = self.out[i]
            stg = str(r.get("stage") or "other")
            is_post_fail_rebid = max_fail_ts is not None and stg == "tender" and self.row_pub_ts(i) > max_fail_ts
            if bool(r.get("is_content_dup")) and stg in non_dup_stages and not is_post_fail_rebid:
                r["superseded_reason"] = "content_dup"
            else:
                if bool(r.get("is_content_dup")):
                    r["is_content_dup"] = False
                self.usable_idxs.append(i)
                self.by_fid[str(r["fact_id"])].append(i)
        return bool(self.usable_idxs)


class ClusterActivityStrategy(Protocol):
    """Lifecycle-stage specific row activation strategy."""

    def activate(self, ctx: LineActivityContext) -> None: ...


class LineInvariantPolicy(Protocol):
    """Composable post-condition policy enforcing a single orthogonal domain law."""

    def apply(self, ctx: LineActivityContext) -> None: ...


def _activate_open_or_reopened_rows(ctx: LineActivityContext, open_rows: Sequence[int]) -> None:
    tender_open = [i for i in open_rows if str(ctx.out[i].get("stage") or "") == "tender"]
    other_open = [
        i for i in open_rows
        if str(ctx.out[i].get("stage") or "") == "other"
        and str(ctx.out[i].get("notice_type") or "") not in ("termination", "failure")
    ]
    if tender_open:
        by_lot: dict[str, list[int]] = defaultdict(list)
        for i in tender_open:
            by_lot[ctx.resolved_row_lot_key(i)].append(i)
        for lk_db, idxs in by_lot.items():
            best_i = max(idxs, key=lambda i: (1 if ctx.row_has_valid_amount_fn(ctx.out[i], "budget_cny", "max_price_cny") else 0, ctx.row_pub_ts(i), str(ctx.out[i]["line_id"])))
            _mark_row_active(ctx, best_i, lk_db)
        return
    candidates = other_open or list(open_rows)
    if candidates:
        best_i = max(candidates, key=lambda i: (1 if ctx.row_has_valid_amount_fn(ctx.out[i], "budget_cny", "max_price_cny") else 0, ctx.row_pub_ts(i), str(ctx.out[i]["line_id"])))
        _mark_row_active(ctx, best_i, ctx.resolved_row_lot_key(best_i))


def _mark_row_active(ctx: LineActivityContext, idx: int, lk_db: str) -> None:
    ctx.out[idx]["lot_key_norm"] = lk_db
    ctx.out[idx]["attribution_scope"] = "project_envelope" if "+" in lk_db else "lot_exact"
    ctx.out[idx]["is_stage_active"] = True
    ctx.out[idx]["is_project_active"] = True
    ctx.activated_idxs.add(idx)


class TerminalClusterActivityStrategy:
    """Activate latest terminal row and suppress all award/contract/candidate lines (`LAW-07`)."""

    def activate(self, ctx: LineActivityContext) -> None:
        term_idxs = [i for i in ctx.usable_idxs if str(ctx.out[i].get("notice_type") or "") in ("failure", "termination")]
        cands = term_idxs or [i for i in ctx.usable_idxs if str(ctx.out[i].get("stage") or "") not in ("award", "contract", "candidate")]
        if cands:
            best = max(cands, key=lambda i: (ctx.row_pub_ts(i), str(ctx.out[i]["line_id"])))
            ctx.out[best]["is_stage_active"] = True
            ctx.out[best]["is_project_active"] = True
        for i in ctx.usable_idxs:
            if i not in ctx.activated_idxs and str(ctx.out[i].get("stage") or "") in ("award", "contract", "candidate"):
                ctx.out[i]["superseded_reason"] = ctx.reduced.stage


class ReopenedClusterActivityStrategy:
    """Suppress prior-round awards as `reopened_retender` and activate open retender rows."""

    def activate(self, ctx: LineActivityContext) -> None:
        for i in ctx.usable_idxs:
            if str(ctx.out[i].get("stage") or "") in ("award", "contract", "candidate"):
                ctx.out[i]["superseded_reason"] = "reopened_retender"
        open_rows = [i for i in ctx.usable_idxs if str(ctx.out[i].get("stage") or "") not in ("award", "contract", "candidate")]
        _activate_open_or_reopened_rows(ctx, open_rows)


class CandidateClusterActivityStrategy:
    """Activate latest non-duplicate candidate rows per lot for `candidate_published` clusters."""

    def activate(self, ctx: LineActivityContext) -> None:
        cand_rows = [i for i in ctx.usable_idxs if str(ctx.out[i].get("stage") or "") == "candidate"]
        if not cand_rows:
            OpenTenderClusterActivityStrategy().activate(ctx)
            return
        by_lot: dict[str, list[int]] = defaultdict(list)
        for i in cand_rows:
            by_lot[ctx.resolved_row_lot_key(i)].append(i)
        for lk_db, idxs in by_lot.items():
            best_fid = str(ctx.out[max(idxs, key=lambda i: (ctx.row_pub_ts(i), str(ctx.out[i]["fact_id"])))]["fact_id"])
            seen_w: set[str] = set()
            for i in idxs:
                if str(ctx.out[i]["fact_id"]) != best_fid:
                    continue
                wk = ctx.row_winner_key_fn(ctx.out[i], ctx.cluster_uscc_map) or ctx.row_winner_norm_name_fn(ctx.out[i]) or str(i)
                if wk not in seen_w:
                    seen_w.add(wk)
                    _mark_row_active(ctx, i, lk_db)


class OpenTenderClusterActivityStrategy:
    """Activate best open tender / amendment row per lot without double-activating `other` rows (`INV-09`)."""

    def activate(self, ctx: LineActivityContext) -> None:
        open_rows = [i for i in ctx.usable_idxs if str(ctx.out[i].get("stage") or "") not in ("award", "contract", "candidate")]
        if not open_rows and ctx.reduced.stage == "amended":
            open_rows = list(ctx.usable_idxs)
        _activate_open_or_reopened_rows(ctx, open_rows)


class AwardedClusterActivityStrategy:
    """Match reduced winner lines & anonymous award covers onto persisted rows, with winnerless fallback."""

    def activate(self, ctx: LineActivityContext) -> None:
        used_winner_per_flk: set[tuple[str, str, str]] = set()
        expected_pr_by_flk: dict[tuple[str, str], tuple[Decimal, int]] = {}
        activated_by_flk: dict[tuple[str, str], list[int]] = defaultdict(list)
        unmatched: list[tuple] = []

        for wl in ctx.reduced.active_winner_lines:
            parsed = self._parse_winner_spec(ctx, wl, expected_pr_by_flk)
            cand_idxs = self._candidate_row_idxs(ctx, parsed[1], parsed[2])
            if not cand_idxs:
                continue
            matched_idx = self._match_pass1_by_identity(ctx, cand_idxs, parsed)
            if matched_idx is None:
                unmatched.append(parsed)
                continue
            if self._activate_winner_row(ctx, matched_idx, parsed, used_winner_per_flk):
                activated_by_flk[(parsed[1], parsed[4])].append(matched_idx)

        for parsed in unmatched:
            cand_idxs = self._candidate_row_idxs(ctx, parsed[1], parsed[2])
            matched_idx = self._match_pass2_by_alias_rescue(ctx, cand_idxs, parsed) if cand_idxs else None
            if matched_idx is not None and self._activate_winner_row(ctx, matched_idx, parsed, used_winner_per_flk):
                activated_by_flk[(parsed[1], parsed[4])].append(matched_idx)

        self._resplit_partial_persisted_consortiums(ctx, activated_by_flk, expected_pr_by_flk)
        self._activate_anonymous_award_covers(ctx)

        if not ctx.activated_idxs:
            self._activate_unpriced_fallback(ctx)
        else:
            self._tag_non_activated_rows_in_awarded_cluster(ctx)

    def _parse_winner_spec(
        self,
        ctx: LineActivityContext,
        wl: Mapping[str, Any],
        expected_pr_by_flk: dict[tuple[str, str], tuple[Decimal, int]],
    ) -> tuple:
        wl_fid = str(wl["fid"])
        wl_stage = str(wl["stage"])
        wl_lk_raw = str(wl["lk"])
        wl_lk_db = ctx.canonical_db_lot_key(wl_lk_raw)
        wl_scope = "project_envelope" if "+" in wl_lk_raw else "lot_exact"
        wl_wk = str(wl["wk"] or "")
        wl_wn_norm = _PUNCT_SPACE_RE.sub("", to_halfwidth(str(wl["wn"] or ""))).lower()
        wl_pr = parse_money_decimal(wl.get("pr"))
        wl_fl = parse_money_decimal(wl.get("fl"))
        wl_am = str(wl.get("am") or "lot_total")
        prev_sum, prev_cnt = expected_pr_by_flk.get((wl_fid, wl_lk_db), (ZERO, 0))
        add_pr = wl_pr if (wl_pr is not None and wl_pr > ZERO) else ZERO
        expected_pr_by_flk[(wl_fid, wl_lk_db)] = (prev_sum + add_pr, prev_cnt + 1)
        return (wl, wl_fid, wl_stage, wl_lk_raw, wl_lk_db, wl_scope, wl_wk, wl_wn_norm, wl_pr, wl_fl, wl_am)

    def _candidate_row_idxs(self, ctx: LineActivityContext, wl_fid: str, wl_stage: str) -> list[int]:
        exact = [i for i in ctx.by_fid.get(wl_fid, ()) if i not in ctx.activated_idxs and str(ctx.out[i].get("stage") or "") == wl_stage]
        if exact:
            return exact
        return [i for i in ctx.by_fid.get(wl_fid, ()) if i not in ctx.activated_idxs and str(ctx.out[i].get("stage") or "") in ("award", "contract")]

    def _match_pass1_by_identity(self, ctx: LineActivityContext, cand_idxs: Sequence[int], parsed: tuple) -> int | None:
        wl, _fid, _stg, _lkr, wl_lk_db, _sc, wl_wk, wl_wn_norm, wl_pr, _fl, _am = parsed
        matched_idx: int | None = None
        best_score = (-1, -1, -1, -1, -1, -999999)
        for i in cand_idxs:
            row = ctx.out[i]
            rwk = ctx.row_winner_key_fn(row, ctx.cluster_uscc_map)
            rwn = ctx.row_winner_norm_name_fn(row)
            name_match = (
                3 if (wl_wk and rwk and wl_wk == rwk) or (wl_wn_norm and rwn and wl_wn_norm == rwn)
                else (2 if (wl_wn_norm and rwn and (wl_wn_norm in rwn or rwn in wl_wn_norm)) else (1 if not rwn and not wl_wn_norm else 0))
            )
            if name_match == 0:
                continue
            lot_match = 1 if str(row.get("lot_key_norm") or "1") == wl_lk_db else 0
            amt_match = self._score_amount_parity(ctx, row, wl_pr)
            lead_match = 1 if bool(row.get("is_lead")) == bool(wl.get("lead")) else 0
            csz_match = 1 if int(row.get("consortium_size") or 1) == int(wl.get("csz") or 1) else 0
            rank_pref = -int(row.get("candidate_rank") or 999)
            sc = (name_match, lot_match, lead_match, csz_match, amt_match, rank_pref)
            if sc > best_score:
                best_score, matched_idx = sc, i
        return matched_idx

    def _match_pass2_by_alias_rescue(self, ctx: LineActivityContext, cand_idxs: Sequence[int], parsed: tuple) -> int | None:
        wl, _fid, _stg, _lkr, wl_lk_db, _sc, _wk, _wn, wl_pr, _fl, _am = parsed
        wl_is_lead = bool(wl.get("lead"))
        has_unact_lead = any(bool(ctx.out[i].get("is_lead")) for i in cand_idxs)
        best_i: int | None = None
        best_sc = (-1, -1, -1, -1)
        for i in cand_idxs:
            row = ctx.out[i]
            lead_match = 1 if bool(row.get("is_lead")) == wl_is_lead else 0
            csz_match = 1 if int(row.get("consortium_size") or 1) == int(wl.get("csz") or 1) else 0
            amt_match = self._score_amount_parity(ctx, row, wl_pr, count_both_none=False)
            lot_match = 1 if str(row.get("lot_key_norm") or "1") == wl_lk_db else 0
            if not ((wl_is_lead and has_unact_lead and lead_match == 1) or lot_match == 1 or amt_match >= 1):
                continue
            sc = (lead_match, csz_match, amt_match, lot_match)
            if sc > best_sc:
                best_sc, best_i = sc, i
        return best_i

    def _score_amount_parity(self, ctx: LineActivityContext, row: Mapping[str, Any], wl_pr: Decimal | None, *, count_both_none: bool = True) -> int:
        r_amt = ctx.row_has_valid_amount_fn(row, "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny")
        if wl_pr is not None and r_amt is not None:
            return 2 if within_rel(r_amt, wl_pr, Decimal("0.01")) else (1 if within_rel(r_amt, wl_pr, Decimal("0.15")) else 0)
        return 1 if (count_both_none and wl_pr is None and r_amt is None) else 0

    def _activate_winner_row(self, ctx: LineActivityContext, matched_idx: int, parsed: tuple, used_winner_per_flk: set[tuple[str, str, str]]) -> bool:
        wl, wl_fid, _stg, wl_lk_raw, wl_lk_db, wl_scope, wl_wk, wl_wn_norm, wl_pr, wl_fl, wl_am = parsed
        r = ctx.out[matched_idx]
        row_wk = ctx.row_winner_key_fn(r, ctx.cluster_uscc_map) or wl_wk or wl_wn_norm or str(matched_idx)
        flk_key = (wl_fid, wl_lk_db, row_wk)
        if flk_key in used_winner_per_flk:
            return False
        cur_lk = str(r.get("lot_key_norm") or "1")
        row_stage = str(r.get("stage") or "")
        if cur_lk != wl_lk_db and any(
            j != matched_idx
            and str(ctx.out[j].get("stage") or "") == row_stage
            and str(ctx.out[j].get("lot_key_norm") or "1") == wl_lk_db
            and bool(ctx.out[j].get("is_lead")) == bool(r.get("is_lead"))
            and str(ctx.out[j].get("winner_name") or "") == str(r.get("winner_name") or "")
            for j in ctx.by_fid.get(wl_fid, ())
        ):
            return False
        used_winner_per_flk.add(flk_key)
        ctx.activated_idxs.add(matched_idx)
        r["lot_key_norm"] = wl_lk_db
        r["attribution_scope"] = wl_scope
        r["is_stage_active"] = True
        r["is_project_active"] = True
        r["allocation_method"] = wl_am
        r["full_lot_award_cny"] = wl_fl
        r["pro_rata_amount_cny"] = wl_pr
        r["effective_amount_cny"] = wl_pr if wl_pr is not None else wl_fl
        if wl.get("csz") is not None:
            csz_val = max(1, int(wl["csz"]))
            r["consortium_size"] = csz_val
            if "lead" in wl:
                is_lead_val = bool(wl["lead"])
                r["is_lead"] = is_lead_val
                if row_stage in ("award", "contract") and (
                    csz_val >= 2 or str(r.get("winner_role") or "") not in ("supplier", "winner")
                ):
                    r["winner_role"] = "winner" if is_lead_val else "consortium_member"
        ctx.active_cov_by_fid[wl_fid].append((frozenset(wl_lk_raw.split("+")), wl_lk_db))
        return True

    def _resplit_partial_persisted_consortiums(
        self,
        ctx: LineActivityContext,
        activated_by_flk: Mapping[tuple[str, str], list[int]],
        expected_pr_by_flk: Mapping[tuple[str, str], tuple[Decimal, int]],
    ) -> None:
        for flk_pair, idxs in activated_by_flk.items():
            expected_pr_sum, expected_cnt = expected_pr_by_flk.get(flk_pair, (ZERO, 0))
            if not idxs or len(idxs) >= expected_cnt or expected_pr_sum <= ZERO:
                continue
            cur_sum = sum((parse_money_decimal(ctx.out[idx].get("pro_rata_amount_cny")) or ZERO for idx in idxs), ZERO)
            if cur_sum > ZERO and cur_sum < expected_pr_sum * Decimal("0.99"):
                ordered = sorted(idxs, key=lambda idx: (0 if bool(ctx.out[idx].get("is_lead")) else 1, idx))
                shares = ctx.split_dec_fn(expected_pr_sum, len(ordered))
                for idx, sh in zip(ordered, shares):
                    ctx.out[idx]["pro_rata_amount_cny"] = sh
                    ctx.out[idx]["effective_amount_cny"] = sh
                    cur_fl = parse_money_decimal(ctx.out[idx].get("full_lot_award_cny")) or ZERO
                    if cur_fl < expected_pr_sum:
                        ctx.out[idx]["full_lot_award_cny"] = expected_pr_sum
                    if len(ordered) == 1:
                        ctx.out[idx]["allocation_method"] = "lot_total"

    def _activate_anonymous_award_covers(self, ctx: LineActivityContext) -> None:
        for cov_list, amt_s, fid_aw in ctx.reduced.award_cover or ():
            cov_fs = frozenset(str(x) for x in cov_list if x)
            fid_s = str(fid_aw)
            if any(existing_cov == cov_fs for existing_cov, _ in ctx.active_cov_by_fid.get(fid_s, ())):
                continue
            cand_aw = [i for i in ctx.by_fid.get(fid_s, ()) if i not in ctx.activated_idxs and str(ctx.out[i].get("stage") or "") in ("award", "contract")]
            if not cand_aw:
                continue
            amt_d = parse_money_decimal(amt_s)
            pick_i = next(
                (i for i in cand_aw if amt_d is not None and (ra := ctx.row_has_valid_amount_fn(ctx.out[i], "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny")) is not None and within_rel(ra, amt_d, Decimal("0.01"))),
                cand_aw[0],
            )
            lk_db = ctx.canonical_db_lot_key("+".join(sorted(cov_fs)))
            _mark_row_active(ctx, pick_i, lk_db)
            ctx.out[pick_i]["full_lot_award_cny"] = amt_d
            ctx.out[pick_i]["pro_rata_amount_cny"] = amt_d
            ctx.out[pick_i]["effective_amount_cny"] = amt_d
            if amt_d is not None and amt_d > ZERO:
                ctx.out[pick_i]["allocation_method"] = "lot_total"
            ctx.active_cov_by_fid[fid_s].append((cov_fs, lk_db))

    def _activate_unpriced_fallback(self, ctx: LineActivityContext) -> None:
        if ctx.reduced.stage not in ("contracted", "awarded", "shortlisted"):
            OpenTenderClusterActivityStrategy().activate(ctx)
            return
        ctr_rows = [i for i in ctx.usable_idxs if str(ctx.out[i].get("stage") or "") == "contract"]
        aw_rows = [i for i in ctx.usable_idxs if str(ctx.out[i].get("stage") or "") == "award"]
        by_lot: dict[str, list[int]] = defaultdict(list)
        for i in (ctr_rows or aw_rows or ctx.usable_idxs):
            by_lot[ctx.resolved_row_lot_key(i)].append(i)
        for lk_db, idxs in by_lot.items():
            best_i = max(
                idxs,
                key=lambda i: (
                    1 if ctx.row_has_valid_amount_fn(ctx.out[i], "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny") is not None else 0,
                    1 if bool(ctx.out[i].get("winner_name")) else 0,
                    ctx.row_pub_ts(i),
                    str(ctx.out[i]["line_id"]),
                ),
            )
            _mark_row_active(ctx, best_i, lk_db)
            if ctx.out[best_i].get("pro_rata_amount_cny") is None:
                ctx.out[best_i]["effective_amount_cny"] = None

    def _tag_non_activated_rows_in_awarded_cluster(self, ctx: LineActivityContext) -> None:
        has_ctr_win = any(str(ctx.out[j].get("stage") or "") == "contract" for j in ctx.activated_idxs)
        reopened_db_lks = {ctx.canonical_db_lot_key(k) for k in getattr(ctx.reduced, "reopened_lot_keys", ())}
        umb_fids = set(getattr(ctx.reduced, "suppressed_umbrella_fids", ()))
        for i in ctx.usable_idxs:
            if i in ctx.activated_idxs:
                continue
            stg = str(ctx.out[i].get("stage") or "")
            fid_i = str(ctx.out[i].get("fact_id") or "")
            lk_i = ctx.resolved_row_lot_key(i)
            if stg == "contract" and fid_i in umb_fids:
                ctx.out[i]["is_stage_active"] = True
                ctx.out[i]["superseded_reason"] = "sub_contract_of_umbrella_award"
            elif stg in ("award", "contract", "candidate") and lk_i in reopened_db_lks:
                ctx.out[i]["superseded_reason"] = "reopened_retender"
            elif stg in ("award", "contract"):
                ctx.out[i]["superseded_reason"] = "higher_stage" if (stg == "award" and has_ctr_win) else "same_stage_duplicate"
            elif stg in ("tender", "candidate"):
                ctx.out[i]["superseded_reason"] = "higher_stage"


class ClusterActivityStrategyFactory:
    """Factory resolving the lifecycle-stage specific `ClusterActivityStrategy`."""

    _TERMINAL = TerminalClusterActivityStrategy()
    _REOPENED = ReopenedClusterActivityStrategy()
    _CANDIDATE = CandidateClusterActivityStrategy()
    _AWARDED = AwardedClusterActivityStrategy()
    _OPEN = OpenTenderClusterActivityStrategy()

    @classmethod
    def for_context(cls, ctx: LineActivityContext) -> ClusterActivityStrategy:
        if ctx.is_terminal_cluster:
            return cls._TERMINAL
        if ctx.is_reopened_cluster:
            return cls._REOPENED
        if ctx.reduced.active_winner_lines or ctx.reduced.award_cover or ctx.reduced.stage in ("contracted", "awarded", "shortlisted"):
            return cls._AWARDED
        if ctx.reduced.stage == "candidate_published":
            return cls._CANDIDATE
        return cls._OPEN


class ContractSupersedesAwardPolicy:
    """Enforce `LAW-01`: active contract suppresses matching award rows while keeping `is_stage_active` orthogonal."""

    def apply(self, ctx: LineActivityContext) -> None:
        if ctx.is_terminal_cluster or ctx.is_reopened_cluster or not ctx.activated_idxs:
            return
        active_contracts = [
            (
                ci,
                ctx.row_winner_key_fn(ctx.out[ci], ctx.cluster_uscc_map),
                ctx.row_winner_norm_name_fn(ctx.out[ci]),
                str(ctx.out[ci].get("lot_key_norm") or "1"),
                ctx.row_has_valid_amount_fn(ctx.out[ci], "pro_rata_amount_cny", "effective_amount_cny"),
                ctx.row_has_valid_amount_fn(ctx.out[ci], "full_lot_award_cny"),
            )
            for ci in sorted(ctx.activated_idxs)
            if str(ctx.out[ci].get("stage") or "") == "contract"
        ]
        active_contracts = [x for x in active_contracts if x[1] or x[2]]
        if not active_contracts:
            return

        drop_aw: dict[int, str] = {}
        for ai in sorted(ctx.activated_idxs):
            if str(ctx.out[ai].get("stage") or "") != "award":
                continue
            sup_lid = self._find_superseding_contract(ctx, ai, active_contracts)
            if sup_lid is not None:
                drop_aw[ai] = sup_lid

        extra_drop: dict[int, str] = {}
        for ai, sup_lid in drop_aw.items():
            if int(ctx.out[ai].get("consortium_size") or 1) >= 2:
                afid, alk = str(ctx.out[ai]["fact_id"]), str(ctx.out[ai].get("lot_key_norm") or "1")
                for sib_i in ctx.activated_idxs:
                    if sib_i not in drop_aw and str(ctx.out[sib_i].get("stage") or "") == "award":
                        if str(ctx.out[sib_i]["fact_id"]) == afid and str(ctx.out[sib_i].get("lot_key_norm") or "1") == alk:
                            extra_drop[sib_i] = sup_lid
        drop_aw.update(extra_drop)
        for ai, sup_lid in drop_aw.items():
            ctx.out[ai]["is_project_active"] = False
            ctx.out[ai]["is_stage_active"] = True
            ctx.out[ai]["superseded_reason"] = "higher_stage"
            ctx.out[ai]["superseded_by_line_id"] = sup_lid
            ctx.activated_idxs.discard(ai)

    def _find_superseding_contract(self, ctx: LineActivityContext, ai: int, active_contracts: Sequence[tuple]) -> str | None:
        awk = ctx.row_winner_key_fn(ctx.out[ai], ctx.cluster_uscc_map)
        anm = ctx.row_winner_norm_name_fn(ctx.out[ai])
        if not awk and not anm:
            return None
        alk = str(ctx.out[ai].get("lot_key_norm") or "1")
        aamt = ctx.row_has_valid_amount_fn(ctx.out[ai], "pro_rata_amount_cny", "effective_amount_cny")
        afull = ctx.row_has_valid_amount_fn(ctx.out[ai], "full_lot_award_cny")
        for ci, cwk, cnm, clk, camt, cfull in active_contracts:
            same_w = (awk and cwk and awk == cwk) or (anm and cnm and anm == cnm)
            same_lot = alk == clk
            is_partial_sub = aamt is not None and camt is not None and aamt > ZERO and camt < aamt * Decimal("0.95")
            if is_partial_sub:
                continue
            same_amt = any(
                xa is not None and xa > ZERO and xc is not None and xc > ZERO and within_rel(xa, xc, Decimal("0.005"))
                for xa in (aamt, afull) for xc in (camt, cfull)
            )
            same_lot_full = same_lot and afull is not None and cfull is not None and afull > ZERO and cfull > ZERO and within_rel(afull, cfull, Decimal("0.005"))
            if (same_w and (same_lot or same_amt)) or same_lot_full:
                return str(ctx.out[ci]["line_id"])
        return None


class CrossNoticeAwardDedupPolicy:
    """Enforce `LAW-02`: across distinct award notices, deduplicate identical winner + lot/amount pairs."""

    def apply(self, ctx: LineActivityContext) -> None:
        if ctx.is_terminal_cluster or ctx.is_reopened_cluster or not ctx.activated_idxs:
            return
        award_active = sorted(
            (i for i in ctx.activated_idxs if str(ctx.out[i].get("stage") or "") == "award"),
            key=lambda i: (ctx.row_pub_ts(i), str(ctx.out[i]["line_id"])),
            reverse=True,
        )
        kept_awards: list[tuple[int, str, str, str, Decimal | None]] = []
        for ai in award_active:
            awk = ctx.row_winner_key_fn(ctx.out[ai], ctx.cluster_uscc_map)
            anm = ctx.row_winner_norm_name_fn(ctx.out[ai])
            if not awk and not anm:
                continue
            afid = str(ctx.out[ai]["fact_id"])
            alk = str(ctx.out[ai].get("lot_key_norm") or "1")
            aamt = ctx.row_has_valid_amount_fn(ctx.out[ai], "pro_rata_amount_cny", "effective_amount_cny")
            dup_of_lid = next(
                (
                    str(ctx.out[ki]["line_id"])
                    for ki, kfid, kwk, klk, kamt in kept_awards
                    if kfid != afid
                    and ((awk and kwk and awk == kwk) or (anm and (knm := ctx.row_winner_norm_name_fn(ctx.out[ki])) and anm == knm))
                    and (alk == klk or (aamt is not None and kamt is not None and aamt > ZERO and kamt > ZERO and within_rel(aamt, kamt, Decimal("0.005"))))
                ),
                None,
            )
            if dup_of_lid is not None:
                ctx.out[ai]["is_project_active"] = False
                ctx.out[ai]["is_stage_active"] = False
                ctx.out[ai]["superseded_reason"] = "same_stage_duplicate"
                ctx.out[ai]["superseded_by_line_id"] = dup_of_lid
                ctx.activated_idxs.discard(ai)
            else:
                kept_awards.append((ai, afid, awk, alk, aamt))


class ConsortiumShareConservationPolicy:
    """Enforce `LAW-04`: consortium lead presence, single `allocation_method`, and `full_lot >= sum(pro_rata)`."""

    def apply(self, ctx: LineActivityContext) -> None:
        active_by_flk: dict[tuple[str, str], list[int]] = defaultdict(list)
        for i in sorted(ctx.activated_idxs):
            active_by_flk[(str(ctx.out[i]["fact_id"]), str(ctx.out[i]["lot_key_norm"]))].append(i)
        for (fid_k, lk_k), idxs in list(active_by_flk.items()):
            idxs = self._ensure_consortium_lead(ctx, fid_k, lk_k, idxs)
            if not idxs:
                continue
            self._normalize_consortium_group(ctx, idxs)
            am_vals = {str(ctx.out[i].get("allocation_method") or "lot_total") for i in idxs if ctx.out[i].get("pro_rata_amount_cny") is not None}
            if len(am_vals) >= 2:
                dom_am = "consortium_pro_rata" if any(int(ctx.out[i].get("consortium_size") or 1) > 1 for i in idxs) else "equal_split"
                for i in idxs:
                    if ctx.out[i].get("pro_rata_amount_cny") is not None:
                        ctx.out[i]["allocation_method"] = dom_am
            sum_pr = sum((parse_money_decimal(ctx.out[i].get("pro_rata_amount_cny")) or ZERO for i in idxs), ZERO)
            max_fl = max((parse_money_decimal(ctx.out[i].get("full_lot_award_cny")) or ZERO for i in idxs), default=ZERO)
            is_complete_cons = (
                sum_pr > ZERO
                and all(str(ctx.out[i].get("allocation_method") or "") == "consortium_pro_rata" for i in idxs)
                and len(idxs) == int(ctx.out[idxs[0]].get("consortium_size") or 1)
                and abs(sum_pr - max_fl) > Decimal("0.05")
            )
            if (max_fl > ZERO and sum_pr > max_fl * Decimal("1.05")) or is_complete_cons:
                fixed_fl = sum_pr.quantize(ONE_CENT)
                for i in idxs:
                    ctx.out[i]["full_lot_award_cny"] = fixed_fl

    def _normalize_consortium_group(self, ctx: LineActivityContext, idxs: list[int]) -> None:
        if len(idxs) < 2:
            return
        is_cons = any(
            str(ctx.out[i].get("allocation_method") or "") == "consortium_pro_rata"
            or int(ctx.out[i].get("consortium_size") or 1) >= 2
            for i in idxs
        )
        if not is_cons:
            return
        lead_i = max(
            idxs,
            key=lambda i: (
                1 if bool(ctx.out[i].get("is_lead")) else 0,
                int(ctx.out[i].get("consortium_size") or 1),
                -i,
            ),
        )
        csz_norm = len(idxs)
        lead_row = ctx.out[lead_i]
        for i in idxs:
            row = ctx.out[i]
            row["consortium_size"] = csz_norm
            row["allocation_method"] = "consortium_pro_rata"
            if i == lead_i:
                row["is_lead"] = True
                row["winner_role"] = "supplier" if str(row.get("stage") or "") == "contract" else "winner"
            else:
                for bkey in ("budget_cny", "max_price_cny"):
                    if row.get(bkey) is not None:
                        if lead_row.get(bkey) is None:
                            lead_row[bkey] = row[bkey]
                        row[bkey] = None
                row["is_lead"] = False
                row["winner_role"] = "consortium_member"

    def _ensure_consortium_lead(self, ctx: LineActivityContext, fid_k: str, lk_k: str, idxs: list[int]) -> list[int]:
        has_csz2 = any(int(ctx.out[i].get("consortium_size") or 1) >= 2 for i in idxs)
        has_csz2_lead = any(bool(ctx.out[i].get("is_lead")) and int(ctx.out[i].get("consortium_size") or 1) >= 2 for i in idxs)
        if not has_csz2 or has_csz2_lead:
            return idxs
        act_lead_i = next((i for i in idxs if bool(ctx.out[i].get("is_lead")) and int(ctx.out[i].get("consortium_size") or 1) < 2), None)
        if act_lead_i is not None:
            swapped = self._try_swap_solo_lead_for_consortium_lead(ctx, fid_k, act_lead_i, idxs)
            if swapped is not None:
                return swapped
        grp_stages = {str(ctx.out[i].get("stage") or "") for i in idxs}
        cand_lead = next(
            (
                j for j in ctx.by_fid.get(fid_k, ())
                if j not in ctx.activated_idxs and bool(ctx.out[j].get("is_lead"))
                and int(ctx.out[j].get("consortium_size") or 1) >= 2
                and str(ctx.out[j].get("lot_key_norm") or "1") == lk_k
                and str(ctx.out[j].get("stage") or "") in grp_stages
                and ctx.out[j].get("superseded_reason") != "higher_stage"
            ),
            None,
        )
        if cand_lead is not None:
            ctx.out[cand_lead]["is_stage_active"] = True
            ctx.out[cand_lead]["is_project_active"] = True
            ctx.out[cand_lead]["superseded_reason"] = None
            ctx.out[cand_lead]["superseded_by_line_id"] = None
            ctx.activated_idxs.add(cand_lead)
            idxs = sorted([*idxs, cand_lead], key=lambda x: (0 if bool(ctx.out[x].get("is_lead")) else 1, x))
            max_fl_c = max((parse_money_decimal(ctx.out[x].get("full_lot_award_cny")) or ZERO for x in idxs), default=ZERO)
            if max_fl_c > ZERO:
                for x, sh in zip(idxs, ctx.split_dec_fn(max_fl_c, len(idxs))):
                    ctx.out[x]["full_lot_award_cny"] = max_fl_c.quantize(ONE_CENT)
                    ctx.out[x]["pro_rata_amount_cny"] = sh
                    ctx.out[x]["effective_amount_cny"] = sh
                    ctx.out[x]["allocation_method"] = "consortium_pro_rata"
            return idxs
        if not any(bool(ctx.out[x].get("is_lead")) for x in idxs):
            lead_x = idxs[0]
            ctx.out[lead_x]["is_lead"] = True
            ctx.out[lead_x]["winner_role"] = "winner"
            return idxs
        for x in idxs:
            if not bool(ctx.out[x].get("is_lead")):
                ctx.out[x]["is_stage_active"] = False
                ctx.out[x]["is_project_active"] = False
                ctx.out[x]["superseded_reason"] = "higher_stage"
                ctx.activated_idxs.discard(x)
        return [x for x in idxs if x in ctx.activated_idxs]

    def _try_swap_solo_lead_for_consortium_lead(
        self,
        ctx: LineActivityContext,
        fid_k: str,
        act_lead_i: int,
        idxs: list[int],
    ) -> list[int] | None:
        act_norm = ctx.row_winner_norm_name_fn(ctx.out[act_lead_i])
        act_stage = str(ctx.out[act_lead_i].get("stage") or "")
        cand_swap = next(
            (
                j for j in ctx.by_fid.get(fid_k, ())
                if j not in ctx.activated_idxs and bool(ctx.out[j].get("is_lead"))
                and int(ctx.out[j].get("consortium_size") or 1) >= 2
                and str(ctx.out[j].get("stage") or "") == act_stage
                and ctx.row_winner_norm_name_fn(ctx.out[j]) == act_norm
            ),
            None,
        )
        if cand_swap is None:
            return None
        for fld in ("lot_key_norm", "attribution_scope", "is_stage_active", "is_project_active", "allocation_method", "full_lot_award_cny", "pro_rata_amount_cny", "effective_amount_cny"):
            ctx.out[cand_swap][fld] = ctx.out[act_lead_i].get(fld)
        ctx.out[cand_swap]["superseded_reason"] = None
        ctx.out[cand_swap]["superseded_by_line_id"] = None
        ctx.out[act_lead_i]["is_stage_active"] = False
        ctx.out[act_lead_i]["is_project_active"] = False
        ctx.out[act_lead_i]["superseded_reason"] = "same_stage_duplicate"
        ctx.activated_idxs.discard(act_lead_i)
        ctx.activated_idxs.add(cand_swap)
        return [cand_swap if x == act_lead_i else x for x in idxs]


class DisjointBudgetCoverPolicy:
    """Enforce `LAW-08`: atom-disjoint `is_budget_active` projection from `budget_cover` / `max_price_cover`."""

    def apply(self, ctx: LineActivityContext) -> None:
        cover_used = list(ctx.reduced.budget_cover or ()) or list(ctx.reduced.max_price_cover or ())
        seen_budget_lks: set[str] = set()
        covered_atoms: set[str] = set()
        for cov_list, amt_s, fid in cover_used:
            cov_fs = frozenset(str(x) for x in cov_list if x)
            if not cov_fs or not cov_fs.isdisjoint(covered_atoms):
                continue
            lk_db = ctx.canonical_db_lot_key("+".join(sorted(cov_fs)))
            if lk_db in seen_budget_lks:
                continue
            cand_b = ctx.by_fid.get(str(fid), ())
            if not cand_b:
                continue
            amt_d = parse_money_decimal(amt_s)
            best_b = next(
                (
                    i for i in cand_b
                    if amt_d is not None
                    and str(ctx.out[i].get("lot_key_norm") or "1") == lk_db
                    and (rb := ctx.row_has_valid_amount_fn(ctx.out[i], "budget_cny", "max_price_cny")) is not None
                    and within_rel(rb, amt_d, Decimal("0.02"))
                ),
                next(
                    (
                        i for i in cand_b
                        if amt_d is not None
                        and (rb := ctx.row_has_valid_amount_fn(ctx.out[i], "budget_cny", "max_price_cny")) is not None
                        and within_rel(rb, amt_d, Decimal("0.02"))
                    ),
                    next((i for i in cand_b if i in ctx.activated_idxs), cand_b[0]),
                ),
            )
            r_b = ctx.out[best_b]
            cur_lk = str(r_b.get("lot_key_norm") or "1").strip()
            lk_taken_by_other = any(
                i != best_b
                and i in ctx.activated_idxs
                and str(ctx.out[i].get("lot_key_norm") or "1") == lk_db
                for i in cand_b
            )
            if best_b in ctx.activated_idxs and cur_lk == "1" and lk_db != "1" and lk_db not in seen_budget_lks and not lk_taken_by_other:
                eff_lk = lk_db
                r_b["lot_key_norm"] = lk_db
                r_b["attribution_scope"] = "project_envelope" if len(cov_fs) >= 2 else "lot_exact"
            else:
                eff_lk = cur_lk if best_b in ctx.activated_idxs else lk_db
            eff_atoms = set(eff_lk.split("+")) if eff_lk else set()
            if eff_lk in seen_budget_lks or (eff_atoms and not eff_atoms.isdisjoint(covered_atoms)):
                continue
            r_b["is_budget_active"] = True
            if best_b not in ctx.activated_idxs:
                r_b["lot_key_norm"] = lk_db
                r_b["attribution_scope"] = "project_envelope" if len(cov_fs) >= 2 else "lot_exact"
            seen_budget_lks.update((eff_lk, lk_db))
            covered_atoms.update(cov_fs)
            covered_atoms.update(eff_atoms)
        if not seen_budget_lks:
            self._activate_fallback_open_tender_budgets(ctx, seen_budget_lks, covered_atoms)

    def _activate_fallback_open_tender_budgets(
        self,
        ctx: LineActivityContext,
        seen_budget_lks: set[str],
        covered_atoms: set[str],
    ) -> None:
        tender_cands = sorted(
            (
                i for i in ctx.usable_idxs
                if str(ctx.out[i].get("stage") or "") == "tender"
                and ctx.row_has_valid_amount_fn(ctx.out[i], "budget_cny", "max_price_cny") is not None
            ),
            key=lambda i: (1 if i in ctx.activated_idxs else 0, ctx.row_pub_ts(i), str(ctx.out[i]["line_id"])),
            reverse=True,
        )
        for idx in tender_cands:
            lk_db = ctx.resolved_row_lot_key(idx)
            atoms = set(lk_db.split("+")) if lk_db else set()
            if lk_db in seen_budget_lks or (atoms and not atoms.isdisjoint(covered_atoms)):
                continue
            ctx.out[idx]["is_budget_active"] = True
            ctx.out[idx]["lot_key_norm"] = lk_db
            ctx.out[idx]["attribution_scope"] = "project_envelope" if len(atoms) >= 2 else "lot_exact"
            seen_budget_lks.add(lk_db)
            covered_atoms.update(atoms)


class CanonicalLotKeyPropagationPolicy:
    """Propagate resolved `cell_lot_keys` onto superseded unnumbered rows."""

    def apply(self, ctx: LineActivityContext) -> None:
        if not ctx.reduced.cell_lot_keys:
            return
        for i in ctx.usable_idxs:
            if i in ctx.activated_idxs or ctx.out[i]["is_budget_active"]:
                continue
            cur_lk = str(ctx.out[i].get("lot_key_norm") or "1").strip()
            fid = str(ctx.out[i]["fact_id"])
            if (cur_lk == "1" or cur_lk.startswith("1::")) and ctx.fact_is_single_unnumbered_lot(fid):
                mapped_lk = ctx.reduced.cell_lot_keys.get(fid)
                if mapped_lk and mapped_lk != "1":
                    ctx.out[i]["lot_key_norm"] = mapped_lk


class OrthogonalStageRepresentativePolicy:
    """Preserve `is_stage_active=True` (`stage_rep`) per non-void `(stage, lot)` even under higher-stage supersession."""

    def apply(self, ctx: LineActivityContext) -> None:
        if ctx.is_terminal_cluster:
            return
        by_stage_lot: dict[tuple[str, str], list[int]] = defaultdict(list)
        for i in ctx.usable_idxs:
            stg = str(ctx.out[i].get("stage") or "")
            if stg in ("tender", "candidate"):
                by_stage_lot[(stg, ctx.canonical_db_lot_key(ctx.out[i].get("lot_key_norm")))].append(i)
        for idxs in by_stage_lot.values():
            if any(ctx.out[i]["is_stage_active"] for i in idxs):
                continue
            b_hit = next((i for i in idxs if ctx.out[i]["is_budget_active"]), None)
            pick = b_hit if b_hit is not None else max(
                idxs,
                key=lambda i: (1 if ctx.row_has_valid_amount_fn(ctx.out[i], "budget_cny", "max_price_cny", "candidate_rank1_amount_cny") else 0, ctx.row_pub_ts(i), str(ctx.out[i]["line_id"])),
            )
            ctx.out[pick]["is_stage_active"] = True

        self._dedup_overlapping_candidate_stage_reps(ctx)
        if not ctx.is_reopened_cluster:
            self._restore_award_stage_reps(ctx)

    def _dedup_overlapping_candidate_stage_reps(self, ctx: LineActivityContext) -> None:
        cand_active = sorted(
            (i for i in ctx.usable_idxs if str(ctx.out[i].get("stage") or "") == "candidate" and bool(ctx.out[i].get("is_stage_active"))),
            key=lambda i: (
                1 if i in ctx.activated_idxs else 0,
                0 if "+" in str(ctx.out[i].get("lot_key_norm") or "1") else (0 if str(ctx.out[i].get("lot_key_norm") or "1") == "1" else 1),
                1 if ctx.row_has_valid_amount_fn(ctx.out[i], "candidate_rank1_amount_cny", "effective_amount_cny") is not None else 0,
                ctx.row_pub_ts(i),
                str(ctx.out[i]["line_id"]),
            ),
            reverse=True,
        )
        if len(cand_active) < 2:
            return
        covered_atoms: set[str] = set()
        seen_wk_amts: list[tuple[str, Decimal]] = []
        for idx in cand_active:
            lk_s = ctx.canonical_db_lot_key(ctx.out[idx].get("lot_key_norm"))
            atoms = set(lk_s.split("+")) if lk_s else {"1"}
            wk = ctx.row_winner_key_fn(ctx.out[idx], ctx.cluster_uscc_map) or ctx.row_winner_norm_name_fn(ctx.out[idx])
            amt = ctx.row_has_valid_amount_fn(ctx.out[idx], "candidate_rank1_amount_cny", "effective_amount_cny")
            same_wk_amt = bool(
                wk and amt is not None and any(pw == wk and within_rel(amt, pa, Decimal("0.005")) for pw, pa in seen_wk_amts)
            )
            if (not atoms.isdisjoint(covered_atoms) and idx not in ctx.activated_idxs) or same_wk_amt:
                ctx.out[idx]["is_stage_active"] = False
                if not ctx.out[idx]["is_project_active"]:
                    ctx.out[idx]["superseded_reason"] = "same_stage_duplicate"
                continue
            covered_atoms.update(atoms)
            if wk and amt is not None:
                seen_wk_amts.append((wk, amt))

    def _restore_award_stage_reps(self, ctx: LineActivityContext) -> None:
        dead_lks = {ctx.canonical_db_lot_key(k) for k, st in (ctx.reduced.lot_statuses or {}).items() if st in ("failed", "terminated")}
        aw_by_lot: dict[str, list[int]] = defaultdict(list)
        for i in ctx.usable_idxs:
            if str(ctx.out[i].get("stage") or "") == "award":
                if str(ctx.out[i].get("superseded_reason") or "") not in ("reopened_retender", "source_excluded", "content_dup"):
                    lk_k = ctx.canonical_db_lot_key(ctx.out[i].get("lot_key_norm"))
                    if lk_k not in dead_lks:
                        aw_by_lot[lk_k].append(i)
        for idxs in aw_by_lot.values():
            if not any(ctx.out[i]["is_stage_active"] for i in idxs):
                best_row = max(
                    idxs,
                    key=lambda i: (
                        1 if ctx.row_has_valid_amount_fn(ctx.out[i], "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny") is not None else 0,
                        1 if bool(ctx.out[i].get("winner_name")) else 0,
                        ctx.row_pub_ts(i),
                        str(ctx.out[i]["fact_id"]),
                    ),
                )
                best_fid = str(ctx.out[best_row]["fact_id"])
                seen_w: set[str] = set()
                for i in idxs:
                    if str(ctx.out[i]["fact_id"]) == best_fid:
                        wk = ctx.row_winner_key_fn(ctx.out[i], ctx.cluster_uscc_map) or ctx.row_winner_norm_name_fn(ctx.out[i]) or str(i)
                        if wk not in seen_w:
                            seen_w.add(wk)
                            ctx.out[i]["is_stage_active"] = True
            aw_active_sorted = sorted((i for i in idxs if ctx.out[i]["is_stage_active"]), key=lambda i: (ctx.row_pub_ts(i), str(ctx.out[i]["line_id"])), reverse=True)
            seen_stage_win: set[str] = set()
            for i in aw_active_sorted:
                wk = ctx.row_winner_key_fn(ctx.out[i], ctx.cluster_uscc_map)
                if not wk:
                    continue
                if wk in seen_stage_win:
                    ctx.out[i]["is_stage_active"] = False
                    if not ctx.out[i]["is_project_active"]:
                        ctx.out[i]["superseded_reason"] = "same_stage_duplicate"
                else:
                    seen_stage_win.add(wk)


class NonEmptyClusterActivityPolicy:
    """Guarantee non-terminal clusters with usable non-dup rows retain at least one authoritative active row."""

    _STAGE_ORDER = {"contract": 4, "award": 3, "candidate": 2, "tender": 1}

    def apply(self, ctx: LineActivityContext) -> None:
        if not ctx.usable_idxs or ctx.activated_idxs or ctx.is_terminal_cluster:
            return
        by_lot: dict[str, list[int]] = defaultdict(list)
        for i in ctx.usable_idxs:
            if str(ctx.out[i].get("superseded_reason") or "") in ("source_excluded", "content_dup"):
                continue
            by_lot[ctx.canonical_db_lot_key(ctx.out[i].get("lot_key_norm"))].append(i)
        if not by_lot:
            return
        for lk_db, idxs in by_lot.items():
            best_i = max(
                idxs,
                key=lambda i: (
                    self._STAGE_ORDER.get(str(ctx.out[i].get("stage") or ""), 0),
                    1 if ctx.row_has_valid_amount_fn(ctx.out[i], "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny", "budget_cny", "max_price_cny") is not None else 0,
                    1 if bool(ctx.out[i].get("winner_name")) else 0,
                    ctx.row_pub_ts(i),
                    str(ctx.out[i]["line_id"]),
                ),
            )
            best_fid = str(ctx.out[best_i]["fact_id"])
            best_stg = str(ctx.out[best_i].get("stage") or "")
            seen_w: set[str] = set()
            for i in idxs:
                if str(ctx.out[i]["fact_id"]) != best_fid or str(ctx.out[i].get("stage") or "") != best_stg:
                    continue
                wk = ctx.row_winner_key_fn(ctx.out[i], ctx.cluster_uscc_map) or ctx.row_winner_norm_name_fn(ctx.out[i]) or str(i)
                if wk in seen_w:
                    continue
                seen_w.add(wk)
                row = ctx.out[i]
                row["lot_key_norm"] = lk_db
                row["is_project_active"] = True
                row["is_stage_active"] = True
                row["superseded_reason"] = None
                row["superseded_by_line_id"] = None
                ctx.activated_idxs.add(i)


class SupersededLineLinkagePolicy:
    """Link inactive usable rows to deterministic minimum active `line_id` (`reopened_next_round` vs `higher_stage`)."""

    def apply(self, ctx: LineActivityContext) -> None:
        if not ctx.activated_idxs and ctx.usable_idxs and not ctx.is_terminal_cluster:
            AwardedClusterActivityStrategy()._activate_unpriced_fallback(ctx)
        first_active_lid = min((str(ctx.out[i]["line_id"]) for i in ctx.activated_idxs), default=None)
        if first_active_lid is None:
            return
        for i in ctx.usable_idxs:
            if i in ctx.activated_idxs:
                continue
            sup_def = "reopened_next_round" if str(ctx.out[i].get("notice_type") or "") in ("termination", "failure") else "higher_stage"
            if ctx.out[i]["superseded_reason"] is None:
                ctx.out[i]["superseded_reason"] = sup_def
            if ctx.out[i]["superseded_by_line_id"] is None and not (ctx.out[i]["is_budget_active"] and ctx.out[i]["superseded_by_line_id"] is not None):
                ctx.out[i]["superseded_by_line_id"] = first_active_lid


class EntityAndAllocationHygienePolicy:
    """Backfill cluster-scoped USCC/`org_*` equivalence (`F-01`) and seal `F-03`/`F-06`/`lot_total` invariants."""

    def apply(self, ctx: LineActivityContext) -> None:
        active_by_flk: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for r in ctx.out:
            self._backfill_cluster_uscc(ctx, r)
            if bool(r.get("is_project_active")) and not bool(r.get("is_content_dup")):
                self._normalize_active_allocation_method(r)
                active_by_flk[(str(r["fact_id"]), str(r.get("lot_key_norm") or "1"))].append(r)
        for grp_rows in active_by_flk.values():
            self._reconcile_group_allocation_and_lot_amt(grp_rows)

    def _reconcile_group_allocation_and_lot_amt(self, grp_rows: list[dict[str, Any]]) -> None:
        aw_rows = [r for r in grp_rows if str(r.get("stage") or "") in ("award", "contract")]
        if len(aw_rows) >= 2:
            lot_tot_rows = [
                r for r in aw_rows
                if str(r.get("allocation_method") or "") == "lot_total"
            ]
            has_sub_lot_split = any(
                (pr := parse_money_decimal(r.get("pro_rata_amount_cny"))) is not None and pr > ZERO
                and (fl := parse_money_decimal(r.get("full_lot_award_cny"))) is not None and fl > ZERO
                and pr < fl - Decimal("0.01")
                for r in lot_tot_rows
            )
            if has_sub_lot_split:
                all_prs = {
                    parse_money_decimal(r.get("pro_rata_amount_cny"))
                    for r in aw_rows
                    if parse_money_decimal(r.get("pro_rata_amount_cny")) is not None
                    and parse_money_decimal(r.get("pro_rata_amount_cny")) > ZERO
                }
                new_am = "equal_split" if len(all_prs) == 1 else "explicit_line_price"
                for r in lot_tot_rows:
                    r["allocation_method"] = new_am
        for r in aw_rows:
            if str(r.get("allocation_method") or "") == "lot_total":
                la_d = parse_money_decimal(r.get("lot_amount_cny"))
                pr_d = parse_money_decimal(r.get("pro_rata_amount_cny"))
                fl_d = parse_money_decimal(r.get("full_lot_award_cny"))
                if pr_d is not None and pr_d > ZERO and la_d is not None and la_d > ZERO and abs(pr_d - la_d) > Decimal("0.01"):
                    r["lot_amount_cny"] = pr_d
                elif la_d is not None and fl_d is not None and la_d > ZERO and fl_d > ZERO and fl_d < la_d * Decimal("0.95"):
                    r["lot_amount_cny"] = fl_d

    def _backfill_cluster_uscc(self, ctx: LineActivityContext, r: dict[str, Any]) -> None:
        if r.get("winner_uscc") or not r.get("winner_name"):
            return
        cleaned_wn = _canon.clean_org_name(str(r["winner_name"])) or str(r["winner_name"]).strip()
        nk = _PUNCT_SPACE_RE.sub("", to_halfwidth(cleaned_wn)).lower()
        mapped_u = ctx.cluster_uscc_map.get(nk)
        if mapped_u:
            r["winner_uscc"] = mapped_u
            oid = _canon.public_org_id_for(f"uscc:{mapped_u}")
            if oid:
                r["winner_org_id"] = oid

    def _normalize_active_allocation_method(self, r: dict[str, Any]) -> None:
        eff_d = parse_money_decimal(r.get("effective_amount_cny"))
        if eff_d is not None and eff_d > ZERO:
            if str(r.get("allocation_method") or "unallocated") == "unallocated":
                stg = str(r.get("stage") or "")
                if stg in ("award", "contract"):
                    pr_d = parse_money_decimal(r.get("pro_rata_amount_cny"))
                    fl_d = parse_money_decimal(r.get("full_lot_award_cny"))
                    if int(r.get("consortium_size") or 1) > 1:
                        r["allocation_method"] = "consortium_pro_rata"
                    elif pr_d is not None and fl_d is not None and fl_d > ZERO and pr_d < fl_d * Decimal("0.99"):
                        r["allocation_method"] = "equal_split"
                    else:
                        r["allocation_method"] = "lot_total"
                else:
                    r["allocation_method"] = "budget_estimate"
        elif str(r.get("allocation_method") or "") != "unallocated" and r.get("pro_rata_amount_cny") is None:
            r["allocation_method"] = "unallocated"

    def _reconcile_lot_amount_ceiling(self, r: dict[str, Any]) -> None:
        if str(r.get("stage") or "") not in ("award", "contract") or str(r.get("allocation_method") or "") != "lot_total":
            return
        pr_d = parse_money_decimal(r.get("pro_rata_amount_cny"))
        fl_d = parse_money_decimal(r.get("full_lot_award_cny"))
        la_d = parse_money_decimal(r.get("lot_amount_cny"))
        if pr_d is not None and pr_d > ZERO:
            if fl_d is not None and fl_d > ZERO and pr_d < fl_d * Decimal("0.99"):
                r["allocation_method"] = "equal_split"
                return
            r["lot_amount_cny"] = pr_d
            r["full_lot_award_cny"] = pr_d
        elif la_d is not None and fl_d is not None and la_d > ZERO and fl_d > ZERO and fl_d < la_d * Decimal("0.95"):
            r["lot_amount_cny"] = fl_d


DEFAULT_LINE_INVARIANT_POLICIES: tuple[LineInvariantPolicy, ...] = (
    ContractSupersedesAwardPolicy(),
    CrossNoticeAwardDedupPolicy(),
    ConsortiumShareConservationPolicy(),
    DisjointBudgetCoverPolicy(),
    CanonicalLotKeyPropagationPolicy(),
    OrthogonalStageRepresentativePolicy(),
    NonEmptyClusterActivityPolicy(),
    SupersededLineLinkagePolicy(),
    EntityAndAllocationHygienePolicy(),
)
