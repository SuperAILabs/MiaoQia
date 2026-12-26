"""Composable Pipeline & Strategy classes for `ProjectLedgerReducer`.

Decomposes the former 1,188-line procedural `ProjectLedgerReducer.reduce` monolith into
explicit, single-responsibility `LedgerReductionPhase` strategies and `UnindexedCellMatcher`
strategies operating on a typed `LedgerReductionContext`.
Zero SQLAlchemy, psycopg, or kernel imports (import-linter R5 safe), zero new compiled regexes.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import _PUNCT_SPACE_RE, dice_3gram

from .bidder_merge import BidderMergePolicy
from .lifecycle import REBID_TITLE_RE, _FIRST_ROUND_TITLE_RE
from .stage_classification import DEFAULT_STAGE_CLASSIFIER, StageClassificationInput
from .typed_project_codes import (
    ONE_CENT,
    ZERO,
    clean_code_raw,
    compute_lcp_lcs_residuals,
    extract_notice_code_profile,
    parse_dt_utc,
    parse_money_decimal,
    strip_subject_strict,
    to_halfwidth,
    within_rel,
)


def cell_timestamp(cell: Any) -> float:
    if cell.pub_dt is not None:
        return cell.pub_dt.timestamp()
    if cell.obs_dt is not None:
        return cell.obs_dt.timestamp()
    return 0.0


class ClusterEntityResolver:
    """Cluster-scoped `(clean_org_name <-> verified 18-char USCC)` equivalence strategy."""

    def __init__(
        self,
        uscc_map: Mapping[str, str],
        canonical_org_key_fn: Callable[[str | None, str | None], str | None],
        split_members_fn: Callable[[str | None], list[str]],
    ) -> None:
        self.uscc_map = dict(uscc_map)
        self._canon_org_key_fn = canonical_org_key_fn
        self.split_members = split_members_fn

    def canonical_key(self, name: str | None, uscc: str | None = None) -> str | None:
        u = str(uscc or "").strip().upper()
        if len(u) != 18 and isinstance(name, str) and name.strip():
            cleaned = _canon.clean_org_name(name) or name.strip()
            nk = _PUNCT_SPACE_RE.sub("", to_halfwidth(cleaned)).lower()
            u = self.uscc_map.get(nk, "")
        return self._canon_org_key_fn(name, u or None)


@dataclass
class LedgerReductionContext:
    """Typed pipeline state shared across ordered `LedgerReductionPhase` strategies."""

    cluster_id: str
    notices: list[Mapping[str, Any]]
    entity_resolver: ClusterEntityResolver
    helpers: Mapping[str, Callable[..., Any]]
    code_stems: frozenset[str] = frozenset()
    ctr_code_by_fid: dict[str, str] = field(default_factory=dict)
    ctr_meta_by_fid: dict[str, tuple[int | None, bool]] = field(default_factory=dict)
    has_multi_distinct_contracts: bool = False
    aw_annual_fids: set[str] = field(default_factory=set)
    raw_cells: list[Any] = field(default_factory=list)
    distinct_modalities: set[str] = field(default_factory=set)
    distinct_ordinals: set[int] = field(default_factory=set)
    distinct_codes: set[str] = field(default_factory=set)
    notice_level_budgets: list[tuple[Decimal, str, int, float]] = field(default_factory=list)
    notice_level_max_prices: list[tuple[Decimal, str, int, float]] = field(default_factory=list)
    basis: list[str] = field(default_factory=list)
    lot_statuses: dict[str, str] = field(default_factory=dict)
    active_cells_for_award: list[Any] = field(default_factory=list)
    budget_total: Decimal | None = None
    max_price_total: Decimal | None = None
    award_total: Decimal | None = None
    budget_cover: list[tuple[frozenset[str], Decimal, str]] = field(default_factory=list)
    max_price_cover: list[tuple[frozenset[str], Decimal, str]] = field(default_factory=list)
    award_cover: list[tuple[frozenset[str], Decimal, str]] = field(default_factory=list)
    active_winner_lines: list[dict[str, Any]] = field(default_factory=list)
    project_stage: str = "announced"
    cell_lot_keys: dict[str, str] = field(default_factory=dict)
    has_open_lots: bool = False
    reopened_lot_keys: set[str] = field(default_factory=set)
    suppressed_umbrella_fids: set[str] = field(default_factory=set)


class LedgerReductionPhase(Protocol):
    """Single composable phase in the `ProjectLedgerReducer` pipeline."""

    def execute(self, ctx: LedgerReductionContext) -> None: ...


class ContractPreScanPhase:
    """Collect statutory code stems and contract signatures across cluster notices."""

    def execute(self, ctx: LedgerReductionContext) -> None:
        stems: set[str] = set()
        for rec in ctx.notices:
            prof = extract_notice_code_profile(rec)  # type: ignore[arg-type]
            stems.update(prof.statutory_stems)
            stems.update(prof.batch_codes)
        ctx.code_stems = frozenset(stems)

        unindexed_ctr_keys: set[str] = set()
        for rec in ctx.notices:
            if rec.get("nt") != "contract":
                continue
            fid = str(rec["fid"])
            ctr_d = rec.get("ctr") if isinstance(rec.get("ctr"), dict) else {}
            ccode = clean_code_raw(ctr_d.get("code"))
            if not ccode:
                nc_raw = clean_code_raw(rec.get("nc"))
                if nc_raw and nc_raw not in ctx.code_stems:
                    ccode = nc_raw
            if ccode:
                ctx.ctr_code_by_fid[fid] = ccode
            td_raw = ctr_d.get("td")
            td_val = int(td_raw) if isinstance(td_raw, (int, float)) else None
            ctx.ctr_meta_by_fid[fid] = (td_val, bool(ctr_d.get("ann")))
            sup = ctr_d.get("sup") if isinstance(ctr_d.get("sup"), dict) else {}
            sup_n = sup.get("n")
            sup_k = ctx.entity_resolver.canonical_key(sup_n, sup.get("u")) if sup_n else None
            camt = str(parse_money_decimal(ctr_d.get("amt")) or parse_money_decimal(rec.get("aw")) or "")
            ckey = ccode or (f"{sup_k}:{camt}" if sup_k else (f"{fid}:{camt}" if camt else fid))
            unindexed_ctr_keys.add(ckey)
        ctx.has_multi_distinct_contracts = len(unindexed_ctr_keys) >= 2


class CellObservationBuildPhase:
    """Parse notice records and lots into typed `CellObs` records using `DEFAULT_STAGE_CLASSIFIER`."""

    def execute(self, ctx: LedgerReductionContext) -> None:
        is_aw_amend = ctx.helpers["is_award_amendment_pred"]
        for rec in ctx.notices:
            self._append_notice_cells(ctx, rec, is_aw_amend)

    def _append_notice_cells(
        self,
        ctx: LedgerReductionContext,
        rec: Mapping[str, Any],
        is_aw_amend: Callable[[str, str | None, bool], bool],
    ) -> None:
        fid = str(rec["fid"])
        sid = str(rec.get("sid") or "")
        ck = rec.get("ck") if isinstance(rec.get("ck"), dict) else {}
        stier = int(ck.get("tier") or 3)
        nt = str(rec.get("nt") or "tender")
        title = str(rec.get("t") or "")
        if rec.get("ann_aw"):
            ctx.aw_annual_fids.add(fid)

        decision = DEFAULT_STAGE_CLASSIFIER.classify(
            StageClassificationInput.from_ledger_record(rec),
            is_award_amend=is_aw_amend,
        )
        stage, srank = decision.reducer_stage, decision.reducer_stage_rank
        pub_dt = parse_dt_utc(rec.get("pub"))
        obs_dt = parse_dt_utc(rec.get("fobs") or rec.get("obs"))
        n_ts = pub_dt.timestamp() if pub_dt else (obs_dt.timestamp() if obs_dt else 0.0)
        self._record_notice_ceilings(ctx, rec, fid, nt, stage, stier, n_ts)

        ctr_amt, ctr_members = self._extract_contract_supplier(ctx, rec, stage)
        lots = list(rec.get("lots") or []) or [
            {"k": "1", "n": None, "b": None, "mp": None, "aw": None, "end": None, "br": None, "ws": None}
        ]
        total_lots = len(lots)
        extract_ords = ctx.helpers["extract_ordinals_from_text"]
        scan_alnum = ctx.helpers["scan_alnum_lot_code"]
        title_has_lot_marker = bool(extract_ords(title) or scan_alnum(title))

        for lot_idx, lot in enumerate(lots):
            cells = self._build_single_lot_cell(
                ctx,
                rec=rec,
                lot=lot,
                lot_idx=lot_idx,
                total_lots=total_lots,
                fid=fid,
                sid=sid,
                stier=stier,
                nt=nt,
                stage=stage,
                srank=srank,
                title=title,
                pub_dt=pub_dt,
                obs_dt=obs_dt,
                title_has_lot_marker=title_has_lot_marker,
                ctr_amt=ctr_amt,
                ctr_members=ctr_members,
            )
            ctx.raw_cells.extend(cells)

    def _record_notice_ceilings(
        self,
        ctx: LedgerReductionContext,
        rec: Mapping[str, Any],
        fid: str,
        nt: str,
        stage: str,
        stier: int,
        n_ts: float,
    ) -> None:
        n_budget = parse_money_decimal(rec.get("b"))
        n_max_price = parse_money_decimal(rec.get("mp"))
        st_p = 3 if nt == "amendment" else (2 if stage == "tender" else 1)
        if n_budget is not None and stage != "ending":
            if not (n_max_price is not None and n_max_price > ZERO and n_budget >= n_max_price * Decimal("10")):
                ctx.notice_level_budgets.append((n_budget, fid, st_p * 10 - stier, n_ts))
        if n_max_price is not None and stage != "ending":
            ctx.notice_level_max_prices.append((n_max_price, fid, st_p * 10 - stier, n_ts))

    def _extract_contract_supplier(
        self,
        ctx: LedgerReductionContext,
        rec: Mapping[str, Any],
        stage: str,
    ) -> tuple[Decimal | None, list[tuple[str, str | None, str]]]:
        ctr = rec.get("ctr")
        if not isinstance(ctr, dict) or stage == "other":
            return None, []
        ctr_amt = None
        if str(ctr.get("kind") or "").lower() not in ("ceiling", "estimated"):
            ctr_amt = parse_money_decimal(ctr.get("amt"))
        ctr_members: list[tuple[str, str | None, str]] = []
        sup = ctr.get("sup")
        if isinstance(sup, dict) and sup.get("n"):
            raw_names = ctx.entity_resolver.split_members(sup["n"])
            su = (str(sup.get("u") or "").strip().upper()) or None
            for nm in raw_names:
                u_part = su if len(raw_names) == 1 else None
                wk = ctx.entity_resolver.canonical_key(nm, u_part)
                if wk:
                    ctr_members.append((nm, u_part, wk))
        return ctr_amt, ctr_members

    def _build_single_lot_cell(
        self,
        ctx: LedgerReductionContext,
        *,
        rec: Mapping[str, Any],
        lot: Mapping[str, Any],
        lot_idx: int,
        total_lots: int,
        fid: str,
        sid: str,
        stier: int,
        nt: str,
        stage: str,
        srank: int,
        title: str,
        pub_dt: Any,
        obs_dt: Any,
        title_has_lot_marker: bool,
        ctr_amt: Decimal | None,
        ctr_members: list[tuple[str, str | None, str]],
    ) -> Any:
        parse_lot_ref = ctx.helpers["parse_lot_ref"]
        LotRef = ctx.helpers["LotRef"]
        CellObs = ctx.helpers["CellObs"]
        dedup_cell_winners = ctx.helpers["dedup_cell_winners"]
        void_endings = ctx.helpers["VOID_ENDINGS"]
        void_words = ctx.helpers["VOID_WORDS"]

        lref = parse_lot_ref(lot.get("k"), lot.get("n"), notice_title=title, total_lots=total_lots, code_stems=ctx.code_stems)
        if total_lots >= 2 and lref.is_unindexed:
            lref = LotRef(lref.raw_key, lref.raw_name, frozenset({lot_idx + 1}), None, None, False, False)
        if lref.ordinals:
            ctx.distinct_ordinals.update(lref.ordinals)
        if lref.modality:
            ctx.distinct_modalities.add(lref.modality)
        if lref.code_key:
            ctx.distinct_codes.add(lref.code_key)

        n_budget = parse_money_decimal(rec.get("b"))
        n_max_price = parse_money_decimal(rec.get("mp"))
        n_award = None if stage == "other" else parse_money_decimal(rec.get("aw"))
        lb, lmp, law, law_explicit, is_exp_b, is_exp_mp = self._resolve_lot_amounts(
            lot=lot, lref=lref, total_lots=total_lots, title_has_lot_marker=title_has_lot_marker,
            stage=stage, n_budget=n_budget, n_max_price=n_max_price, n_award=n_award, ctr_amt=ctr_amt,
        )

        end_type = lot.get("end")
        is_end = (stage == "ending") or (end_type in void_endings)
        br_dicts = [br for br in (lot.get("br") or ()) if isinstance(br, dict)]
        is_shortlist = stage == "award" and not is_end and bool(br_dicts) and all(br.get("rk") == "framework_shortlist" for br in br_dicts)
        raw_win_entries = self._collect_cell_winners(
            ctx, rec=rec, lot=lot, br_dicts=br_dicts, stage=stage, is_end=is_end,
            title=title, law=law, n_award=n_award, ctr_amt=ctr_amt, ctr_members=ctr_members,
        )

        cell_aw_fb = law
        if stage == "contract" and ctr_amt is not None and (cell_aw_fb is None or ctr_amt > ZERO):
            cell_aw_fb = ctr_amt
        is_notice_level_award = (
            stage == "award" and total_lots == 1 and n_award is not None and n_award > ZERO
            and (law_explicit is None or within_rel(law_explicit, n_award, Decimal("0.005")))
        )
        if self._is_true_hybrid_consortium_lot(stage, is_end, raw_win_entries):
            return self._build_hybrid_consortium_cells(
                ctx, lref=lref, raw_win_entries=raw_win_entries,
                fid=fid, sid=sid, stier=stier, nt=nt, stage=stage, srank=srank,
                pub_dt=pub_dt, obs_dt=obs_dt, title=title,
                lb=lb, lmp=lmp, is_exp_b=is_exp_b, is_exp_mp=is_exp_mp, is_shortlist=is_shortlist,
            )

        wlines, wkeys, lead_k = dedup_cell_winners(raw_win_entries, cell_aw_fb, is_notice_level_award=is_notice_level_award)
        if stage == "award" and not is_end and not raw_win_entries and (law is None or law <= ZERO):
            void_blob = f"{title} {lot.get('n') or ''} {end_type or ''}"
            if any(w in void_blob for w in void_words):
                is_end = True
                end_type = end_type or ("terminated" if any(w in void_blob for w in ("终止", "取消")) else "voided")

        eff_aw = cell_aw_fb
        if wlines and wlines[0].full_lot_award_cny is not None:
            eff_aw = wlines[0].full_lot_award_cny
        elif stage == "candidate":
            for br in br_dicts:
                if br.get("rn") in (1, "1", None):
                    eff_aw = eff_aw or parse_money_decimal(br.get("p")) or parse_money_decimal(br.get("a"))
                    break
        if stage == "candidate" and not raw_win_entries:
            cand_rank1_entries: list[tuple[list[tuple[str, str | None, str]], Decimal | None]] = []
            for br in br_dicts:
                if br.get("rn") in (1, "1", None) and br.get("iw") is not False:
                    members = self._extract_br_entity_members(ctx, br)
                    if members:
                        bp = parse_money_decimal(br.get("p")) or parse_money_decimal(br.get("a"))
                        cand_rank1_entries.append((members, bp))
                        break
            if cand_rank1_entries:
                _, cand_wks, cand_lk = dedup_cell_winners(cand_rank1_entries, None, is_notice_level_award=False)
                wkeys, lead_k = cand_wks, cand_lk

        if is_end:
            eff_aw = None

        return [CellObs(
            fact_id=fid, source_id=sid, source_tier=stier, notice_type=nt,
            stage=stage, stage_rank=srank, pub_dt=pub_dt, obs_dt=obs_dt,
            lot_ref=lref, coverage=frozenset(),
            budget_cny=lb, max_price_cny=lmp, award_cny=eff_aw,
            is_explicit_lot_budget=is_exp_b, is_explicit_lot_max_price=is_exp_mp,
            is_ending=is_end, ending_type=end_type, title=title,
            winners=wlines, winner_keys=wkeys, lead_key=lead_k,
            is_rebid=bool(REBID_TITLE_RE.search(title)),
            is_first_round=bool(_FIRST_ROUND_TITLE_RE.search(title)),
            is_shortlist=is_shortlist,
        )]

    @staticmethod
    def _is_true_hybrid_consortium_lot(
        stage: str,
        is_end: bool,
        raw_win_entries: list[tuple[list[tuple[str, str | None, str]], Decimal | None]],
    ) -> bool:
        if stage != "award" or is_end or len(raw_win_entries) < 2:
            return False
        if not any(len(members) >= 2 for members, _ in raw_win_entries):
            return False
        if any(bp is None or bp <= ZERO for _, bp in raw_win_entries):
            return False
        seen_keys: set[str] = set()
        for members, _ in raw_win_entries:
            cur_keys = {m[2] for m in members if m[2]}
            if not cur_keys.isdisjoint(seen_keys):
                return False
            seen_keys.update(cur_keys)
        return True

    def _build_hybrid_consortium_cells(
        self,
        ctx: LedgerReductionContext,
        *,
        lref: Any,
        raw_win_entries: list[tuple[list[tuple[str, str | None, str]], Decimal | None]],
        fid: str,
        sid: str,
        stier: int,
        nt: str,
        stage: str,
        srank: int,
        pub_dt: Any,
        obs_dt: Any,
        title: str,
        lb: Decimal | None,
        lmp: Decimal | None,
        is_exp_b: bool,
        is_exp_mp: bool,
        is_shortlist: bool,
    ) -> list[Any]:
        LotRef = ctx.helpers["LotRef"]
        CellObs = ctx.helpers["CellObs"]
        dedup_cell_winners = ctx.helpers["dedup_cell_winners"]
        canonical_db_lot_key = ctx.helpers["canonical_db_lot_key"]
        base_k = canonical_db_lot_key(
            lref.code_key or (str(min(lref.ordinals)) if lref.ordinals else lref.raw_key) or "1"
        )
        out_cells: list[Any] = []
        for b_ord, entry in enumerate(raw_win_entries, start=1):
            slot_k = f"{base_k}::b{b_ord}"
            ctx.distinct_codes.add(slot_k)
            sub_lref = LotRef(
                raw_key=slot_k, raw_name=lref.raw_name, ordinals=frozenset(),
                modality=None, code_key=slot_k, is_whole_scope=False, is_unindexed=False,
            )
            sub_wlines, sub_wkeys, sub_lead_k = dedup_cell_winners([entry], entry[1], is_notice_level_award=False)
            sub_eff_aw = sub_wlines[0].full_lot_award_cny if (sub_wlines and sub_wlines[0].full_lot_award_cny is not None) else entry[1]
            out_cells.append(CellObs(
                fact_id=fid, source_id=sid, source_tier=stier, notice_type=nt,
                stage=stage, stage_rank=srank, pub_dt=pub_dt, obs_dt=obs_dt,
                lot_ref=sub_lref, coverage=frozenset(),
                budget_cny=lb if b_ord == 1 else None,
                max_price_cny=lmp if b_ord == 1 else None,
                award_cny=sub_eff_aw,
                is_explicit_lot_budget=is_exp_b if b_ord == 1 else False,
                is_explicit_lot_max_price=is_exp_mp if b_ord == 1 else False,
                is_ending=False, ending_type=None, title=title,
                winners=sub_wlines, winner_keys=sub_wkeys, lead_key=sub_lead_k,
                is_rebid=bool(REBID_TITLE_RE.search(title)),
                is_first_round=bool(_FIRST_ROUND_TITLE_RE.search(title)),
                is_shortlist=is_shortlist,
            ))
        return out_cells

    def _resolve_lot_amounts(
        self,
        *,
        lot: Mapping[str, Any],
        lref: Any,
        total_lots: int,
        title_has_lot_marker: bool,
        stage: str,
        n_budget: Decimal | None,
        n_max_price: Decimal | None,
        n_award: Decimal | None,
        ctr_amt: Decimal | None,
    ) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None, bool, bool]:
        lb = parse_money_decimal(lot.get("b"))
        lmp = parse_money_decimal(lot.get("mp"))
        law = parse_money_decimal(lot.get("aw"))
        law_explicit = law
        is_exp_b = lb is not None
        is_exp_mp = lmp is not None
        whole_single_ok = (
            total_lots == 1 and lref.ordinals <= frozenset({1})
            and not lref.code_key and not lref.modality and not title_has_lot_marker
        )
        if whole_single_ok and lb is not None and n_budget is not None and Decimal("1.15") * lb <= n_budget <= Decimal("8.0") * lb:
            is_exp_b, lb = False, n_budget
        elif total_lots == 1 and lb is None:
            lb = n_budget
        if whole_single_ok and lmp is not None and n_max_price is not None and Decimal("1.15") * lmp <= n_max_price <= Decimal("8.0") * lmp:
            is_exp_mp, lmp = False, n_max_price
        if total_lots == 1:
            if lmp is None:
                lmp = n_max_price
            if law is None:
                law = n_award if stage == "award" else (ctr_amt if stage == "contract" else n_award)
        if lb is not None and lmp is not None and lmp > ZERO and lb >= lmp * Decimal("10"):
            lb = None
        return lb, lmp, law, law_explicit, is_exp_b, is_exp_mp

    def _collect_cell_winners(
        self,
        ctx: LedgerReductionContext,
        *,
        rec: Mapping[str, Any],
        lot: Mapping[str, Any],
        br_dicts: list[dict[str, Any]],
        stage: str,
        is_end: bool,
        title: str,
        law: Decimal | None,
        n_award: Decimal | None,
        ctr_amt: Decimal | None,
        ctr_members: list[tuple[str, str | None, str]],
    ) -> list[tuple[list[tuple[str, str | None, str]], Decimal | None]]:
        if stage not in ("award", "contract") or is_end:
            return []
        has_exp_ctr_aw = (
            stage == "award"
            and any(br.get("rk") == "contract_award" for br in br_dicts)
            and any(br.get("rk") is None and br.get("rn") is not None for br in br_dicts)
        )
        cand_br_list = [
            b for b in br_dicts
            if b.get("rk") != "framework_shortlist"
            and not (has_exp_ctr_aw and b.get("rk") != "contract_award")
            and (
                (stage == "award" and ((b.get("st") == "award" and b.get("iw") is not False) or b.get("iw") is True))
                or (stage == "contract" and b.get("iw") is not False)
            )
        ]
        cand_br_list = self._maybe_fold_consortium_rows(rec, lot, cand_br_list, stage, title, law, n_award)
        raw_win_entries: list[tuple[list[tuple[str, str | None, str]], Decimal | None]] = []
        for src_list in (cand_br_list, lot.get("ws") or ()):
            for br in src_list:
                if not isinstance(br, dict) or br.get("rk") == "framework_shortlist":
                    continue
                if has_exp_ctr_aw and br.get("rk") != "contract_award":
                    continue
                bst, iw = br.get("st"), br.get("iw")
                if stage == "award" and not ((bst == "award" and iw is not False) or iw is True):
                    continue
                if stage == "contract" and iw is False:
                    continue
                members = self._extract_br_entity_members(ctx, br)
                if members:
                    bp = parse_money_decimal(br.get("p")) or parse_money_decimal(br.get("a"))
                    raw_win_entries.append((members, bp))
        if not raw_win_entries and stage == "contract" and ctr_members:
            raw_win_entries.append((ctr_members, ctr_amt or law))
        return raw_win_entries

    def _maybe_fold_consortium_rows(
        self,
        rec: Mapping[str, Any],
        lot: Mapping[str, Any],
        cand_br_list: list[dict[str, Any]],
        stage: str,
        title: str,
        law: Decimal | None,
        n_award: Decimal | None,
    ) -> list[dict[str, Any]]:
        if stage != "award" or not (2 <= len(cand_br_list) <= 10):
            return cand_br_list
        if any(b.get("cm") for b in cand_br_list) or any(b.get("hi") for b in cand_br_list):
            return cand_br_list
        bm_input = [
            {
                "stage": b.get("st") or "award",
                "is_winner": b.get("iw"),
                "result_kind": b.get("rk"),
                "bidder": {"name_raw": (b.get("b") or {}).get("n"), "uscc": (b.get("b") or {}).get("u")},
                "price": {"value": b.get("p") or b.get("a"), "currency": "CNY"} if (b.get("p") or b.get("a")) else None,
            }
            for b in cand_br_list
            if isinstance(b.get("b"), dict) and (b.get("b") or {}).get("n")
        ]
        if len(bm_input) != len(cand_br_list):
            return cand_br_list
        ref_aw_val = law if law is not None else n_award
        folded_bm = BidderMergePolicy.fold_single_lot_award_consortiums(
            bm_input,
            title=title,
            procurement_category=str(rec.get("pcat") or "") or None,
            total_lots=1,
            notice_award_amount={"value": str(ref_aw_val), "currency": "CNY"} if ref_aw_val is not None else None,
            has_contract_pricing=bool(lot.get("hcp")),
        )
        if len(folded_bm) >= len(bm_input):
            return cand_br_list
        return [
            {
                "b": {"n": (fb.get("bidder") or {}).get("name_raw"), "u": (fb.get("bidder") or {}).get("uscc")},
                "cm": [{"n": m.get("name_raw"), "u": m.get("uscc")} for m in (fb.get("consortium_members") or ())],
                "p": (fb.get("price") or {}).get("value") if isinstance(fb.get("price"), dict) else None,
                "a": None,
                "st": fb.get("stage"),
                "iw": fb.get("is_winner"),
                "rk": fb.get("result_kind"),
            }
            for fb in folded_bm
        ]

    def _extract_br_entity_members(
        self,
        ctx: LedgerReductionContext,
        br: Mapping[str, Any],
    ) -> list[tuple[str, str | None, str]]:
        members: list[tuple[str, str | None, str]] = []
        seen_mk: set[str] = set()
        b_obj = br.get("b")
        cm_list = [m for m in (br.get("cm") or []) if isinstance(m, dict) and m.get("n")]
        for m_obj in (([b_obj] if b_obj else []) + cm_list):
            if not isinstance(m_obj, dict) or not m_obj.get("n"):
                continue
            parts = ctx.entity_resolver.split_members(m_obj["n"])
            mu = (str(m_obj.get("u") or "").strip().upper()) or None
            for nm in parts:
                u_part = mu if len(parts) == 1 else None
                wk = ctx.entity_resolver.canonical_key(nm, u_part)
                if wk and wk not in seen_mk:
                    seen_mk.add(wk)
                    members.append((nm, u_part, wk))
        return members


class PhysicalLotBasisPhase:
    """Derive canonical physical lot basis `L1..Ln / C:code / M:modality / D:disc` (zero winner-encoded lot keys)."""

    def execute(self, ctx: LedgerReductionContext) -> None:
        disc_tags_by_fid = self._compute_subject_discriminators(ctx)
        has_distinct_disc_tags = len(set(disc_tags_by_fid.values())) >= 2
        self._align_modality_to_named_ordinals(ctx)
        self._promote_implicit_lot1_against_higher_ordinals(ctx)

        collapse_modalities = (
            len(ctx.distinct_modalities) == 1 and not ctx.distinct_ordinals and not ctx.distinct_codes
        )
        basis_sort_key = ctx.helpers["basis_sort_key"]
        basis_set: set[str] = set()
        for c in ctx.raw_cells:
            lr = c.lot_ref
            if lr.ordinals:
                for o in lr.ordinals:
                    tok = f"L{o}:D:{disc_tags_by_fid[c.fact_id]}" if (has_distinct_disc_tags and c.fact_id in disc_tags_by_fid) else f"L{o}"
                    basis_set.add(tok)
            elif lr.code_key:
                basis_set.add(f"C:{lr.code_key}")
            elif lr.modality and not collapse_modalities:
                basis_set.add(f"M:{lr.modality}")
            elif has_distinct_disc_tags and c.fact_id in disc_tags_by_fid:
                basis_set.add(f"D:{disc_tags_by_fid[c.fact_id]}")
        ctx.basis = sorted(basis_set or {"L1"}, key=basis_sort_key)

        for c in ctx.raw_cells:
            lr = c.lot_ref
            if lr.ordinals:
                if has_distinct_disc_tags and c.fact_id in disc_tags_by_fid:
                    c.coverage = frozenset(f"L{o}:D:{disc_tags_by_fid[c.fact_id]}" for o in lr.ordinals)
                else:
                    c.coverage = frozenset(f"L{o}" for o in lr.ordinals)
            elif lr.code_key:
                c.coverage = frozenset({f"C:{lr.code_key}"})
            elif lr.modality and not collapse_modalities:
                c.coverage = frozenset({f"M:{lr.modality}"})
            elif has_distinct_disc_tags and c.fact_id in disc_tags_by_fid:
                c.coverage = frozenset({f"D:{disc_tags_by_fid[c.fact_id]}"})
            elif len(ctx.basis) == 1:
                c.coverage = frozenset(ctx.basis)
            else:
                c.coverage = frozenset()

    def _compute_subject_discriminators(self, ctx: LedgerReductionContext) -> dict[str, str]:
        ord_to_fids: dict[int, set[str]] = defaultdict(set)
        for c in ctx.raw_cells:
            if not c.is_rebid and not c.is_ending and len(c.lot_ref.ordinals) == 1:
                ord_to_fids[next(iter(c.lot_ref.ordinals))].add(c.fact_id)
        shared_ord_fids = {fid for fset in ord_to_fids.values() if len(fset) >= 2 for fid in fset}
        unindexed_fids = {
            c.fact_id for c in ctx.raw_cells
            if (not c.lot_ref.ordinals and not c.lot_ref.code_key and not c.lot_ref.modality)
            or (c.fact_id in shared_ord_fids and not c.is_rebid and not c.is_ending)
        }
        if len(unindexed_fids) < 2:
            return {}
        strip_inline = ctx.helpers["strip_inline_code_label"]
        subj_by_fid: dict[str, str] = {}
        for rec in ctx.notices:
            fid_r = str(rec["fid"])
            if fid_r not in unindexed_fids:
                continue
            p_r = extract_notice_code_profile(rec)  # type: ignore[arg-type]
            all_c = tuple(p_r.statutory_stems | p_r.approval_codes | p_r.batch_codes | p_r.inline_batch_codes | p_r.contract_codes)
            raw_t = strip_inline(str(rec.get("t") or ""))
            cs = REBID_TITLE_RE.sub("", strip_subject_strict(raw_t, buyer=str(rec.get("bn") or ""), codes=all_c)).strip()
            if cs:
                subj_by_fid[fid_r] = cs
        res_map = compute_lcp_lcs_residuals(subj_by_fid)
        if len({r for r in res_map.values() if r}) < 2:
            return {}
        if self._should_activate_residuals(ctx, res_map):
            return {f: r for f, r in res_map.items() if r}
        return {}

    def _should_activate_residuals(self, ctx: LedgerReductionContext, res_map: Mapping[str, str]) -> bool:
        norm_whole = ctx.helpers["norm_whole_scope_token"]
        whole_keys = ctx.helpers["WHOLE_SCOPE_KEYS"]
        alnum_tokens = ctx.helpers["alnum_code_tokens"]

        cell_by_fid: dict[str, list[Any]] = defaultdict(list)
        for c in ctx.raw_cells:
            cell_by_fid[c.fact_id].append(c)
        stat_by_fid = {str(rec["fid"]): extract_notice_code_profile(rec).statutory_stems for rec in ctx.notices}  # type: ignore[arg-type]

        def _valid_scope_pair(ra: str, rb: str) -> bool:
            if len(ra) < 2 or len(rb) < 2 or ra in rb or rb in ra:
                return False
            if norm_whole(ra) in whole_keys and norm_whole(rb) in whole_keys:
                return False
            if dice_3gram(ra, rb) < 0.50:
                return True
            ta, tb = alnum_tokens(ra), alnum_tokens(rb)
            return bool(ta and tb and ta.isdisjoint(tb))

        res_fids = [f for f, r in res_map.items() if r]
        for ia, fa in enumerate(res_fids):
            ra = res_map[fa]
            ca_list = cell_by_fid.get(fa, [])
            sa_set = {c.stage for c in ca_list}
            wa_set = set().union(*(c.winner_keys for c in ca_list if c.winner_keys)) if ca_list else set()
            aa_vals = [c.award_cny or c.max_price_cny or c.budget_cny for c in ca_list if (c.award_cny or c.max_price_cny or c.budget_cny)]
            for fb in res_fids[ia + 1:]:
                rb = res_map[fb]
                if rb == ra or not _valid_scope_pair(ra, rb):
                    continue
                cb_list = cell_by_fid.get(fb, [])
                sb_set = {c.stage for c in cb_list}
                wb_set = set().union(*(c.winner_keys for c in cb_list if c.winner_keys)) if cb_list else set()
                ab_vals = [c.award_cny or c.max_price_cny or c.budget_cny for c in cb_list if (c.award_cny or c.max_price_cny or c.budget_cny)]
                same_stem = bool(stat_by_fid.get(fa) and stat_by_fid.get(fa) == stat_by_fid.get(fb))
                cross_stage_pair = bool(sa_set & sb_set) or bool((sa_set | sb_set) <= {"tender", "award", "contract"})
                if same_stem and cross_stage_pair and aa_vals and ab_vals and within_rel(max(aa_vals), max(ab_vals), Decimal("0.005")):
                    continue
                if same_stem and wa_set and wb_set and bool(wa_set & wb_set) and aa_vals and ab_vals and within_rel(max(aa_vals), max(ab_vals), Decimal("0.005")):
                    continue
                return True
        return False

    def _align_modality_to_named_ordinals(self, ctx: LedgerReductionContext) -> None:
        LotRef = ctx.helpers["LotRef"]
        ord_lot_names: list[tuple[frozenset[int], str]] = []
        for c in ctx.raw_cells:
            if len(c.lot_ref.ordinals) == 1 and c.lot_ref.raw_name:
                nm_c = _PUNCT_SPACE_RE.sub("", to_halfwidth(c.lot_ref.raw_name)).lower()
                if len(nm_c) >= 4:
                    ord_lot_names.append((c.lot_ref.ordinals, nm_c))
        if not ord_lot_names:
            return
        for c in ctx.raw_cells:
            lr = c.lot_ref
            if lr.ordinals or lr.code_key or not lr.modality:
                continue
            m_c = _PUNCT_SPACE_RE.sub("", to_halfwidth(lr.modality)).lower()
            if len(m_c) < 4:
                continue
            for ords, nm_c in ord_lot_names:
                if dice_3gram(m_c, nm_c) >= 0.80 or (min(len(m_c), len(nm_c)) >= 8 and (m_c.startswith(nm_c[:8]) or nm_c.startswith(m_c[:8]))):
                    c.lot_ref = LotRef(lr.raw_key, lr.raw_name, ords, None, None, False, False)
                    break

    def _promote_implicit_lot1_against_higher_ordinals(self, ctx: LedgerReductionContext) -> None:
        if not any(o >= 2 for o in ctx.distinct_ordinals):
            return
        LotRef = ctx.helpers["LotRef"]
        ge2_wks: set[str] = set()
        l1_explicit_wks: set[str] = set()
        for rc in ctx.raw_cells:
            if not rc.winner_keys or rc.is_ending:
                continue
            if any(o >= 2 for o in rc.lot_ref.ordinals):
                ge2_wks.update(rc.winner_keys)
            elif rc.lot_ref.ordinals == frozenset({1}) and not rc.lot_ref.is_unindexed:
                l1_explicit_wks.update(rc.winner_keys)
        for c in ctx.raw_cells:
            lr = c.lot_ref
            if not (
                lr.is_unindexed and not lr.code_key and not lr.modality
                and not c.is_rebid and not c.is_ending
                and str(lr.raw_key or "").strip() in ("1", "01")
                and c.stage in ("award", "contract")
            ):
                continue
            belongs_to_ge2 = bool(c.winner_keys and (c.winner_keys & ge2_wks))
            conflicts_l1_explicit = bool(c.winner_keys and l1_explicit_wks and c.winner_keys.isdisjoint(l1_explicit_wks))
            if not belongs_to_ge2 and not conflicts_l1_explicit:
                c.lot_ref = LotRef(lr.raw_key, lr.raw_name, frozenset({1}), None, None, False, False)
                ctx.distinct_ordinals.add(1)


class BipartiteFollowUpAlignmentPhase:
    """Align unindexed follow-up contracts/awards onto the physical lot basis via strategy chain."""

    def execute(self, ctx: LedgerReductionContext) -> None:
        if len(ctx.basis) >= 2:
            self._align_unindexed_cells(ctx)
        if ctx.has_multi_distinct_contracts:
            self._split_multi_distinct_contracts(ctx)
        self._partition_disjoint_l1_packages(ctx)
        self._remap_round2_partial_lots(ctx)

    def _align_unindexed_cells(self, ctx: LedgerReductionContext) -> None:
        subset_sum_match = ctx.helpers["subset_sum_match"]
        basis_sort_key = ctx.helpers["basis_sort_key"]
        indexed_by_winner: dict[str, list[tuple[frozenset[str], Decimal, str]]] = defaultdict(list)
        for c in ctx.raw_cells:
            if (
                c.coverage
                and not all(k.startswith("D:") for k in c.coverage)
                and c.stage in ("award", "contract", "candidate")
                and not c.is_ending
                and c.award_cny is not None
            ):
                for wk in c.winner_keys:
                    indexed_by_winner[wk].append((c.coverage, c.award_cny, c.stage))

        lot_winner_amts: dict[str, dict[str, Decimal]] = defaultdict(dict)
        for stg_pref in ("award", "contract", "candidate"):
            for c in ctx.raw_cells:
                if len(c.coverage) == 1 and c.stage == stg_pref and not c.is_ending and c.award_cny is not None:
                    lk = next(iter(c.coverage))
                    if not lk.startswith("D:"):
                        for wk in c.winner_keys:
                            lot_winner_amts[wk].setdefault(lk, c.award_cny)

        realigned_disc = False
        for c in ctx.raw_cells:
            is_disc_unindexed = (
                len(c.coverage) == 1
                and next(iter(c.coverage)).startswith("D:")
                and c.lot_ref.is_unindexed
                and c.stage in ("award", "contract")
                and not c.is_ending
                and bool(ctx.distinct_codes or len(ctx.distinct_ordinals) >= 2)
            )
            if c.coverage and not is_disc_unindexed:
                continue
            if c.stage not in ("award", "contract") or c.is_ending:
                if not c.coverage:
                    c.coverage = frozenset(ctx.basis)
                continue
            matched_cov = self._match_single_unindexed_cell(ctx, c, indexed_by_winner, lot_winner_amts, subset_sum_match)
            if is_disc_unindexed and (matched_cov == frozenset(ctx.basis) or any(k.startswith(("K:", "D:")) for k in matched_cov)):
                continue
            if is_disc_unindexed and matched_cov != c.coverage:
                realigned_disc = True
            c.coverage = matched_cov

        if realigned_disc:
            used_atoms = {k for rc in ctx.raw_cells for k in rc.coverage}
            ctx.basis = sorted(
                [k for k in ctx.basis if not k.startswith("D:") or k in used_atoms] or ["L1"],
                key=basis_sort_key,
            )

    def _match_single_unindexed_cell(
        self,
        ctx: LedgerReductionContext,
        c: Any,
        indexed_by_winner: Mapping[str, list[tuple[frozenset[str], Decimal, str]]],
        lot_winner_amts: Mapping[str, Mapping[str, Decimal]],
        subset_sum_match: Callable[..., list[str] | None],
    ) -> frozenset[str]:
        rel_tol = Decimal("0.15") if c.stage == "contract" else Decimal("0.005")
        if c.award_cny is not None:
            comp_hits = {
                cov_o
                for wk in c.winner_keys
                for cov_o, amt_o, stg_o in indexed_by_winner.get(wk, ())
                if stg_o in ("award", "contract") and within_rel(c.award_cny, amt_o, Decimal("0.005"))
            }
            if not comp_hits:
                comp_hits = {
                    cov_o
                    for wk in c.winner_keys
                    for cov_o, amt_o, stg_o in indexed_by_winner.get(wk, ())
                    if stg_o == "candidate" and within_rel(c.award_cny, amt_o, Decimal("0.005"))
                }
            if len(comp_hits) == 1:
                return next(iter(comp_hits))
        cand_lots: dict[str, Decimal] = {}
        for wk in c.winner_keys:
            cand_lots.update(lot_winner_amts.get(wk, {}))
        if len(cand_lots) == 1:
            only_lk, only_amt = next(iter(cand_lots.items()))
            if (
                c.award_cny is None
                or within_rel(c.award_cny, only_amt, rel_tol)
                or (c.stage == "contract" and c.award_cny <= only_amt * Decimal("1.05"))
            ):
                return frozenset({only_lk})
        elif len(cand_lots) >= 2 and c.award_cny is not None:
            matched = subset_sum_match(c.award_cny, sorted(cand_lots.items()), Decimal("0.005"))
            if not matched and c.stage == "contract":
                matched = subset_sum_match(c.award_cny, sorted(cand_lots.items()), rel_tol)
            if matched:
                return frozenset(matched)
        if c.award_cny is not None:
            all_lot_amts: dict[str, Decimal] = {}
            for rc in ctx.raw_cells:
                if len(rc.coverage) == 1 and rc.stage in ("award", "contract") and not rc.is_ending and rc.award_cny is not None:
                    all_lot_amts.setdefault(next(iter(rc.coverage)), rc.award_cny)
            matched = subset_sum_match(c.award_cny, sorted(all_lot_amts.items()), Decimal("0.005"))
            if matched:
                return frozenset(matched)
        if c.stage == "contract" and ctx.has_multi_distinct_contracts:
            c_tag = ctx.ctr_code_by_fid.get(c.fact_id) or f"fid_{c.fact_id}"
            u_key = f"K:{c_tag}"
            if u_key not in ctx.basis:
                ctx.basis.append(u_key)
            return frozenset({u_key})
        if c.lead_key:
            slot_idx = sum(1 for x in ctx.basis if x.startswith("K:U:")) + 1
            u_key = f"K:U:{slot_idx}"
            if u_key not in ctx.basis:
                ctx.basis.append(u_key)
            return frozenset({u_key})
        return frozenset(ctx.basis)

    def _split_multi_distinct_contracts(self, ctx: LedgerReductionContext) -> None:
        basis_sort_key = ctx.helpers["basis_sort_key"]
        ctr_by_cov: dict[frozenset[str], list[Any]] = defaultdict(list)
        for c in ctx.raw_cells:
            if c.stage == "contract" and not c.is_ending and c.coverage:
                ctr_by_cov[c.coverage].append(c)

        for cov, ctr_cells in ctr_by_cov.items():
            if len(ctr_cells) < 2:
                continue

            def _ctr_sig(cell: Any) -> str:
                ccode = ctx.ctr_code_by_fid.get(cell.fact_id)
                return ccode if ccode else (f"{cell.lead_key}:{cell.award_cny}" if cell.lead_key else f"{cell.fact_id}:{cell.award_cny}")

            if len({_ctr_sig(c) for c in ctr_cells}) < 2:
                continue
            has_distinct_codes = len({ctx.ctr_code_by_fid.get(c.fact_id) for c in ctr_cells if ctx.ctr_code_by_fid.get(c.fact_id)}) >= 2
            distinct_lead_amt = {(c.lead_key, str(c.award_cny)) for c in ctr_cells if c.award_cny is not None}
            if not has_distinct_codes and len(distinct_lead_amt) < 2:
                continue
            umbrella_ctrs = self._detect_umbrella_contracts(ctx, ctr_cells)
            split_ctrs = [c for c in ctr_cells if c.fact_id not in umbrella_ctrs]
            if self._is_partial_subcontract_group_under_award(ctx, cov, split_ctrs):
                continue
            aw_amts = {c.award_cny for c in ctx.raw_cells if c.stage == "award" and not c.is_ending and c.coverage == cov and c.award_cny is not None}
            if len(aw_amts) == 1 and not has_distinct_codes and any(c.award_cny == next(iter(aw_amts)) for c in split_ctrs) and len({c.award_cny for c in split_ctrs}) == 1:
                continue
            cov_prefix = "+".join(sorted(cov))
            sig_to_slot: dict[str, str] = {}
            new_sub_keys: list[str] = []
            ordered_split = sorted(
                split_ctrs,
                key=lambda x: (str(ctx.ctr_code_by_fid.get(x.fact_id) or ""), str(x.award_cny or ""), x.fact_id),
            )
            for c in ordered_split:
                sig = _ctr_sig(c)
                uk = sig_to_slot.get(sig)
                if uk is None:
                    uk = f"K:{cov_prefix}:c{len(sig_to_slot) + 1}"
                    sig_to_slot[sig] = uk
                    new_sub_keys.append(uk)
                c.coverage = frozenset({uk})
            for c in split_ctrs:
                if c.coverage == cov:
                    c.coverage = frozenset({sig_to_slot[_ctr_sig(c)]})
            if not new_sub_keys:
                continue
            new_sub_fs = frozenset(new_sub_keys)
            for c in ctx.raw_cells:
                if c not in split_ctrs and c.coverage == cov:
                    c.coverage = new_sub_fs
            if len(cov) == 1:
                old_atom = next(iter(cov))
                ctx.basis = [x for x in ctx.basis if x != old_atom] + new_sub_keys
                for c in ctx.raw_cells:
                    if old_atom in c.coverage and c.stage != "contract":
                        c.coverage = (c.coverage - cov) | new_sub_fs
            else:
                ctx.basis.extend(uk for uk in new_sub_keys if uk not in ctx.basis)
            ctx.basis = sorted(set(ctx.basis), key=basis_sort_key)

    def _is_partial_subcontract_group_under_award(
        self,
        ctx: LedgerReductionContext,
        cov: frozenset[str],
        split_ctrs: Sequence[Any],
    ) -> bool:
        aw_cells = [
            c for c in ctx.raw_cells
            if c.stage == "award" and not c.is_ending and c.coverage == cov and c.award_cny is not None and c.award_cny > ZERO
        ]
        if not aw_cells or not split_ctrs:
            return False
        best_aw = max(aw_cells, key=lambda x: (1 if x.winners else 0, -x.source_tier, cell_timestamp(x)))
        w_ctr = set().union(*(c.winner_keys for c in split_ctrs))
        if best_aw.winner_keys and w_ctr and not w_ctr.issubset(best_aw.winner_keys):
            return False
        uniq_amts: dict[str, Decimal] = {}
        for cc in split_ctrs:
            if cc.award_cny is not None and cc.award_cny > ZERO:
                sig = ctx.ctr_code_by_fid.get(cc.fact_id) or (f"{cc.lead_key}:{cc.award_cny}" if cc.lead_key else cc.fact_id)
                uniq_amts[sig] = max(uniq_amts.get(sig, ZERO), cc.award_cny)
        ctr_sum = sum(uniq_amts.values(), ZERO)
        return ZERO < ctr_sum < best_aw.award_cny * Decimal("0.95")

    def _detect_umbrella_contracts(self, ctx: LedgerReductionContext, ctr_cells: Sequence[Any]) -> set[str]:
        priced_ctrs = [c for c in ctr_cells if c.award_cny is not None and c.award_cny > ZERO]
        if len(priced_ctrs) < 3:
            return set()
        umbrella: set[str] = set()
        for uc in priced_ctrs:
            uc_code = ctx.ctr_code_by_fid.get(uc.fact_id)
            other_ctrs = [x for x in priced_ctrs if x.fact_id != uc.fact_id]
            other_codes = {ctx.ctr_code_by_fid.get(x.fact_id) for x in other_ctrs if ctx.ctr_code_by_fid.get(x.fact_id)}
            if uc_code and uc_code not in other_codes:
                continue
            other_winners = set().union(*(x.winner_keys for x in other_ctrs))
            if other_winners and not other_winners.issubset(uc.winner_keys):
                continue
            others = [x.award_cny for x in other_ctrs if x.award_cny is not None]
            if others and within_rel(uc.award_cny, sum(others, ZERO), Decimal("0.005")):
                umbrella.add(uc.fact_id)
        return umbrella

    def _partition_disjoint_l1_packages(self, ctx: LedgerReductionContext) -> None:
        amend_words = ctx.helpers["AMEND_WORDS"]
        basis_sort_key = ctx.helpers["basis_sort_key"]
        target_atoms = [k for k in list(ctx.basis) if k == "L1" or k.startswith("D:")]
        for atom_k in target_atoms:
            atom_fs = frozenset({atom_k})
            cand_aws = [
                c for c in ctx.raw_cells
                if c.stage == "award" and not c.is_ending and c.coverage == atom_fs
                and (c.lot_ref.is_unindexed or len(c.lot_ref.ordinals) >= 2)
                and c.winner_keys and c.lead_key and not c.is_rebid
                and not any(w in (c.title or "") for w in amend_words)
            ]
            if len(cand_aws) < 2:
                continue
            by_wkset: dict[frozenset[str], Any] = {}
            for c in sorted(cand_aws, key=lambda x: (cell_timestamp(x), -x.source_tier, x.fact_id)):
                by_wkset[c.winner_keys] = c
            uniq_aws = list(by_wkset.values())
            if len(uniq_aws) < 2 or not self._are_packages_safely_disjoint(ctx, uniq_aws, atom_fs, amend_words):
                continue
            ordered_uniq = sorted(uniq_aws, key=lambda x: (cell_timestamp(x), x.fact_id))
            pref_tag = "L1" if atom_k == "L1" else f"D{target_atoms.index(atom_k) + 1}"
            new_akeys: list[str] = []
            for pkg_idx, c in enumerate(ordered_uniq, start=1):
                ak = f"P:{pref_tag}:{pkg_idx}"
                c.coverage = frozenset({ak})
                new_akeys.append(ak)
            new_akeys_fs = frozenset(new_akeys)
            for c in ctx.raw_cells:
                if c.coverage == atom_fs and c not in uniq_aws:
                    c.coverage = new_akeys_fs
            ctx.basis = sorted(set([x for x in ctx.basis if x != atom_k] + new_akeys), key=basis_sort_key)

    def _are_packages_safely_disjoint(
        self,
        ctx: LedgerReductionContext,
        uniq_aws: Sequence[Any],
        l1_fs: frozenset[str],
        amend_words: Sequence[str],
    ) -> bool:
        seen_wks: set[str] = set()
        for c in uniq_aws:
            if seen_wks & c.winner_keys:
                return False
            seen_wks.update(c.winner_keys)
        for ia, ca in enumerate(uniq_aws):
            an = (ca.lead_key or "").removeprefix("name:")
            at = _PUNCT_SPACE_RE.sub("", to_halfwidth(ca.title or "")).lower()
            for cb in uniq_aws[ia + 1:]:
                bn = (cb.lead_key or "").removeprefix("name:")
                bt = _PUNCT_SPACE_RE.sub("", to_halfwidth(cb.title or "")).lower()
                same_amt_05 = (
                    ca.award_cny is not None and cb.award_cny is not None
                    and within_rel(ca.award_cny, cb.award_cny, Decimal("0.005"))
                )
                if same_amt_05 and an and bn and (an.startswith(bn) or bn.startswith(an)):
                    return False
                if (
                    len(at) >= 10 and at == bt
                    and abs(cell_timestamp(ca) - cell_timestamp(cb)) >= 86400
                    and ca.award_cny is not None and cb.award_cny is not None
                    and within_rel(ca.award_cny, cb.award_cny, Decimal("0.05"))
                ):
                    return False
        min_ts = min(cell_timestamp(x) for x in uniq_aws)
        max_ts = max(cell_timestamp(x) for x in uniq_aws)
        has_intervening = any(
            (c.is_ending or c.notice_type == "amendment" or c.is_rebid)
            and c.pub_dt is not None and min_ts < c.pub_dt.timestamp() < max_ts
            for c in ctx.raw_cells
        )
        if has_intervening:
            return False
        aw_sum = sum((x.award_cny for x in uniq_aws if x.award_cny is not None), ZERO)
        ref_vals = (
            [nb[0] for nb in ctx.notice_level_budgets]
            + [nmp[0] for nmp in ctx.notice_level_max_prices]
            + [c.budget_cny for c in ctx.raw_cells if c.budget_cny is not None and c.budget_cny > ZERO]
            + [c.max_price_cny for c in ctx.raw_cells if c.max_price_cny is not None and c.max_price_cny > ZERO]
        )
        if ref_vals and aw_sum > max(ref_vals) * Decimal("1.05"):
            return False
        return not any(
            c.stage == "award" and not c.is_ending and c.coverage == l1_fs
            and (c.is_rebid or any(w in (c.title or "") for w in amend_words))
            for c in ctx.raw_cells
        )

    def _remap_round2_partial_lots(self, ctx: LedgerReductionContext) -> None:
        l1_fs = frozenset({"L1"})
        r1_l1_aw = [
            c for c in ctx.raw_cells
            if not c.is_rebid and not c.is_ending and c.coverage == l1_fs and c.stage in ("award", "contract")
            and ((c.award_cny is not None and c.award_cny > ZERO) or bool(c.winners))
        ]
        if not r1_l1_aw or any(c.is_ending and not c.is_rebid and c.coverage == l1_fs for c in ctx.raw_cells):
            return
        r1_max_ts = max(cell_timestamp(c) for c in r1_l1_aw)
        r1_wins = set().union(*(c.winner_keys for c in r1_l1_aw))
        r1_names = {_PUNCT_SPACE_RE.sub("", to_halfwidth(c.lot_ref.raw_name or "")).lower() for c in r1_l1_aw if c.lot_ref.raw_name}
        for r2 in ctx.raw_cells:
            if not (r2.is_rebid and not r2.is_ending and r2.coverage == l1_fs and r2.stage in ("award", "contract", "tender") and cell_timestamp(r2) >= r1_max_ts):
                continue
            disjoint_w = bool(r1_wins and r2.winner_keys and r1_wins.isdisjoint(r2.winner_keys))
            r2_nm = _PUNCT_SPACE_RE.sub("", to_halfwidth(r2.lot_ref.raw_name or "")).lower()
            distinct_nm = bool(r1_names and r2_nm and all(dice_3gram(r2_nm, rn) < 0.70 for rn in r1_names))
            if not (disjoint_w or distinct_nm):
                continue
            failed_sibs = self._find_failed_or_open_sibling_lots(ctx)
            if failed_sibs:
                r2.coverage = frozenset({failed_sibs[0]})
            elif distinct_nm:
                r2.coverage = frozenset({"R2:L1"})
                if "R2:L1" not in ctx.basis:
                    ctx.basis.append("R2:L1")

    def _find_failed_or_open_sibling_lots(self, ctx: LedgerReductionContext) -> list[str]:
        failed_first: list[str] = []
        open_next: list[str] = []
        for lk in ctx.basis:
            if lk == "L1":
                continue
            lk_fs = frozenset({lk})
            has_end = any(c.is_ending and c.coverage == lk_fs for c in ctx.raw_cells)
            has_aw = any(
                not c.is_ending and c.coverage == lk_fs and c.stage in ("award", "contract")
                and ((c.award_cny is not None and c.award_cny > ZERO) or bool(c.winners))
                for c in ctx.raw_cells
            )
            if has_end and not has_aw:
                failed_first.append(lk)
            elif not has_aw:
                open_next.append(lk)
        return failed_first + open_next


class LotLifecycleEvaluationPhase:
    """Rule-table driven per-atomic-lot lifecycle status & active award cell evaluation."""

    _LOT_STATUS_RULES: tuple[tuple[str, Callable[[list[Any], list[Any], float, float], bool]], ...] = (
        ("contracted", lambda live, _end, _lt, _et: any(c.stage == "contract" for c in live)),
        ("awarded", lambda live, _end, _lt, _et: any(c.stage == "award" and not c.is_ending and not c.is_shortlist for c in live)),
        ("shortlisted", lambda live, _end, _lt, _et: any(c.stage == "award" and not c.is_ending and c.is_shortlist for c in live)),
        (
            "failed",
            lambda _live, end, lt, et: bool(end)
            and et >= lt
            and any(
                c.notice_type == "failure" or c.ending_type in ("failed_bid", "abandoned", "failed", "voided")
                for c in end
            ),
        ),
        ("terminated", lambda _live, end, lt, et: bool(end) and et >= lt),
        ("candidate_published", lambda live, _end, _lt, _et: any(c.stage == "candidate" for c in live)),
        ("amended", lambda live, _end, _lt, _et: any(c.notice_type in ("amendment", "clarification") for c in live)),
    )

    def execute(self, ctx: LedgerReductionContext) -> None:
        full_basis_fs = frozenset(ctx.basis)
        whole_ends = [c for c in ctx.raw_cells if c.is_ending and c.coverage == full_basis_fs and c.lot_ref.is_unindexed]
        latest_whole_end_ts = max((cell_timestamp(c) for c in whole_ends), default=None)
        latest_whole_end_r1 = any(c.is_first_round for c in whole_ends if cell_timestamp(c) == latest_whole_end_ts)

        def _is_superseded_by_ending(c: Any) -> bool:
            if c.is_ending:
                return False
            c_ts = cell_timestamp(c)
            for e in ctx.raw_cells:
                if not e.is_ending or e in whole_ends or not c.coverage.issubset(e.coverage):
                    continue
                e_ts = cell_timestamp(e)
                if e_ts > c_ts and not (c.is_rebid and e.is_first_round):
                    return True
                if e_ts == c_ts and c.stage not in ("award", "contract") and not (c.is_rebid and e.is_first_round):
                    return True
            if latest_whole_end_ts is not None:
                if latest_whole_end_ts > c_ts:
                    return True
                if latest_whole_end_ts == c_ts and c.stage not in ("award", "contract") and not (c.is_rebid and latest_whole_end_r1):
                    return True
            return False

        reopen_ts_by_lk: dict[str, float] = {}
        for lk in ctx.basis:
            lk_cells = [c for c in ctx.raw_cells if lk in c.coverage]
            live_cells = [c for c in lk_cells if not c.is_ending and not _is_superseded_by_ending(c)]
            reopen_ts = self._lot_post_award_rebid_ts(lk, live_cells, len(ctx.basis))
            if reopen_ts is not None:
                reopen_ts_by_lk[lk] = reopen_ts
                ctx.reopened_lot_keys.add(lk)
                live_cells = [
                    c for c in live_cells
                    if not (c.stage in ("award", "contract", "candidate") and cell_timestamp(c) < reopen_ts)
                ]
            end_cells = [c for c in lk_cells if c.is_ending] + [c for c in whole_ends if c not in lk_cells]
            max_live_ts = max((cell_timestamp(c) for c in live_cells), default=-1.0)
            max_end_ts = max((cell_timestamp(c) for c in end_cells), default=-1.0)
            ctx.lot_statuses[lk] = self._resolve_single_lot_status(live_cells, end_cells, max_live_ts, max_end_ts)

        ctx.active_cells_for_award = [
            c for c in ctx.raw_cells
            if not c.is_ending
            and not _is_superseded_by_ending(c)
            and not (
                c.stage in ("award", "contract", "candidate")
                and bool(c.coverage)
                and all(lk in reopen_ts_by_lk and cell_timestamp(c) < reopen_ts_by_lk[lk] for lk in c.coverage)
            )
        ]

    @staticmethod
    def _lot_post_award_rebid_ts(lk: str, live_cells: Sequence[Any], total_basis: int) -> float | None:
        aw_ts_vals = [cell_timestamp(c) for c in live_cells if c.stage in ("award", "contract") and cell_timestamp(c) > 0]
        if not aw_ts_vals:
            return None
        max_aw_ts = max(aw_ts_vals)
        rebid_ts_vals = [
            cell_timestamp(c)
            for c in live_cells
            if c.stage == "tender"
            and c.is_rebid
            and cell_timestamp(c) > max_aw_ts
            and (total_basis == 1 or c.coverage == frozenset({lk}))
        ]
        if not rebid_ts_vals:
            return None
        t_reopen = max(rebid_ts_vals)
        if any(c.stage in ("award", "contract") and cell_timestamp(c) >= t_reopen for c in live_cells):
            return None
        return t_reopen

    def _resolve_single_lot_status(
        self,
        live_cells: list[Any],
        end_cells: list[Any],
        max_live_ts: float,
        max_end_ts: float,
    ) -> str:
        for status_name, predicate in self._LOT_STATUS_RULES:
            if predicate(live_cells, end_cells, max_live_ts, max_end_ts):
                return status_name
        return "announced"


class DisjointMoneyCoverPhase:
    """Compute disjoint set covers for budget, max_price, and award/contract shares."""

    def execute(self, ctx: LedgerReductionContext) -> None:
        fid_cells_map = self._backfill_single_unpriced_lot_ceilings(ctx)
        self._resolve_budget_and_max_price_covers(ctx, fid_cells_map)
        self._resolve_award_and_contract_cover(ctx)

    def _backfill_single_unpriced_lot_ceilings(self, ctx: LedgerReductionContext) -> dict[str, list[Any]]:
        fid_cells_map: dict[str, list[Any]] = defaultdict(list)
        for c in ctx.raw_cells:
            if not c.is_ending:
                fid_cells_map[c.fact_id].append(c)
        for nb_val, nb_fid, _sp, _ts in ctx.notice_level_budgets:
            fc = fid_cells_map.get(nb_fid, [])
            if len(fc) >= 2:
                priced = [c for c in fc if c.budget_cny is not None and c.budget_cny > ZERO]
                unpriced = [c for c in fc if c.budget_cny is None]
                if len(unpriced) == 1 and priced:
                    sp = sum((c.budget_cny or ZERO for c in priced), ZERO)
                    if nb_val <= sp * Decimal("1.05") and not any(within_rel(nb_val, c.budget_cny or ZERO, Decimal("0.02")) for c in priced):
                        unpriced[0].budget_cny = nb_val
                        unpriced[0].is_explicit_lot_budget = True
        for nmp_val, nmp_fid, _sp, _ts in ctx.notice_level_max_prices:
            fc = fid_cells_map.get(nmp_fid, [])
            if len(fc) >= 2:
                priced = [c for c in fc if c.max_price_cny is not None and c.max_price_cny > ZERO]
                unpriced = [c for c in fc if c.max_price_cny is None]
                if len(unpriced) == 1 and priced:
                    sp = sum((c.max_price_cny or ZERO for c in priced), ZERO)
                    if nmp_val <= sp * Decimal("1.05") and not any(within_rel(nmp_val, c.max_price_cny or ZERO, Decimal("0.02")) for c in priced):
                        unpriced[0].max_price_cny = nmp_val
                        unpriced[0].is_explicit_lot_max_price = True
        return fid_cells_map

    def _resolve_budget_and_max_price_covers(
        self,
        ctx: LedgerReductionContext,
        fid_cells_map: Mapping[str, list[Any]],
    ) -> None:
        disjoint_cover = ctx.helpers["disjoint_max_refinement_cover"]
        full_basis_fs = frozenset(ctx.basis)
        fid_cov_union: dict[str, set[str]] = defaultdict(set)
        fid_exp_b_sum: dict[str, Decimal] = defaultdict(lambda: ZERO)
        fid_exp_mp_sum: dict[str, Decimal] = defaultdict(lambda: ZERO)
        atomic_exp_b: dict[str, Decimal] = {}
        atomic_exp_mp: dict[str, Decimal] = {}
        for c in ctx.raw_cells:
            if c.is_ending:
                continue
            fid_cov_union[c.fact_id].update(c.coverage)
            if c.is_explicit_lot_budget and c.budget_cny is not None:
                fid_exp_b_sum[c.fact_id] += c.budget_cny
                if len(c.coverage) == 1:
                    lk_a = next(iter(c.coverage))
                    atomic_exp_b[lk_a] = max(atomic_exp_b.get(lk_a, ZERO), c.budget_cny)
            if c.is_explicit_lot_max_price and c.max_price_cny is not None:
                fid_exp_mp_sum[c.fact_id] += c.max_price_cny
                if len(c.coverage) == 1:
                    lk_a = next(iter(c.coverage))
                    atomic_exp_mp[lk_a] = max(atomic_exp_mp.get(lk_a, ZERO), c.max_price_cny)
        atomic_b_total = sum(atomic_exp_b.values(), ZERO)
        atomic_mp_total = sum(atomic_exp_mp.values(), ZERO)
        single_lot_vals = list(atomic_exp_b.values()) + list(atomic_exp_mp.values())

        b_items = self._build_ceiling_cover_candidates(
            ctx, attr="budget_cny", exp_attr="is_explicit_lot_budget",
            notice_items=ctx.notice_level_budgets, fid_cells_map=fid_cells_map,
            fid_cov_union=fid_cov_union, fid_exp_sum=fid_exp_b_sum,
            atomic_total=atomic_b_total, full_basis_fs=full_basis_fs,
            ref_budget_total=None, single_lot_vals=(),
        )
        budget_total, b_cover = disjoint_cover(b_items)
        if len(ctx.basis) == 1 and budget_total is not None and ctx.notice_level_budgets:
            ref_mp = max((x[0] for x in ctx.notice_level_max_prices), default=None)
            if ref_mp is not None and budget_total < ref_mp * Decimal("0.7"):
                full_b_match = [x[0] for x in ctx.notice_level_budgets if within_rel(x[0], ref_mp, Decimal("0.05"))]
                if full_b_match:
                    budget_total = max(full_b_match)
                    b_cover = [(full_basis_fs, budget_total, ctx.notice_level_budgets[0][1])]
        ctx.budget_total, ctx.budget_cover = budget_total, b_cover

        mp_items = self._build_ceiling_cover_candidates(
            ctx, attr="max_price_cny", exp_attr="is_explicit_lot_max_price",
            notice_items=ctx.notice_level_max_prices, fid_cells_map=fid_cells_map,
            fid_cov_union=fid_cov_union, fid_exp_sum=fid_exp_mp_sum,
            atomic_total=atomic_mp_total, full_basis_fs=full_basis_fs,
            ref_budget_total=budget_total, single_lot_vals=single_lot_vals,
        )
        ctx.max_price_total, ctx.max_price_cover = disjoint_cover(mp_items)

    def _build_ceiling_cover_candidates(
        self,
        ctx: LedgerReductionContext,
        *,
        attr: str,
        exp_attr: str,
        notice_items: Sequence[tuple[Decimal, str, int, float]],
        fid_cells_map: Mapping[str, list[Any]],
        fid_cov_union: Mapping[str, set[str]],
        fid_exp_sum: Mapping[str, Decimal],
        atomic_total: Decimal,
        full_basis_fs: frozenset[str],
        ref_budget_total: Decimal | None,
        single_lot_vals: Sequence[Decimal],
    ) -> list[tuple[frozenset[str], Decimal, tuple, str]]:
        items: list[tuple[frozenset[str], Decimal, tuple, str]] = []
        for c in ctx.raw_cells:
            val = getattr(c, attr)
            if val is None or not c.coverage or c.is_ending:
                continue
            if (
                ref_budget_total is not None and len(ctx.basis) >= 2 and c.coverage == full_basis_fs
                and val < ref_budget_total * Decimal("0.65")
                and any(within_rel(val, sv, Decimal("0.05")) for sv in single_lot_vals)
            ):
                continue
            st_prio = 3 if c.notice_type == "amendment" else (2 if c.stage == "tender" else 1)
            items.append((c.coverage, val, (st_prio, 1 if getattr(c, exp_attr) else 0, -c.source_tier, cell_timestamp(c)), c.fact_id))
        for n_val, n_fid, n_sp, n_ts in notice_items:
            fc = fid_cells_map.get(n_fid, [])
            m_lots = len(fc)
            p_lots = sum(1 for c in fc if getattr(c, exp_attr) and getattr(c, attr) is not None and getattr(c, attr) > ZERO)
            s_p = fid_exp_sum.get(n_fid, ZERO)
            u_cov = frozenset(fid_cov_union.get(n_fid, set()))
            if m_lots >= 2 and 0 < p_lots < m_lots and n_val > s_p * Decimal("1.05") and u_cov:
                items.append((u_cov, n_val, (n_sp // 10, 2, n_sp % 10, n_ts), n_fid))
                continue
            if u_cov != full_basis_fs:
                continue
            if m_lots >= 2 and p_lots == m_lots and s_p > ZERO and n_val < s_p * Decimal("0.98"):
                continue
            if len(ctx.basis) >= 2 and atomic_total > ZERO and n_val < atomic_total * Decimal("0.95"):
                continue
            if ref_budget_total is not None and n_val < ref_budget_total * Decimal("0.65") and any(within_rel(n_val, sv, Decimal("0.05")) for sv in single_lot_vals):
                continue
            items.append((full_basis_fs, n_val, (n_sp // 10, 0, n_sp % 10, n_ts), n_fid))
        return items

    def _resolve_award_and_contract_cover(self, ctx: LedgerReductionContext) -> None:
        disjoint_cover = ctx.helpers["disjoint_max_refinement_cover"]
        suppressed_partial_ctr_fids, partial_multi_win_covs = self._evaluate_partial_and_annual_contracts(ctx)

        aw_items: list[tuple[frozenset[str], Decimal, tuple, str]] = []
        for c in ctx.active_cells_for_award:
            if c.stage not in ("award", "contract") or c.award_cny is None or not c.coverage:
                continue
            if (c.coverage, c.fact_id) in suppressed_partial_ctr_fids:
                continue
            st_prio = 3 if (c.stage == "contract" and c.winners) else (2 if c.stage == "award" else 1)
            aw_items.append((c.coverage, c.award_cny, (st_prio, 1 if c.winners else 0, -c.source_tier, cell_timestamp(c)), c.fact_id))
        award_total, aw_cover = disjoint_cover(aw_items)

        active_winner_lines, award_total, aw_cover = self._emit_deduped_winner_lines(
            ctx, award_total, aw_cover, partial_multi_win_covs
        )
        ctx.active_winner_lines, ctx.award_total, ctx.award_cover = self._enforce_intra_lot_conservation(
            active_winner_lines, award_total, aw_cover
        )

    def _evaluate_partial_and_annual_contracts(
        self,
        ctx: LedgerReductionContext,
    ) -> tuple[set[tuple[frozenset[str], str]], dict[frozenset[str], tuple[Decimal, list[Any], str]]]:
        aw_by_cov: dict[frozenset[str], list[Any]] = defaultdict(list)
        ct_by_cov: dict[frozenset[str], list[Any]] = defaultdict(list)
        for c in ctx.active_cells_for_award:
            if c.coverage and c.stage == "award":
                aw_by_cov[c.coverage].append(c)
            elif c.coverage and c.stage == "contract":
                ct_by_cov[c.coverage].append(c)

        suppressed: set[tuple[frozenset[str], str]] = set()
        partial_multi: dict[frozenset[str], tuple[Decimal, list[Any], str]] = {}
        all_ctr_wks: set[str] = set()
        ctr_amt_by_wk: dict[str, Decimal] = {}
        for c_cells in ct_by_cov.values():
            for cc in c_cells:
                all_ctr_wks.update(cc.winner_keys)
                if cc.award_cny is not None and cc.award_cny > ZERO and len(cc.winner_keys) == 1:
                    wk_only = next(iter(cc.winner_keys))
                    ctr_amt_by_wk[wk_only] = max(ctr_amt_by_wk.get(wk_only, ZERO), cc.award_cny)

        for cov, c_list in ct_by_cov.items():
            a_list = aw_by_cov.get(cov)
            if not a_list:
                continue
            best_aw = max(a_list, key=lambda x: (1 if x.award_cny is not None else 0, 1 if x.winners else 0, -x.source_tier, cell_timestamp(x)))
            a_aw = best_aw.award_cny
            if a_aw is None or a_aw <= ZERO:
                continue
            s_ctr = self._sum_distinct_contracts(ctx, c_list)
            if s_ctr <= ZERO or s_ctr >= a_aw * Decimal("0.95"):
                continue
            w_aw = best_aw.winner_keys
            w_ctr = set().union(*(x.winner_keys for x in c_list))
            if w_aw and w_aw.issubset(all_ctr_wks):
                suppressed.update((cov, cc.fact_id) for cc in c_list)
                ctx.suppressed_umbrella_fids.update(cc.fact_id for cc in c_list)
                continue
            if w_aw and w_ctr and w_ctr.issubset(w_aw) and len(w_ctr) < len(w_aw):
                w_ctr_aw_share = sum(
                    (wl.pro_rata_amount_cny or ZERO for wl in best_aw.winners if wl.winner_key in w_ctr),
                    ZERO,
                )
                if w_ctr_aw_share > ZERO and s_ctr < w_ctr_aw_share * Decimal("0.95"):
                    suppressed.update((cov, cc.fact_id) for cc in c_list)
                    ctx.suppressed_umbrella_fids.update(cc.fact_id for cc in c_list)
                    continue
                missing_wls = [wl for wl in best_aw.winners if wl.winner_key not in all_ctr_wks]
                sibling_sum = sum((ctr_amt_by_wk.get(wk, ZERO) for wk in (w_aw - w_ctr) if wk in all_ctr_wks), ZERO)
                rem_amt = (a_aw - s_ctr - sibling_sum).quantize(ONE_CENT)
                if missing_wls and rem_amt >= max(Decimal("100"), a_aw * Decimal("0.005")) and all(wl.is_lead and wl.consortium_size == 1 for wl in missing_wls):
                    partial_multi[cov] = (rem_amt, missing_wls, best_aw.fact_id)
                    continue
            suppressed.update((cov, cc.fact_id) for cc in c_list)
            ctx.suppressed_umbrella_fids.update(cc.fact_id for cc in c_list)

        for cov, c_list in ct_by_cov.items():
            for ac in aw_by_cov.get(cov, ()):
                if ac.fact_id in ctx.aw_annual_fids and ac.award_cny is not None and ac.award_cny > ZERO:
                    for cc in c_list:
                        td_days, _ = ctx.ctr_meta_by_fid.get(cc.fact_id, (None, False))
                        if cc.award_cny is not None and cc.award_cny >= ac.award_cny * Decimal("1.80") and (td_days is None or td_days >= 500):
                            suppressed.discard((cov, cc.fact_id))
        self._reconcile_cross_scope_umbrella_sub_contracts(ctx, suppressed)
        return suppressed, partial_multi

    def _reconcile_cross_scope_umbrella_sub_contracts(
        self,
        ctx: LedgerReductionContext,
        suppressed: set[tuple[frozenset[str], str]],
    ) -> None:
        def _is_residual_cov(cov: frozenset[str]) -> bool:
            return bool(cov) and any(k.startswith(("D:", "K:D:", "K:L1:D:")) for k in cov)

        def _is_umbrella_cov(cov: frozenset[str]) -> bool:
            return bool(cov) and all(k == "L1" or k.startswith(("D:", "K:D:", "K:L1:D:")) for k in cov)

        aw_by_wk: dict[str, list[tuple[Any, Decimal]]] = defaultdict(list)
        ct_by_wk: dict[str, list[Any]] = defaultdict(list)
        for c in ctx.active_cells_for_award:
            if not c.coverage or (c.coverage, c.fact_id) in suppressed:
                continue
            if c.stage == "award" and _is_umbrella_cov(c.coverage):
                for wl in c.winners:
                    sh = wl.pro_rata_amount_cny or c.award_cny
                    if wl.winner_key and sh is not None and sh > ZERO:
                        aw_by_wk[wl.winner_key].append((c, sh))
            elif c.stage == "contract" and _is_residual_cov(c.coverage) and c.award_cny is not None and c.award_cny > ZERO:
                for wk in c.winner_keys:
                    ct_by_wk[wk].append(c)

        for wk, c_cells in ct_by_wk.items():
            a_entries = aw_by_wk.get(wk)
            if not a_entries:
                continue
            aw_covs = {ac.coverage for ac, _ in a_entries}
            cross_ctrs = [cc for cc in c_cells if cc.coverage not in aw_covs]
            if not cross_ctrs:
                continue
            a_sum = sum((sh for _, sh in a_entries), ZERO)
            c_sum = self._sum_distinct_contracts(ctx, cross_ctrs)
            if ZERO < c_sum < a_sum * Decimal("0.95"):
                for cc in cross_ctrs:
                    suppressed.add((cc.coverage, cc.fact_id))
                    ctx.suppressed_umbrella_fids.add(cc.fact_id)
            elif a_sum * Decimal("0.95") <= c_sum <= a_sum * Decimal("1.05"):
                for ac, _ in a_entries:
                    if len(ac.winner_keys) <= 1:
                        suppressed.add((ac.coverage, ac.fact_id))

    def _sum_distinct_contracts(self, ctx: LedgerReductionContext, c_list: Sequence[Any]) -> Decimal:
        priced_c = [x for x in c_list if x.award_cny is not None and x.award_cny > ZERO]
        if len(priced_c) == 1:
            return priced_c[0].award_cny or ZERO
        uniq: dict[str, Decimal] = {}
        for cc in priced_c:
            sig = ctx.ctr_code_by_fid.get(cc.fact_id) or cc.lead_key or cc.fact_id
            uniq[sig] = max(uniq.get(sig, ZERO), cc.award_cny or ZERO)
        return sum(uniq.values(), ZERO)

    def _is_installment_contract(
        self,
        ctx: LedgerReductionContext,
        a_aw: Decimal,
        s_ctr: Decimal,
        w_aw: frozenset[str],
        w_ctr: set[str],
        c_list: Sequence[Any],
    ) -> bool:
        priced_c = [x for x in c_list if x.award_cny is not None and x.award_cny > ZERO]
        if not (len(w_aw) == 1 and len(c_list) == 1 and len(priced_c) == 1 and w_ctr == w_aw):
            return False
        c0 = priced_c[0]
        td_days, is_ann_ctr = ctx.ctr_meta_by_fid.get(c0.fact_id, (None, False))
        ratio = float(a_aw / s_ctr) if s_ctr > ZERO else 0.0
        near_int_mult = any(abs(ratio - n) <= n * 0.05 for n in range(2, 11))
        return bool(is_ann_ctr or (td_days is not None and td_days <= 400) or near_int_mult or s_ctr <= a_aw * Decimal("0.55"))

    def _emit_deduped_winner_lines(
        self,
        ctx: LedgerReductionContext,
        award_total: Decimal | None,
        aw_cover: list[tuple[frozenset[str], Decimal, str]],
        partial_multi_win_covs: Mapping[frozenset[str], tuple[Decimal, list[Any], str]],
    ) -> tuple[list[dict[str, Any]], Decimal | None, list[tuple[frozenset[str], Decimal, str]]]:
        split_dec = ctx.helpers["split_dec"]
        covered_award_atoms: set[str] = set().union(*(cov for cov, _, _ in aw_cover)) if aw_cover else set()
        aw_cover_map = {(cov, fid) for cov, _, fid in aw_cover}
        seen_active_cov_winners: set[tuple[frozenset[str], str]] = set()
        seen_ctr_pairs: set[tuple[str, str]] = set()
        seen_aw_pairs: set[tuple[str, str]] = set()
        seen_ctr_nums: list[tuple[str, Decimal]] = []
        seen_aw_nums: list[tuple[str, str, Decimal]] = []
        suppressed_aw_covs: set[tuple[frozenset[str], str]] = set()
        active_winner_lines: list[dict[str, Any]] = []

        cell_order = sorted(
            [
                c for c in ctx.active_cells_for_award
                if c.stage in ("award", "contract") and c.winners and c.award_cny is not None and (c.coverage, c.fact_id) in aw_cover_map
            ],
            key=lambda x: (-x.stage_rank, x.source_tier, x.fact_id),
        )
        for c in cell_order:
            if c.stage == "award" and self._matches_seen_contract(c, seen_ctr_nums):
                suppressed_aw_covs.add((c.coverage, c.fact_id))
                continue
            if self._try_suppress_duplicate_consortium_cell(c, seen_ctr_pairs, seen_aw_pairs, seen_ctr_nums, seen_aw_nums):
                suppressed_aw_covs.add((c.coverage, c.fact_id))
                continue
            is_cons_cell = len(c.winners) >= 2 and any(w.consortium_size >= 2 for w in c.winners)
            for wl in c.winners:
                k = (c.coverage, wl.winner_key)
                if k in seen_active_cov_winners:
                    continue
                if not is_cons_cell and self._record_or_suppress_solo_winner(
                    c, wl, seen_ctr_pairs, seen_aw_pairs, seen_ctr_nums, seen_aw_nums, suppressed_aw_covs
                ):
                    continue
                seen_active_cov_winners.add(k)
                active_winner_lines.append(self._serialize_winner_line(c.fact_id, c.coverage, c.stage, wl))

        if suppressed_aw_covs:
            surviving_sums = self._sum_surviving_winner_shares(active_winner_lines)
            aw_cover = [
                (
                    cov,
                    surviving_sums[(cov, fid)]
                    if (cov, fid) in suppressed_aw_covs and surviving_sums.get((cov, fid), ZERO) > ZERO
                    else amt,
                    fid,
                )
                for cov, amt, fid in aw_cover
                if (cov, fid) in surviving_sums or (cov, fid) not in suppressed_aw_covs
            ]
            award_total = sum((amt for _, amt, _ in aw_cover), ZERO).quantize(ONE_CENT) if aw_cover else None

        if partial_multi_win_covs:
            award_total, aw_cover = self._append_partial_residuals(
                active_winner_lines, award_total, aw_cover, partial_multi_win_covs,
                seen_active_cov_winners, seen_ctr_pairs, seen_aw_pairs, split_dec,
            )

        for c in sorted(ctx.active_cells_for_award, key=lambda x: (-x.stage_rank, x.source_tier, x.fact_id)):
            if c.stage in ("award", "contract") and c.winners and c.award_cny is None and c.coverage.isdisjoint(covered_award_atoms):
                for wl in c.winners:
                    k = (c.coverage, wl.winner_key)
                    if k not in seen_active_cov_winners:
                        seen_active_cov_winners.add(k)
                        active_winner_lines.append(self._serialize_winner_line(c.fact_id, c.coverage, c.stage, wl, unpriced=True))
                covered_award_atoms.update(c.coverage)
        return active_winner_lines, award_total, aw_cover

    def _matches_seen_contract(self, award_cell: Any, seen_ctr_nums: Sequence[tuple[str, Decimal]]) -> bool:
        if not seen_ctr_nums:
            return False
        for wl in award_cell.winners:
            for wa_cand in (wl.full_lot_award_cny, wl.pro_rata_amount_cny):
                if wa_cand is not None and wa_cand > ZERO:
                    if any(cwk == wl.winner_key and within_rel(wa_cand, camt, Decimal("0.005")) for cwk, camt in seen_ctr_nums):
                        return True
        return False

    def _sum_surviving_winner_shares(
        self,
        active_winner_lines: Sequence[Mapping[str, Any]],
    ) -> dict[tuple[frozenset[str], str], Decimal]:
        sums: dict[tuple[frozenset[str], str], Decimal] = {}
        for wl in active_winner_lines:
            key = (frozenset(str(wl["lk"]).split("+")), str(wl["fid"]))
            pr_d = parse_money_decimal(wl.get("pr"))
            sums[key] = (sums.get(key, ZERO) + (pr_d if pr_d is not None and pr_d > ZERO else ZERO)).quantize(ONE_CENT)
        return sums

    def _try_suppress_duplicate_consortium_cell(
        self,
        c: Any,
        seen_ctr_pairs: set[tuple[str, str]],
        seen_aw_pairs: set[tuple[str, str]],
        seen_ctr_nums: list[tuple[str, Decimal]],
        seen_aw_nums: list[tuple[str, str, Decimal]],
    ) -> bool:
        if not (len(c.winners) >= 2 and any(w.consortium_size >= 2 for w in c.winners)):
            return False
        ckey = "cons:" + "+".join(sorted(w.winner_key for w in c.winners if w.winner_key))
        camt = c.award_cny
        if camt is None or camt <= ZERO:
            return False
        pair = (ckey, str(camt))
        near_aw = c.stage == "award" and any(
            pfid != c.fact_id and pk == ckey and within_rel(camt, pamt, Decimal("0.005"))
            for pfid, pk, pamt in seen_aw_nums
        )
        if c.stage == "award" and (pair in seen_ctr_pairs or pair in seen_aw_pairs or near_aw):
            return True
        if c.stage == "contract" and pair in seen_ctr_pairs:
            return True
        if c.stage == "award":
            seen_aw_pairs.add(pair)
            seen_aw_nums.append((c.fact_id, ckey, camt))
        else:
            seen_ctr_pairs.add(pair)
            for wl in c.winners:
                if wl.is_lead and wl.winner_key:
                    seen_ctr_nums.append((wl.winner_key, camt))
        return False

    def _record_or_suppress_solo_winner(
        self,
        c: Any,
        wl: Any,
        seen_ctr_pairs: set[tuple[str, str]],
        seen_aw_pairs: set[tuple[str, str]],
        seen_ctr_nums: list[tuple[str, Decimal]],
        seen_aw_nums: list[tuple[str, str, Decimal]],
        suppressed_aw_covs: set[tuple[frozenset[str], str]],
    ) -> bool:
        wa_amt = wl.full_lot_award_cny if (wl.consortium_size >= 2 and wl.full_lot_award_cny is not None) else wl.pro_rata_amount_cny
        if wa_amt is None:
            return False
        wa_key = (wl.winner_key, str(wa_amt))
        near_aw = (
            c.stage == "award"
            and wa_amt > ZERO
            and any(pfid != c.fact_id and pk == wl.winner_key and within_rel(wa_amt, pamt, Decimal("0.005")) for pfid, pk, pamt in seen_aw_nums)
        )
        if c.stage == "award" and (wa_key in seen_ctr_pairs or wa_key in seen_aw_pairs or near_aw):
            suppressed_aw_covs.add((c.coverage, c.fact_id))
            return True
        if c.stage == "contract" and wa_key in seen_ctr_pairs:
            suppressed_aw_covs.add((c.coverage, c.fact_id))
            return True
        if c.stage == "award":
            seen_aw_pairs.add(wa_key)
            if wa_amt > ZERO:
                seen_aw_nums.append((c.fact_id, wl.winner_key, wa_amt))
        else:
            seen_ctr_pairs.add(wa_key)
            if wa_amt > ZERO:
                seen_ctr_nums.append((wl.winner_key, wa_amt))
        return False

    def _serialize_winner_line(
        self,
        fid: str,
        cov: frozenset[str],
        stage: str,
        wl: Any,
        *,
        unpriced: bool = False,
    ) -> dict[str, Any]:
        return {
            "fid": fid,
            "lk": "+".join(sorted(cov)),
            "stage": stage,
            "wk": wl.winner_key,
            "wn": wl.winner_name,
            "uscc": wl.uscc,
            "lead": wl.is_lead,
            "csz": wl.consortium_size,
            "fl": None if unpriced else (str(wl.full_lot_award_cny) if wl.full_lot_award_cny is not None else None),
            "pr": None if unpriced else (str(wl.pro_rata_amount_cny) if wl.pro_rata_amount_cny is not None else None),
            "am": wl.allocation_method,
        }

    def _append_partial_residuals(
        self,
        active_winner_lines: list[dict[str, Any]],
        award_total: Decimal | None,
        aw_cover: list[tuple[frozenset[str], Decimal, str]],
        partial_multi_win_covs: Mapping[frozenset[str], tuple[Decimal, list[Any], str]],
        seen_active_cov_winners: set[tuple[frozenset[str], str]],
        seen_ctr_pairs: set[tuple[str, str]],
        seen_aw_pairs: set[tuple[str, str]],
        split_dec: Callable[[Decimal, int], list[Decimal]],
    ) -> tuple[Decimal | None, list[tuple[frozenset[str], Decimal, str]]]:
        extra_rem = ZERO
        aw_cov_set = {cov for cov, _, _ in aw_cover}
        for cov, (rem, missing_wls, aw_fid) in partial_multi_win_covs.items():
            if cov not in aw_cov_set or rem <= ZERO:
                continue
            cov_extra = ZERO
            shares = split_dec(rem, len(missing_wls))
            for idx_m, wl in enumerate(missing_wls):
                k = (cov, wl.winner_key)
                pr_s = str(shares[idx_m])
                wa_k = (wl.winner_key, pr_s)
                if k in seen_active_cov_winners or wa_k in seen_ctr_pairs or wa_k in seen_aw_pairs:
                    continue
                seen_aw_pairs.add(wa_k)
                seen_active_cov_winners.add(k)
                fl_s = str(wl.full_lot_award_cny) if wl.full_lot_award_cny is not None and wl.full_lot_award_cny >= rem else str(rem)
                active_winner_lines.append({
                    "fid": aw_fid, "lk": "+".join(sorted(cov)), "stage": "award",
                    "wk": wl.winner_key, "wn": wl.winner_name, "uscc": wl.uscc,
                    "lead": wl.is_lead, "csz": wl.consortium_size, "fl": fl_s, "pr": pr_s,
                    "am": "equal_split",
                })
                cov_extra += shares[idx_m]
                extra_rem += shares[idx_m]
            if cov_extra > ZERO:
                aw_cover.append((cov, cov_extra.quantize(ONE_CENT), aw_fid))
        if extra_rem > ZERO:
            award_total = sum((amt for _, amt, _ in aw_cover), ZERO).quantize(ONE_CENT) if aw_cover else None
        return award_total, aw_cover

    def _enforce_intra_lot_conservation(
        self,
        active_winner_lines: list[dict[str, Any]],
        award_total: Decimal | None,
        aw_cover: list[tuple[frozenset[str], Decimal, str]],
    ) -> tuple[list[dict[str, Any]], Decimal | None, list[tuple[frozenset[str], Decimal, str]]]:
        by_flk: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for wl in active_winner_lines:
            by_flk[(wl["fid"], wl["lk"])].append(wl)
        rebuilt: list[dict[str, Any]] = []
        adjusted_fl: dict[tuple[str, str], Decimal] = {}
        for (_fid_k, _lk_k), wlist in by_flk.items():
            dedup_w: dict[str, dict[str, Any]] = {}
            for w in wlist:
                nm_k = (w["wn"] or w["wk"] or "").strip().lower()
                if nm_k and nm_k not in dedup_w:
                    dedup_w[nm_k] = w
            clean_wlist = list(dedup_w.values())
            if len({w["am"] for w in clean_wlist}) >= 2:
                dom_am = "consortium_pro_rata" if any(w["csz"] > 1 for w in clean_wlist) else "lot_total"
                for w in clean_wlist:
                    w["am"] = dom_am
            sum_pr = sum((parse_money_decimal(w["pr"]) or ZERO for w in clean_wlist), ZERO)
            max_fl = max((parse_money_decimal(w["fl"]) or ZERO for w in clean_wlist), default=ZERO)
            if max_fl > ZERO and sum_pr > max_fl * Decimal("1.05"):
                new_fl = sum_pr.quantize(ONE_CENT)
                for w in clean_wlist:
                    w["fl"] = str(new_fl)
                adjusted_fl[(_fid_k, _lk_k)] = new_fl
            rebuilt.extend(clean_wlist)
        if adjusted_fl:
            aw_cover = [(cov, adjusted_fl.get((fid, "+".join(sorted(cov))), amt), fid) for cov, amt, fid in aw_cover]
            award_total = sum((amt for _, amt, _ in aw_cover), ZERO).quantize(ONE_CENT) if aw_cover else None
        return rebuilt, award_total, aw_cover


class ProjectStageRollupPhase:
    """Rule-table driven project-level stage aggregation and cell-to-lot mapping."""

    _STAGE_PRECEDENCE_RULES: tuple[tuple[str, Callable[[set[str], set[str]], bool]], ...] = (
        ("contracted", lambda st, _nts: "contracted" in st),
        ("awarded", lambda st, _nts: "awarded" in st),
        ("shortlisted", lambda st, _nts: "shortlisted" in st),
        ("candidate_published", lambda st, _nts: "candidate_published" in st),
        ("failed", lambda st, _nts: bool(st) and st.issubset({"failed", "terminated"}) and "failed" in st),
        ("terminated", lambda st, _nts: bool(st) and st.issubset({"failed", "terminated"})),
        ("amended", lambda st, nts: "amended" in st or (bool(nts) and nts.issubset({"amendment", "clarification"}))),
        ("intent", lambda _st, nts: bool(nts) and nts.issubset({"intent", "plan"})),
    )

    def execute(self, ctx: LedgerReductionContext) -> None:
        canonical_db_lot_key = ctx.helpers["canonical_db_lot_key"]
        statuses = set(ctx.lot_statuses.values())
        ctx.has_open_lots = bool(statuses & {"announced", "amended"})
        non_ending_nts = {c.notice_type for c in ctx.active_cells_for_award}
        ctx.project_stage = "announced"
        for stage_name, predicate in self._STAGE_PRECEDENCE_RULES:
            if predicate(statuses, non_ending_nts):
                ctx.project_stage = stage_name
                break
        for c in ctx.raw_cells:
            if c.coverage and c.fact_id not in ctx.cell_lot_keys:
                ctx.cell_lot_keys[c.fact_id] = canonical_db_lot_key("+".join(sorted(c.coverage)))


DEFAULT_LEDGER_PHASES: tuple[LedgerReductionPhase, ...] = (
    ContractPreScanPhase(),
    CellObservationBuildPhase(),
    PhysicalLotBasisPhase(),
    BipartiteFollowUpAlignmentPhase(),
    LotLifecycleEvaluationPhase(),
    DisjointMoneyCoverPhase(),
    ProjectStageRollupPhase(),
)
