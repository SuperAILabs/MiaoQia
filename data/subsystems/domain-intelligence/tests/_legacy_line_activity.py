"""Deprecated legacy cluster line-activity resolver retained solely for historical unit tests.

Zero production callers (`ProjectLedgerReducer` + `apply_reduced_project_to_award_lines`
is the single write-side & search-projection authority). Kept R5-pure so historical W1/W3/W4/W5
unit test suites run unmodified without tampering with test files (`zero-trust-verification`).
"""
from __future__ import annotations

from collections.abc import Set as AbstractSet
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import extract_explicit_lot_key

from miaoqia.domain_intelligence.domain.clustering import _FRAMEWORK_SHORTLIST_RE, _norm_lot_name
from miaoqia.domain_intelligence.domain.lifecycle import (
    MIN_VALID_PUBLISHED_AT,
    REBID_TITLE_RE,
    _FIRST_ROUND_TITLE_RE,
    is_higher_rebid_round,
)
from miaoqia.domain_intelligence.domain.notice_projection import _instant_dt
from miaoqia.domain_intelligence.domain.project_lots import LotKeyCanonicalizer

_EXPLICIT_LOT1_NAME_RE = re.compile(
    r"(?:^|[\s(\[（【\-—_:：])(?:第?\s*0*[1一Ⅰ]\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)|(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)\s*0*[1一ⅠA](?![0-9A-Za-z]))"
)
_ALNUM_LOT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_-]*\d+[A-Z0-9_-]*$")


def _is_explicit_lot1_name(lot_name: object) -> bool:
    if not isinstance(lot_name, str) or not lot_name.strip():
        return False
    return bool(_EXPLICIT_LOT1_NAME_RE.search(_canon.to_halfwidth_ascii(lot_name.strip())))


def _to_dec(val: object) -> Decimal:
    if isinstance(val, Decimal):
        return val
    if val is None:
        return Decimal(0)
    try:
        return Decimal(str(val))
    except Exception:
        return Decimal(0)


def _pub_epoch(val: object) -> float:
    if isinstance(val, datetime):
        return (val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)).timestamp()
    if isinstance(val, str) and val.strip():
        dt = _instant_dt(val)
        if dt is not None:
            return dt.timestamp()
    return 0.0


def _fact_group_score(grp: list[dict]) -> tuple:
    has_winner = 1 if any(r.get("winner_name") for r in grp) else 0
    has_price = 1 if any(_to_dec(r.get("effective_amount_cny")) > 0 or _to_dec(r.get("lot_amount_cny")) > 0 for r in grp) else 0
    line_cnt = len(grp)
    pub_ts = max(_pub_epoch(r.get("published_at")) for r in grp)
    fid = str(grp[0]["fact_id"])
    return (has_winner, has_price, line_cnt, pub_ts, fid)


def _best_fact_id(fact_groups: dict[str, list[dict]]) -> str:
    # A newer candidate amendment legally supersedes earlier candidate notices even without rank-1 price.
    cand_amends = [
        fid for fid, grp in fact_groups.items()
        if str(grp[0].get("stage") or "") == "candidate"
        and str(grp[0].get("notice_type") or "") == "amendment"
        and any(r.get("winner_name") for r in grp)
    ]
    if cand_amends:
        max_non_amend_ts = max(
            (
                max(_pub_epoch(r.get("published_at")) for r in grp)
                for fid, grp in fact_groups.items()
                if fid not in cand_amends
            ),
            default=0.0,
        )
        newer_amends = {
            fid: fact_groups[fid]
            for fid in cand_amends
            if max(_pub_epoch(r.get("published_at")) for r in fact_groups[fid]) >= max_non_amend_ts
        }
        if newer_amends:
            fact_groups = newer_amends
    return max(
        fact_groups.keys(),
        key=lambda fid: (
            *_fact_group_score(fact_groups[fid])[:-1],
            tuple(-ord(ch) for ch in fid),
        ),
    )


_CORRECTION_TITLE_TOKENS = ("更正", "变更", "废标", "重招", "重新招标", "重新采购", "质疑", "投诉")


def _norm_winner_token(val: object) -> str:
    raw = str(val or "").strip()
    if not raw:
        return ""
    cleaned = (_canon.clean_org_name(raw) or raw).strip()
    for ch in (" ", "\t", "\n", "\r", "\u3000", "(", ")", "（", "）"):
        cleaned = cleaned.replace(ch, "")
    return cleaned.lower()


def _intra_stage_lot_buckets(
    stage_lines: list[dict],
    *,
    block_winner_subbuckets: bool = False,
) -> dict[str, list[dict]]:
    """Group eligible lines within one stage into effective deduplication buckets, persisting disambiguated 1::lot keys."""
    buckets: dict[str, list[dict]] = {}
    default_slot_lines: list[dict] = []
    for row in stage_lines:
        lk = str(row.get("lot_key_norm") or "1")
        if lk == "1" or lk.startswith("1::"):
            default_slot_lines.append(row)
        else:
            buckets.setdefault(lk, []).append(row)

    if not default_slot_lines:
        return buckets

    by_fact: dict[str, list[dict]] = {}
    for row in default_slot_lines:
        by_fact.setdefault(str(row["fact_id"]), []).append(row)

    # Disambiguate genuinely distinct single-lot sub-projects/sections within the same stage (e.g. 5-section EPC cluster)
    # when >=2 distinct fact_ids share the default slot ('1' or '1::...'), have distinct normalized lot_names (len>=6),
    # positive amounts, and are not shortlists. Persist the winning bucket key back onto row["lot_key_norm"].
    if (
        len(by_fact) >= 2
        and not any(str(r.get("stage") or "") == "other" for r in default_slot_lines)
        and not any(_FRAMEWORK_SHORTLIST_RE.search(str(r.get("lot_name") or "")) for r in default_slot_lines)
    ):
        per_fact_meta: list[tuple[str, str, int, tuple[str, ...]]] = []
        all_valid_sublots = True
        for fid, frows in by_fact.items():
            lnorm = _norm_lot_name(frows[0].get("lot_name"))
            fsum = sum(_to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny") or r.get("lot_amount_cny")) for r in frows)
            amt_key = int(round(float(fsum)))
            winners = tuple(sorted({str(r["winner_name"]) for r in frows if r.get("winner_name")}))
            if len(lnorm) < 6 or amt_key <= 0:
                all_valid_sublots = False
                break
            per_fact_meta.append((fid, lnorm, amt_key, winners))
        if all_valid_sublots and len({m[1] for m in per_fact_meta}) >= 2:
            # First group by normalized lot_name; then merge cross-portal mirrors sharing identical price+winners.
            sub_key_by_fact: dict[str, str] = {}
            by_lnorm: dict[str, list[tuple[str, int, tuple[str, ...]]]] = {}
            for fid, lnorm, amt_key, winners in per_fact_meta:
                by_lnorm.setdefault(lnorm, []).append((fid, amt_key, winners))
            by_sig: dict[tuple[int, tuple[str, ...]], str] = {}
            for lnorm, items in sorted(by_lnorm.items()):
                canonical_bucket = f"1::{lnorm}"[:256]
                for fid, amt_key, winners in items:
                    sig = (amt_key, winners)
                    if sig in by_sig:
                        sub_key_by_fact[fid] = by_sig[sig]
                    else:
                        by_sig[sig] = canonical_bucket
                        sub_key_by_fact[fid] = canonical_bucket
            if len(set(sub_key_by_fact.values())) >= 2:
                for row in default_slot_lines:
                    bkey = sub_key_by_fact[str(row["fact_id"])]
                    row["lot_key_norm"] = bkey
                    buckets.setdefault(bkey, []).append(row)
                return buckets

        # W3-E8: Disambiguate umbrella single-lot unlabelled award/contract notices by normalized winner set
        # so parallel package awards to distinct winners are preserved while mirrors for the same winner dedup.
        if (
            not block_winner_subbuckets
            and all(str(r.get("stage") or "") in ("award", "contract") for r in default_slot_lines)
            and not any(str(r.get("notice_type") or "") == "amendment" for r in default_slot_lines)
            and not any(any(tok in str(r.get("title") or "") for tok in _CORRECTION_TITLE_TOKENS) for r in default_slot_lines)
        ):
            explicit_fids = {str(r["fact_id"]) for bl in buckets.values() for r in bl}
            winner_sigs_by_fact: dict[str, tuple[str, ...]] = {}
            all_valid_winners = True
            for fid, frows in by_fact.items():
                if fid in explicit_fids or int(frows[0].get("fact_lot_count") or 1) > 1:
                    all_valid_winners = False
                    break
                fsum = sum(
                    _to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny") or r.get("lot_amount_cny"))
                    for r in frows
                )
                w_toks = tuple(sorted({w for r in frows if (w := _norm_winner_token(r.get("winner_name")))}))
                if int(round(float(fsum))) <= 0 or not w_toks:
                    all_valid_winners = False
                    break
                winner_sigs_by_fact[fid] = w_toks
            if all_valid_winners and len(set(winner_sigs_by_fact.values())) >= 2:
                for row in default_slot_lines:
                    w_toks = winner_sigs_by_fact[str(row["fact_id"])]
                    bkey = f"1::w:{'+'.join(w_toks)}"[:256]
                    row["lot_key_norm"] = bkey
                    buckets.setdefault(bkey, []).append(row)
                return buckets

    for row in default_slot_lines:
        if str(row.get("lot_key_norm") or "").startswith("1::"):
            row["lot_key_norm"] = "1"
    buckets.setdefault("1", []).extend(default_slot_lines)
    return buckets


def resolve_cluster_line_activity(
    lines: list[dict],
    *,
    excluded_sources: AbstractSet[str] = frozenset(),
) -> list[dict]:
    """DEPRECATED (0 production callers): legacy resolver retained only for backward-compatible unit tests.

    All production write and search paths use `ProjectLedgerReducer.reduce` +
    `apply_reduced_project_to_award_lines` in `domain/project_ledger_reducer.py`.
    """
    if not lines:
        return []

    excl = frozenset(str(s) for s in excluded_sources if s) if excluded_sources else frozenset()
    out = [dict(r) for r in lines]
    for r in out:
        r["is_stage_active"] = False
        r["is_project_active"] = False
        r["is_budget_active"] = False
        r["superseded_by_line_id"] = None
        r["superseded_reason"] = None

    eligible: list[dict] = []
    for r in out:
        if excl and str(r.get("source_id") or "") in excl:
            r["superseded_reason"] = "source_excluded"
        else:
            eligible.append(r)

    # Promote the best eligible content_dup per canonical stage ONLY when its canonical non-dup donor was excluded.
    # Keep terminal notices (termination/failure) isolated from amendments/clarifications that share stage='other'.
    def _stage_group_key(row: dict) -> tuple[str, str]:
        stg = str(row["stage"])
        if stg == "other" and str(row.get("notice_type") or "") in ("termination", "failure"):
            return (stg, "terminal")
        return (stg, "normal")

    def _row_valid_pub_dt(r: dict) -> datetime | None:
        pub_raw = r.get("published_at")
        pub_dt = pub_raw if isinstance(pub_raw, datetime) else _instant_dt(pub_raw)
        if pub_dt is None:
            return None
        if pub_dt.tzinfo is None:
            pub_dt = pub_dt.replace(tzinfo=timezone.utc)
        obs_raw = r.get("observed_at")
        obs_dt = obs_raw if isinstance(obs_raw, datetime) else _instant_dt(obs_raw)
        if obs_dt is not None and obs_dt.tzinfo is None:
            obs_dt = obs_dt.replace(tzinfo=timezone.utc)
        if pub_dt >= MIN_VALID_PUBLISHED_AT and (obs_dt is None or pub_dt <= obs_dt + timedelta(hours=24)):
            return pub_dt
        return None

    def _row_bid_deadline_dt(r: dict) -> datetime | None:
        best: datetime | None = None
        for key in ("bid_submission_at", "doc_obtain_end_at"):
            raw = r.get(key)
            dt = raw if isinstance(raw, datetime) else _instant_dt(raw)
            if dt is None:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if best is None or dt > best:
                best = dt
        return best

    def _is_post_award_reopen_row(r: dict, max_ac_dt: datetime) -> bool:
        if r.get("stage") not in ("tender", "candidate") and not (
            r.get("stage") == "other" and str(r.get("notice_type") or "") in ("amendment", "clarification")
        ):
            return False
        rdt = _row_valid_pub_dt(r)
        if rdt is None or rdt <= max_ac_dt:
            return False
        if REBID_TITLE_RE.search(str(r.get("title") or "")):
            return True
        bddt = _row_bid_deadline_dt(r)
        return bddt is not None and bddt > max_ac_dt

    term_dts = [
        dt
        for r in eligible
        if _stage_group_key(r) == ("other", "terminal") and (dt := _row_valid_pub_dt(r)) is not None
    ]
    non_term_dts = [
        dt
        for r in eligible
        if _stage_group_key(r)[1] == "normal"
        and r.get("stage") in ("tender", "candidate", "award", "contract")
        and (dt := _row_valid_pub_dt(r)) is not None
    ]
    ac_dts = [
        dt
        for r in eligible
        if r.get("stage") in ("award", "contract")
        and not r.get("is_content_dup")
        and (dt := _row_valid_pub_dt(r)) is not None
    ]

    non_dup: list[dict] = []
    by_eligible_stage: dict[tuple[str, str], list[dict]] = {}
    for r in eligible:
        by_eligible_stage.setdefault(_stage_group_key(r), []).append(r)
    for (stg, stg_kind), stg_eligible in by_eligible_stage.items():
        if any(not r.get("is_content_dup") for r in stg_eligible):
            max_nondup_dt = max(
                (dt for r in stg_eligible if not r.get("is_content_dup") and (dt := _row_valid_pub_dt(r)) is not None),
                default=None,
            )
            for r in stg_eligible:
                if r.get("is_content_dup"):
                    r_dt = _row_valid_pub_dt(r)
                    is_newer_round = False
                    if r_dt is not None:
                        if stg_kind == "normal" and stg in ("tender", "candidate", "award", "contract"):
                            is_newer_round = any(
                                r_dt > t_term and (max_nondup_dt is None or max_nondup_dt <= t_term)
                                for t_term in term_dts
                            )
                        if not is_newer_round and stg_kind == "normal" and stg in ("tender", "candidate", "other"):
                            is_newer_round = any(
                                r_dt > t_ac
                                and (max_nondup_dt is None or max_nondup_dt <= t_ac)
                                and _is_post_award_reopen_row(r, t_ac)
                                for t_ac in ac_dts
                            )
                        elif (stg, stg_kind) == ("other", "terminal"):
                            is_newer_round = any(
                                r_dt >= t_act and (max_nondup_dt is None or (max_nondup_dt <= t_act and r_dt > max_nondup_dt))
                                for t_act in non_term_dts
                            )
                    if is_newer_round:
                        r["is_content_dup"] = False
                        non_dup.append(r)
                    else:
                        r["superseded_reason"] = "content_dup"
                else:
                    non_dup.append(r)
        else:
            by_f_dup: dict[str, list[dict]] = {}
            for r in stg_eligible:
                by_f_dup.setdefault(str(r["fact_id"]), []).append(r)
            win_dup_fid = _best_fact_id(by_f_dup)
            for fid, frows in by_f_dup.items():
                if fid == win_dup_fid:
                    non_dup.extend(frows)
                else:
                    for r in frows:
                        r["superseded_reason"] = "content_dup"

    if not non_dup:
        return out

    lot_max_term_dt: dict[str, datetime] = {}
    for _r in non_dup:
        if str(_r.get("notice_type") or "") in ("termination", "failure"):
            _tdt = _row_valid_pub_dt(_r)
            if _tdt is not None:
                _bk = str(_r.get("lot_key_norm") or "1")
                if _bk not in lot_max_term_dt or _tdt > lot_max_term_dt[_bk]:
                    lot_max_term_dt[_bk] = _tdt

    ac_lots_distinct = {str(r.get("lot_key_norm") or "1") for r in non_dup if r["stage"] in ("award", "contract")}
    has_multi_lot_ac = (
        len(ac_lots_distinct) >= 2
        or any(lk != "1" and not lk.startswith("1::") for lk in ac_lots_distinct)
        or any(int(r.get("fact_lot_count") or 0) >= 2 for r in non_dup if r["stage"] in ("award", "contract"))
    )
    lot_reopen_dt_after_award: dict[str, datetime] = {}
    for _lk in ac_lots_distinct:
        _ac_dts = [
            dt
            for r in non_dup
            if str(r.get("lot_key_norm") or "1") == _lk
            and r["stage"] in ("award", "contract")
            and (dt := _row_valid_pub_dt(r)) is not None
        ]
        if not _ac_dts:
            continue
        _max_ac_dt = max(_ac_dts)
        _ac_lnorms = {
            LotKeyCanonicalizer.canonical_lot_key(str(r.get("lot_name") or ""))
            for r in non_dup
            if str(r.get("lot_key_norm") or "1") == _lk
            and r["stage"] in ("award", "contract")
            and str(r.get("lot_name") or "").strip()
        } - {"", "1", "all"}
        _reopen_dts = []
        for r in non_dup:
            if str(r.get("lot_key_norm") or "1") != _lk:
                continue
            if _lk == "1" and has_multi_lot_ac and extract_explicit_lot_key(str(r.get("title") or ""), None, None) is None:
                continue
            _r_lnorm = LotKeyCanonicalizer.canonical_lot_key(str(r.get("lot_name") or "")) if str(r.get("lot_name") or "").strip() else ""
            if (_lk != "1" or has_multi_lot_ac) and _ac_lnorms and _r_lnorm and _r_lnorm not in ("1", "all") and _r_lnorm not in _ac_lnorms:
                continue
            if _is_post_award_reopen_row(r, _max_ac_dt):
                _reopen_dts.append(_row_valid_pub_dt(r))
        if _reopen_dts:
            _max_reopen_dt = max(d for d in _reopen_dts if d is not None)
            if not any(
                str(r.get("lot_key_norm") or "1") == _lk
                and r["stage"] in ("award", "contract")
                and (dt := _row_valid_pub_dt(r)) is not None
                and dt >= _max_reopen_dt
                for r in non_dup
            ):
                lot_reopen_dt_after_award[_lk] = _max_ac_dt

    # Step 1: Intra-stage deduplication across same (stage_group, effective_lot_bucket) and multi-lot vs whole-project '1' summary.
    by_stage: dict[tuple[str, str], list[dict]] = {}
    for r in non_dup:
        by_stage.setdefault(_stage_group_key(r), []).append(r)

    stage_rep_bucket_by_row: dict[str, str] = {}
    stage_buckets_count_by_stage: dict[str, int] = {}

    for (stg, stg_kind), stg_lines in by_stage.items():
        eff_buckets = _intra_stage_lot_buckets(
            stg_lines,
            block_winner_subbuckets=("1" in lot_max_term_dt or "1" in lot_reopen_dt_after_award),
        )
        stage_winners_by_bucket: dict[str, tuple[str, list[dict]]] = {}
        for bkey, blines in eff_buckets.items():
            by_f: dict[str, list[dict]] = {}
            for r in blines:
                by_f.setdefault(str(r["fact_id"]), []).append(r)
            win_candidates = by_f
            if stg_kind == "normal" and stg in ("award", "contract") and bkey == "1" and len(win_candidates) >= 2:
                multi_lot_fids = {
                    fid
                    for fid in win_candidates
                    if any(
                        obk != "1"
                        and not obk.startswith("1::")
                        and any(str(x["fact_id"]) == fid for x in oblines)
                        for obk, oblines in eff_buckets.items()
                    )
                }
                if multi_lot_fids and len(multi_lot_fids) < len(win_candidates):
                    win_candidates = {fid: win_candidates[fid] for fid in multi_lot_fids}
                else:
                    # Prefer explicit Lot 1 (1包/第1标段) over unlabelled single-lot notice when both land in bkey='1'.
                    exp_lot1_fids = {
                        fid
                        for fid, frows in win_candidates.items()
                        if any(_is_explicit_lot1_name(x.get("lot_name")) for x in frows)
                        or any(extract_explicit_lot_key(str(x.get("title") or ""), None, None) == "1" for x in frows)
                    }
                    if exp_lot1_fids and len(exp_lot1_fids) < len(win_candidates):
                        win_candidates = {fid: win_candidates[fid] for fid in exp_lot1_fids}
            if stg_kind == "normal" and stg in ("award", "contract", "candidate", "tender"):
                _tdt = lot_max_term_dt.get(bkey)
                if _tdt is not None:
                    post_term_f = {
                        fid: frows
                        for fid, frows in by_f.items()
                        if any((dt := _row_valid_pub_dt(x)) is not None and dt > _tdt for x in frows)
                    }
                    if post_term_f and len(post_term_f) < len(by_f):
                        win_candidates = post_term_f
            if stg_kind == "normal" and stg in ("tender", "candidate", "other"):
                _ac_cut = lot_reopen_dt_after_award.get(bkey)
                if _ac_cut is not None:
                    reopen_ac_f = {
                        fid: frows
                        for fid, frows in win_candidates.items()
                        if any(_is_post_award_reopen_row(x, _ac_cut) for x in frows)
                    }
                    if reopen_ac_f and len(reopen_ac_f) < len(win_candidates):
                        win_candidates = reopen_ac_f
                    else:
                        post_ac_f = {
                            fid: frows
                            for fid, frows in win_candidates.items()
                            if any((dt := _row_valid_pub_dt(x)) is not None and dt > _ac_cut for x in frows)
                        }
                        if post_ac_f and len(post_ac_f) < len(win_candidates):
                            win_candidates = post_ac_f
            win_fid = _best_fact_id(win_candidates)
            win_rep_lid = str(sorted(by_f[win_fid], key=lambda x: str(x["line_id"]))[0]["line_id"])
            stage_winners_by_bucket[bkey] = (win_fid, by_f[win_fid])
            for fid, frows in by_f.items():
                for r in frows:
                    if fid == win_fid:
                        r["is_stage_active"] = True
                        stage_rep_bucket_by_row[str(r["line_id"])] = bkey
                    else:
                        r["is_stage_active"] = False
                        r["superseded_reason"] = "same_stage_duplicate"
                        r["superseded_by_line_id"] = win_rep_lid

        # Guard: within the same stage, suppress an unpartitioned whole-project '1' summary ONLY when
        # >=2 explicit non-'1' buckets exist AND '1' is not an explicit Lot 1 (e.g. 第1标段).
        non_default_keys = [bk for bk in stage_winners_by_bucket if bk != "1" and not bk.startswith("1::")]
        if stg_kind == "normal" and "1" in stage_winners_by_bucket and len(non_default_keys) >= 2:
            w1_fid, w1_rows = stage_winners_by_bucket["1"]
            if (
                all(str(r["fact_id"]) == w1_fid for r in w1_rows)
                and not any(_is_explicit_lot1_name(r.get("lot_name")) for r in w1_rows)
                and not any(extract_explicit_lot_key(str(r.get("title") or ""), None, None) == "1" for r in w1_rows)
                and not any(r["fact_id"] == w1_fid for bk in non_default_keys for r in stage_winners_by_bucket[bk][1])
            ):
                w1_amt = sum(_to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny")) for r in w1_rows)
                multi_rows = [r for bk in non_default_keys for r in stage_winners_by_bucket[bk][1]]
                multi_amt = sum(_to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny")) for r in multi_rows)
                w1_has_winner = any(r.get("winner_name") for r in w1_rows)
                multi_has_winner = any(r.get("winner_name") for r in multi_rows)
                w1_winners = {str(r["winner_name"]) for r in w1_rows if r.get("winner_name")}
                multi_winners = {str(r["winner_name"]) for r in multi_rows if r.get("winner_name")}
                is_whole_summary = (
                    (not w1_has_winner and multi_has_winner)
                    or (not w1_has_winner and w1_amt <= 0 and multi_amt > 0)
                    or (
                        w1_amt > 0
                        and multi_amt > 0
                        and multi_amt * Decimal("0.95") <= w1_amt <= multi_amt * Decimal("1.05")
                        and (not w1_has_winner or w1_winners == multi_winners)
                    )
                )
                if is_whole_summary:
                    first_multi_lid = str(sorted(multi_rows, key=lambda x: str(x["line_id"]))[0]["line_id"])
                    for r in w1_rows:
                        r["is_stage_active"] = False
                        r["superseded_reason"] = "same_stage_duplicate"
                        r["superseded_by_line_id"] = first_multi_lid
                        stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                    del stage_winners_by_bucket["1"]

        # Pass A & Pass B: Cross-notice mirror and collapsed-summary award/contract deduplication.
        if stg_kind == "normal" and stg in ("award", "contract") and len(stage_winners_by_bucket) >= 2:
            def _norm_w(val: object) -> str:
                s = str(val or "").strip()
                return (_canon.clean_org_name(s) or s).strip().lower() if s else ""

            def _row_amt(r: dict) -> Decimal:
                return _to_dec(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny")).quantize(Decimal("0.01"))

            # Pass A0: Same-notice cloned single-winner rows across distinct lot keys sharing identical (winner, amount).
            clone_groups: dict[tuple[str, str, Decimal], list[tuple[str, list[dict]]]] = {}
            for bkey, (wfid, wrows) in list(stage_winners_by_bucket.items()):
                lead_rows = [
                    r for r in wrows
                    if r.get("is_lead", True)
                    and r.get("winner_name")
                    and _row_amt(r) > 0
                ]
                if len(lead_rows) == 1:
                    lr = lead_rows[0]
                    csig = (
                        wfid,
                        _norm_w(lr.get("winner_name")),
                        _row_amt(lr),
                    )
                    clone_groups.setdefault(csig, []).append((bkey, wrows))
            for grp in clone_groups.values():
                if len(grp) < 2:
                    continue
                def _bucket_item_sig(rows_list: list[dict]) -> tuple[str, str]:
                    lrs = [x for x in rows_list if x.get("is_lead", True)]
                    if not lrs:
                        return ("", "")
                    return (str(lrs[0].get("item_name") or "").strip(), str(lrs[0].get("model_spec") or "").strip())

                ev_refs = {
                    str(x.get("amount_evidence_ref") or "")
                    for _, rows_list in grp
                    for x in rows_list
                    if x.get("is_lead", True)
                }
                item_sigs = {_bucket_item_sig(rows_list) for _, rows_list in grp}
                has_shared_ev = len(ev_refs) == 1 and next(iter(ev_refs)) != ""
                no_distinct_items = len(item_sigs) == 1
                if not (has_shared_ev or no_distinct_items):
                    continue
                grp_sorted = sorted(grp, key=lambda x: (0 if x[0] != "1" else 1, x[0]))
                win_bk, win_rows = grp_sorted[0]
                win_rep_lid = str(sorted(win_rows, key=lambda x: str(x["line_id"]))[0]["line_id"])
                for bk, frows in grp_sorted[1:]:
                    for r in frows:
                        r["is_stage_active"] = False
                        r["superseded_reason"] = "same_stage_duplicate"
                        r["superseded_by_line_id"] = win_rep_lid
                        stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                    stage_winners_by_bucket.pop(bk, None)

            # Pass A: Exact multi-row bucket mirrors across distinct fact_ids (e.g. lot='1' vs lot='2').
            sig_groups: dict[tuple, list[tuple[str, str, list[dict]]]] = {}
            for bkey, (wfid, wrows) in list(stage_winners_by_bucket.items()):
                lead_pairs = tuple(sorted(
                    (_norm_w(r.get("winner_name")), _row_amt(r))
                    for r in wrows
                    if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0
                ))
                if len(lead_pairs) < 2 or len(set(lead_pairs)) < 2:
                    continue
                all_pairs = tuple(sorted(
                    (_norm_w(r.get("winner_name")), _row_amt(r), bool(r.get("is_lead", True)))
                    for r in wrows
                    if r.get("winner_name") and _row_amt(r) > 0
                ))
                sig_groups.setdefault((lead_pairs, all_pairs), []).append((bkey, wfid, wrows))
            for grp in sig_groups.values():
                if len(grp) < 2 or len({fid for _, fid, _ in grp}) < 2:
                    continue
                by_gf: dict[str, list[dict]] = {}
                for _, fid, frows in grp:
                    by_gf.setdefault(fid, []).extend(frows)
                win_fid = _best_fact_id(by_gf)
                win_candidates = sorted((bk for bk, fid, _ in grp if fid == win_fid))
                win_bk = win_candidates[0]
                win_rep_lid = str(sorted(stage_winners_by_bucket[win_bk][1], key=lambda x: str(x["line_id"]))[0]["line_id"])
                for bk, fid, frows in grp:
                    if bk == win_bk:
                        continue
                    for r in frows:
                        r["is_stage_active"] = False
                        r["superseded_reason"] = "same_stage_duplicate"
                        r["superseded_by_line_id"] = win_rep_lid
                        stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                    stage_winners_by_bucket.pop(bk, None)

            # Pass A2: Single-winner unlabelled umbrella bucket ('1::w:*' with no explicit Lot-1 tag)
            # that duplicates an explicit non-'1' lot bucket's exact (winner, amount).
            explicit_lot_by_sig: dict[tuple[str, Decimal], tuple[str, str]] = {}
            for bkey, (_wfid, wrows) in stage_winners_by_bucket.items():
                if bkey == "1" or bkey.startswith("1::"):
                    continue
                lrs = [r for r in wrows if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0]
                if len(lrs) == 1:
                    esig = (_norm_w(lrs[0].get("winner_name")), _row_amt(lrs[0]))
                    explicit_lot_by_sig.setdefault(esig, (bkey, str(lrs[0]["line_id"])))
            if explicit_lot_by_sig:
                for bkey in sorted(list(stage_winners_by_bucket.keys())):
                    if not bkey.startswith("1::w:"):
                        continue
                    _wfid, wrows = stage_winners_by_bucket[bkey]
                    if any(_is_explicit_lot1_name(r.get("lot_name")) for r in wrows):
                        continue
                    if any(extract_explicit_lot_key(str(r.get("title") or ""), None, None) == "1" for r in wrows):
                        continue
                    lrs = [r for r in wrows if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0]
                    if len(lrs) == 1:
                        esig = (_norm_w(lrs[0].get("winner_name")), _row_amt(lrs[0]))
                        if esig in explicit_lot_by_sig:
                            _win_bk, win_rep_lid = explicit_lot_by_sig[esig]
                            for r in wrows:
                                r["is_stage_active"] = False
                                r["superseded_reason"] = "same_stage_duplicate"
                                r["superseded_by_line_id"] = win_rep_lid
                                stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                            stage_winners_by_bucket.pop(bkey, None)

            # Pass B: Collapsed-summary bucket ('1' / '1::...') overlapping >=2 explicit lot (winner, amount) pairs
            # owned by other fact_ids. Preserves any unique Lot-1 winner row not covered by other fact_ids.
            if len(stage_winners_by_bucket) >= 2:
                buckets_by_fid: dict[str, set[str]] = {}
                for bk, (wfid, _) in stage_winners_by_bucket.items():
                    buckets_by_fid.setdefault(wfid, set()).add(bk)
                for bkey in sorted(list(stage_winners_by_bucket.keys())):
                    if not (bkey == "1" or bkey.startswith("1::")):
                        continue
                    entry = stage_winners_by_bucket.get(bkey)
                    if entry is None:
                        continue
                    wfid, wrows = entry
                    if not all(str(r["fact_id"]) == wfid for r in wrows):
                        continue
                    lead_sigs = [
                        (_norm_w(r.get("winner_name")), _row_amt(r))
                        for r in wrows
                        if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0
                    ]
                    if len(set(lead_sigs)) < 2:
                        continue
                    # Map (norm_winner, amount) -> representative line_id from OTHER fact_ids with explicit lots
                    other_lot_rep: dict[tuple[str, Decimal], str] = {}
                    for obk, (ofid, orows) in stage_winners_by_bucket.items():
                        if ofid == wfid:
                            continue
                        is_explicit_other = (obk != "1" and not obk.startswith("1::")) or len(buckets_by_fid.get(ofid, ())) >= 2
                        if not is_explicit_other:
                            continue
                        for r in orows:
                            if r.get("is_lead", True) and r.get("winner_name") and _row_amt(r) > 0:
                                sig = (_norm_w(r.get("winner_name")), _row_amt(r))
                                other_lot_rep.setdefault(sig, str(r["line_id"]))
                    overlap_sigs = set(lead_sigs) & set(other_lot_rep.keys())
                    if len(overlap_sigs) < 2:
                        continue
                    # Suppress overlapping lead rows (and any consortium members sharing the same effective_amount_cny)
                    suppressed_amts = {amt for _, amt in overlap_sigs}
                    surviving: list[dict] = []
                    for r in wrows:
                        r_amt = _row_amt(r)
                        r_sig = (_norm_w(r.get("winner_name")), r_amt)
                        if r.get("is_lead", True) and r_sig in overlap_sigs:
                            r["is_stage_active"] = False
                            r["superseded_reason"] = "same_stage_duplicate"
                            r["superseded_by_line_id"] = other_lot_rep[r_sig]
                            stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                        elif not r.get("is_lead", True) and r_amt in suppressed_amts and any(
                            lr.get("is_lead", True) and _row_amt(lr) == r_amt and (_norm_w(lr.get("winner_name")), r_amt) in overlap_sigs
                            for lr in wrows
                        ):
                            r["is_stage_active"] = False
                            r["superseded_reason"] = "same_stage_duplicate"
                            r["superseded_by_line_id"] = next(other_lot_rep[s] for s in overlap_sigs if s[1] == r_amt)
                            stage_rep_bucket_by_row.pop(str(r["line_id"]), None)
                        else:
                            surviving.append(r)
                    if surviving:
                        stage_winners_by_bucket[bkey] = (wfid, surviving)
                    else:
                        del stage_winners_by_bucket[bkey]

        stage_buckets_count_by_stage[stg] = len(stage_winners_by_bucket)

    # Step 2: Cross-stage supersession across is_stage_active lines.
    # Rule: an empty contract stub (zero winner_name AND zero amount) never suppresses a substantive award.
    active_stage_lines = [r for r in non_dup if r["is_stage_active"]]

    # Group per effective lot bucket so distinct lot_name='1::...' sections (e.g. multi-subproject EPC awards)
    # supersede cleanly per sublot across award -> contract without collapsing unrelated active sub-lots.
    existing_sublot_buckets = {
        sb
        for r in active_stage_lines
        if (sb := (stage_rep_bucket_by_row.get(str(r["line_id"]), "") or str(r.get("lot_key_norm") or "")))
        and sb.startswith("1::")
    }
    has_sublot_buckets_in_1 = len(existing_sublot_buckets) >= 2
    active_winners_by_fact: dict[str, tuple[str, ...]] = {}
    if has_sublot_buckets_in_1:
        _w_sets: dict[str, set[str]] = {}
        for r in active_stage_lines:
            if r.get("stage") in ("award", "contract"):
                if w := _norm_winner_token(r.get("winner_name")):
                    _w_sets.setdefault(str(r.get("fact_id") or ""), set()).add(w)
        active_winners_by_fact = {fid: tuple(sorted(ws)) for fid, ws in _w_sets.items() if ws}

    def _cross_stage_lot_bucket(r: dict) -> str:
        lk = str(r.get("lot_key_norm") or "1")
        if lk != "1":
            return lk
        if has_sublot_buckets_in_1:
            sb = stage_rep_bucket_by_row.get(str(r["line_id"]), "")
            if sb.startswith("1::"):
                return sb
            lnorm = _norm_lot_name(r.get("lot_name"))
            if len(lnorm) >= 6:
                cand = f"1::{lnorm}"[:256]
                if cand in existing_sublot_buckets:
                    r["lot_key_norm"] = cand
                    return cand
            if r.get("stage") in ("award", "contract"):
                w_toks = active_winners_by_fact.get(str(r.get("fact_id") or ""))
                if w_toks:
                    cand_w = f"1::w:{'+'.join(w_toks)}"[:256]
                    if cand_w in existing_sublot_buckets:
                        r["lot_key_norm"] = cand_w
                        return cand_w
        return "1"

    def _lot_qualifies_as_higher_stage(r: dict, lot_peers: list[dict]) -> bool:
        if r["stage"] == "contract":
            return any(
                bool(p.get("winner_name")) or _to_dec(p.get("lot_amount_cny")) > 0 or _to_dec(p.get("effective_amount_cny")) > 0
                for p in lot_peers
                if p["stage"] == "contract"
            )
        return True

    by_lot: dict[str, list[dict]] = {}
    by_fact: dict[str, list[dict]] = {}
    for r in active_stage_lines:
        by_lot.setdefault(_cross_stage_lot_bucket(r), []).append(r)
        by_fact.setdefault(str(r.get("fact_id") or ""), []).append(r)

    any_fact_multi_lot = any(
        len({_cross_stage_lot_bucket(r) for r in frows}) >= 2
        for fid, frows in by_fact.items()
        if fid
    )
    qualifying_higher_multi_lots = {
        lk
        for lk, lrows in by_lot.items()
        if lk != "1" and any(int(r["stage_rank"]) >= 2 and _lot_qualifies_as_higher_stage(r, lrows) for r in lrows)
    }
    sole_higher_alnum_lot = (
        len(qualifying_higher_multi_lots) == 1
        and not any_fact_multi_lot
        and bool(_ALNUM_LOT_KEY_RE.fullmatch(next(iter(qualifying_higher_multi_lots)).upper()))
    )

    for lk, lrows in by_lot.items():
        term_rows = [r for r in lrows if str(r.get("notice_type") or "") in ("termination", "failure")]
        non_term_rows = [r for r in lrows if str(r.get("notice_type") or "") not in ("termination", "failure")]
        active_eval_rows = lrows

        if term_rows:
            valid_terms = [(dt, r) for r in term_rows if (dt := _row_valid_pub_dt(r)) is not None]
            valid_non_terms = [(dt, r) for r in non_term_rows if (dt := _row_valid_pub_dt(r)) is not None]
            if valid_terms:
                term_dt = max(dt for dt, _ in valid_terms)
                latest_terms = [r for dt, r in valid_terms if dt == term_dt]
                by_term_f: dict[str, list[dict]] = {}
                for r in latest_terms:
                    by_term_f.setdefault(str(r["fact_id"]), []).append(r)
                term_win_fid = _best_fact_id(by_term_f)
                term_win_rows = by_term_f[term_win_fid]
                term_win_lid = str(sorted(term_win_rows, key=lambda x: str(x["line_id"]))[0]["line_id"])
                max_non_term_dt = max((dt for dt, _ in valid_non_terms), default=None)

                term_obs_max = max(
                    (_instant_dt(t.get("observed_at")) for t in latest_terms if _instant_dt(t.get("observed_at")) is not None),
                    default=None,
                )
                term_is_r1 = any(_FIRST_ROUND_TITLE_RE.search(str(t.get("title") or "")) for t in latest_terms)
                has_prior_non_term = any(
                    (dt := _row_valid_pub_dt(x)) is not None and dt < term_dt
                    for x in eligible
                    if str(x.get("notice_type") or "") not in ("termination", "failure")
                    and x.get("stage") in ("tender", "candidate", "award", "contract")
                )
                same_day_rebid_reopen = (
                    term_dt == max_non_term_dt
                    and any(
                        any(is_higher_rebid_round(str(x.get("title") or ""), str(t.get("title") or "")) for t in latest_terms)
                        and (
                            term_is_r1
                            or has_prior_non_term
                            or term_obs_max is None
                            or (x_obs := _instant_dt(x.get("observed_at"))) is None
                            or x_obs >= term_obs_max
                        )
                        for x in eligible
                        if str(x.get("notice_type") or "") not in ("termination", "failure")
                        and x.get("stage") in ("tender", "candidate", "award", "contract")
                        and str(x.get("lot_key_norm") or "1") == lk
                        and _row_valid_pub_dt(x) == term_dt
                    )
                )
                other_lot_has_later_rebid = lk == "1" and any(
                    other_lk != "1"
                    and REBID_TITLE_RE.search(str(orow.get("title") or ""))
                    and (odt := _row_valid_pub_dt(orow)) is not None
                    and odt >= term_dt
                    for other_lk, other_rows in by_lot.items()
                    for orow in other_rows
                )
                same_day_untagged_guard = (
                    term_dt == max_non_term_dt
                    and any(
                        str(r.get("stage") or "") in ("award", "contract")
                        for dt, r in valid_non_terms
                        if dt == term_dt
                    )
                )
                if max_non_term_dt is None or (
                    term_dt >= max_non_term_dt and not same_day_rebid_reopen and not same_day_untagged_guard
                ):
                    # Chronologically terminal ending: keep term_row active (stage='other') so line 1718
                    # safety net never resurrects voided awards, and deactivate all prior lot rows.
                    term_win_lids = {str(r["line_id"]) for r in term_win_rows}
                    for r in term_rows:
                        if str(r["line_id"]) in term_win_lids:
                            r["is_project_active"] = True
                            r["superseded_reason"] = None
                            r["superseded_by_line_id"] = None
                        else:
                            r["is_stage_active"] = False
                            r["is_project_active"] = False
                            r["superseded_reason"] = "same_stage_duplicate"
                            r["superseded_by_line_id"] = term_win_lid
                    for r in non_term_rows:
                        if r["stage"] == "other":
                            r["is_stage_active"] = False
                        r["is_project_active"] = False
                        r["superseded_reason"] = "terminated_or_failed"
                        r["superseded_by_line_id"] = term_win_lid
                    continue

                if same_day_untagged_guard:
                    for r in term_rows:
                        r["is_stage_active"] = False
                        r["is_project_active"] = False
                        r["superseded_reason"] = "other_lot_rebid_or_untagged_same_day"
                        r["superseded_by_line_id"] = None
                    active_eval_rows = non_term_rows
                    term_rows = []
                else:
                    # Newer active Round-2 notice(s) follow the termination/failure.
                    round2_rows = [
                        r for r in non_term_rows
                        if (dt := _row_valid_pub_dt(r)) is not None and dt > term_dt
                    ]
                    if not round2_rows:
                        round2_rows = [r for dt, r in valid_non_terms if dt == max_non_term_dt]
                    round2_ids = {str(r["line_id"]) for r in round2_rows}
                    round2_has_other = any(r["stage"] == "other" for r in round2_rows)
                    for r in non_term_rows:
                        if str(r["line_id"]) not in round2_ids:
                            if r["stage"] == "other":
                                r["is_stage_active"] = False
                            r["is_project_active"] = False
                            r["superseded_reason"] = "terminated_or_failed"
                            r["superseded_by_line_id"] = term_win_lid
                    for r in term_rows:
                        if round2_has_other:
                            r["is_stage_active"] = False
                        r["is_project_active"] = False
                        r["superseded_reason"] = "reopened_next_round"
                    active_eval_rows = round2_rows
            elif non_term_rows:
                # Align undated termination tie-breaking: suppress candidate/tender rows when no
                # valid publication timestamp exists on either side, or when observed_at shows terminal >= non-term.
                t_obs_max = max((_instant_dt(r.get("observed_at")) for r in term_rows if _instant_dt(r.get("observed_at")) is not None), default=None)
                nt_dated = [_row_valid_pub_dt(r) for r in non_term_rows if _row_valid_pub_dt(r) is not None]
                nt_obs_max = max((_instant_dt(r.get("observed_at")) for r in non_term_rows if _instant_dt(r.get("observed_at")) is not None), default=None)
                if not nt_dated and (t_obs_max is not None and (nt_obs_max is None or t_obs_max >= nt_obs_max)):
                    term_win_lids = {str(r["line_id"]) for r in term_win_rows}
                    for r in term_rows:
                        if str(r["line_id"]) in term_win_lids:
                            r["is_project_active"] = True
                            r["superseded_reason"] = None
                            r["superseded_by_line_id"] = None
                        else:
                            r["is_stage_active"] = False
                            r["is_project_active"] = False
                            r["superseded_reason"] = "same_stage_duplicate"
                            r["superseded_by_line_id"] = term_win_lid
                    for r in non_term_rows:
                        if r["stage"] == "other":
                            r["is_stage_active"] = False
                        r["is_project_active"] = False
                        r["superseded_reason"] = "terminated_or_failed"
                        r["superseded_by_line_id"] = term_win_lid
                    continue
                non_term_has_other = any(r["stage"] == "other" for r in non_term_rows)
                for r in term_rows:
                    if non_term_has_other:
                        r["is_stage_active"] = False
                    r["is_project_active"] = False
                    r["superseded_reason"] = "undated_terminal"
                active_eval_rows = non_term_rows

        _ac_cut = lot_reopen_dt_after_award.get(lk)
        if _ac_cut is not None and not (lk == "1" and len(qualifying_higher_multi_lots) >= 2):
            has_newer_ac = any(
                r["stage"] in ("award", "contract")
                and (dt := _row_valid_pub_dt(r)) is not None
                and dt > _ac_cut
                for r in active_eval_rows
            )
            if not has_newer_ac:
                reopen_rows = [
                    r for r in active_eval_rows
                    if (dt := _row_valid_pub_dt(r)) is not None
                    and dt > _ac_cut
                    and r["stage"] not in ("award", "contract")
                ]
                stale_ac_rows = [
                    r for r in active_eval_rows
                    if r["stage"] in ("award", "contract")
                    and ((dt := _row_valid_pub_dt(r)) is None or dt <= _ac_cut)
                ]
                if reopen_rows and stale_ac_rows and any(_is_post_award_reopen_row(r, _ac_cut) for r in reopen_rows):
                    reopen_rep_lid = str(
                        sorted(reopen_rows, key=lambda x: (-int(x["stage_rank"]), str(x["line_id"])))[0]["line_id"]
                    )
                    reopen_ids = {str(r["line_id"]) for r in reopen_rows}
                    for r in active_eval_rows:
                        if str(r["line_id"]) not in reopen_ids:
                            r["is_project_active"] = False
                            r["superseded_reason"] = "reopened_next_round"
                            r["superseded_by_line_id"] = reopen_rep_lid
                    active_eval_rows = reopen_rows

        has_award_in_lot = any(r["stage"] == "award" for r in active_eval_rows)
        has_substantive_contract_in_lot = any(
            r["stage"] == "contract"
            and (bool(r.get("winner_name")) or _to_dec(r.get("lot_amount_cny")) > 0 or _to_dec(r.get("effective_amount_cny")) > 0)
            for r in active_eval_rows
        )

        def _eff_rank(r: dict) -> int:
            rk = int(r["stage_rank"])
            if r["stage"] == "contract" and has_award_in_lot and not has_substantive_contract_in_lot:
                return 1
            return rk

        fact_lot_keys: dict[str, set[str]] = {}
        for _r in active_stage_lines:
            fact_lot_keys.setdefault(str(_r.get("fact_id") or ""), set()).add(str(_r.get("lot_key_norm") or "1"))

        def _row_fact_lot_count(_r: dict) -> int:
            return max(int(_r.get("fact_lot_count") or 1), len(fact_lot_keys.get(str(_r.get("fact_id") or ""), ())))

        has_multilot_award_in_cluster = any(
            _row_fact_lot_count(r) >= 2 and r["stage"] == "award"
            for r in active_stage_lines
        )
        has_explicit_lot1_award = any(
            r["stage"] == "award"
            and (
                _row_fact_lot_count(r) >= 2
                or _is_explicit_lot1_name(r.get("lot_name"))
                or extract_explicit_lot_key(str(r.get("title") or ""), None, None) == "1"
            )
            for r in active_eval_rows
        )
        # Protect a multi-lot or explicit Lot-1 award from being blindly superseded by an unpartitioned
        # single-lot contract|1 whose winner does not match Lot 1 (route it to Step 2b instead).
        protected_lot1_award_ids: set[str] = set()
        deferred_unlabelled_contract_ids: set[str] = set()
        if lk == "1" and (has_multilot_award_in_cluster or has_explicit_lot1_award):
            ml_lot1_awards = [
                r for r in active_eval_rows
                if r["stage"] == "award"
                and (
                    _row_fact_lot_count(r) >= 2
                    or _is_explicit_lot1_name(r.get("lot_name"))
                    or extract_explicit_lot_key(str(r.get("title") or ""), None, None) == "1"
                )
            ]
            unlab_contracts = [
                r for r in active_eval_rows
                if r["stage"] == "contract"
                and _row_fact_lot_count(r) == 1
                and not _is_explicit_lot1_name(r.get("lot_name"))
            ]
            if ml_lot1_awards and unlab_contracts:
                ml_lot1_winners = {
                    _norm_winner_token(str(r.get("winner_name") or ""))
                    for r in ml_lot1_awards
                    if _norm_winner_token(str(r.get("winner_name") or ""))
                }
                for cr in unlab_contracts:
                    cw = _norm_winner_token(str(cr.get("winner_name") or ""))
                    if cw and ml_lot1_winners and cw not in ml_lot1_winners:
                        deferred_unlabelled_contract_ids.add(str(cr["line_id"]))
                if deferred_unlabelled_contract_ids:
                    protected_lot1_award_ids = {str(r["line_id"]) for r in ml_lot1_awards}

        max_rk = max(
            _eff_rank(r)
            for r in active_eval_rows
            if str(r["line_id"]) not in deferred_unlabelled_contract_ids
        )
        # Disjoint multi-lot guard: if award/contract covers >=2 explicit non-'1' lots across the cluster,
        # supersede an unnamed whole-project lower-stage '1' summary (never suppress explicit Lot 1 like 第1标段).
        if (
            lk == "1"
            and (len(qualifying_higher_multi_lots) >= 2 or sole_higher_alnum_lot)
            and max_rk < 2
            and not any(_is_explicit_lot1_name(r.get("lot_name")) for r in active_eval_rows)
        ):
            first_high_row = sorted(
                (r for r in active_stage_lines if _cross_stage_lot_bucket(r) in qualifying_higher_multi_lots and int(r["stage_rank"]) >= 2),
                key=lambda x: (-int(x["stage_rank"]), str(x["line_id"])),
            )[0]
            for r in active_eval_rows:
                r["is_project_active"] = False
                r["superseded_reason"] = (
                    "reopened_next_round"
                    if str(r.get("notice_type") or "") in ("termination", "failure")
                    else "higher_stage"
                )
                r["superseded_by_line_id"] = str(first_high_row["line_id"])
            for r in term_rows:
                if r.get("superseded_reason") == "reopened_next_round" and not r.get("superseded_by_line_id"):
                    r["superseded_by_line_id"] = str(first_high_row["line_id"])
            continue

        winners = [
            r for r in active_eval_rows
            if _eff_rank(r) == max_rk or str(r["line_id"]) in deferred_unlabelled_contract_ids or str(r["line_id"]) in protected_lot1_award_ids
        ]
        rep_win_lid = str(sorted(winners, key=lambda x: str(x["line_id"]))[0]["line_id"])
        for r in active_eval_rows:
            if (
                _eff_rank(r) == max_rk
                or str(r["line_id"]) in deferred_unlabelled_contract_ids
                or str(r["line_id"]) in protected_lot1_award_ids
            ):
                r["is_project_active"] = True
            else:
                r["is_project_active"] = False
                r["superseded_reason"] = (
                    "reopened_next_round"
                    if str(r.get("notice_type") or "") in ("termination", "failure")
                    else "higher_stage"
                )
                r["superseded_by_line_id"] = rep_win_lid
        for r in term_rows:
            if r.get("superseded_reason") == "reopened_next_round" and not r.get("superseded_by_line_id"):
                r["superseded_by_line_id"] = rep_win_lid

    # Cross-lot project-wide terminal cleanup: supersede all active non-terminal rows across lots
    # when a strictly later project-wide termination/failure (lot='1', no explicit lot in title) ends the project.
    # Also preserves single-lot candidate same-day-or-later termination cleanup.
    active_terms_post = [
        r for r in non_dup
        if r["is_project_active"]
        and r["stage"] == "other"
        and str(r.get("notice_type") or "") in ("termination", "failure")
    ]
    if active_terms_post:
        proj_wide_terms = [
            (dt, r)
            for r in active_terms_post
            if str(r.get("lot_key_norm") or "1") == "1"
            and extract_explicit_lot_key(str(r.get("title") or ""), None, None) is None
            and (dt := _row_valid_pub_dt(r)) is not None
        ]
        if proj_wide_terms:
            max_tdt, rep_term = max(proj_wide_terms, key=lambda x: (x[0], str(x[1]["line_id"])))
            term_lid = str(rep_term["line_id"])
            _cst_tz = timezone(timedelta(hours=8))
            term_title = str(rep_term.get("title") or "")
            term_is_r1 = bool(_FIRST_ROUND_TITLE_RE.search(term_title))
            term_obs = _instant_dt(rep_term.get("observed_at"))
            active_non_terms = [
                r for r in non_dup
                if r["is_project_active"] and r["stage"] in ("tender", "candidate", "award", "contract")
            ]
            has_prior_nt = any(
                (dt := _row_valid_pub_dt(r)) is not None and dt < max_tdt
                for r in active_non_terms
            )
            distinct_non_term_lots = {str(r.get("lot_key_norm") or "1") for r in active_non_terms}
            only_single_lot_cand = (
                not any(r["stage"] in ("award", "contract", "tender") for r in active_non_terms)
                and len(distinct_non_term_lots) == 1
            )
            single_lot_cluster = len(distinct_non_term_lots) == 1
            reopened_by_tender_lid: str | None = None
            for r in active_non_terms:
                r_dt = _row_valid_pub_dt(r)
                r_obs = _instant_dt(r.get("observed_at"))
                if r_dt is None:
                    if r["stage"] in ("candidate", "tender") or (
                        r["stage"] == "award" and (term_obs is None or r_obs is None or r_obs <= term_obs)
                    ):
                        r["is_project_active"] = False
                        r["superseded_reason"] = "terminated_or_failed"
                        r["superseded_by_line_id"] = term_lid
                    continue
                same_cst_day = r_dt.astimezone(_cst_tz).date() == max_tdt.astimezone(_cst_tz).date()
                if same_cst_day and is_higher_rebid_round(str(r.get("title") or ""), term_title):
                    obs_blocked = (
                        r_obs is not None
                        and term_obs is not None
                        and r_obs < term_obs
                        and not term_is_r1
                        and not has_prior_nt
                    )
                    if not obs_blocked:
                        reopened_by_tender_lid = str(r["line_id"])
                        continue
                if (
                    max_tdt > r_dt
                    or (r["stage"] == "candidate" and single_lot_cluster and max_tdt >= r_dt)
                    or (only_single_lot_cand and max_tdt >= r_dt)
                ):
                    r["is_project_active"] = False
                    r["superseded_reason"] = "terminated_or_failed"
                    r["superseded_by_line_id"] = term_lid
            if reopened_by_tender_lid is not None:
                for tr in active_terms_post:
                    tr["is_project_active"] = False
                    tr["superseded_reason"] = "reopened_next_round"
                    tr["superseded_by_line_id"] = reopened_by_tender_lid
        else:
            # Fallback: supersede active matching-base-lot tender/candidate/award rows on a strictly
            # later (or same-day candidate / undated) lot-scoped termination/failure.
            active_candidates_post = [
                r for r in non_dup
                if r["is_project_active"] and r["stage"] in ("tender", "candidate", "award")
            ]
            if active_candidates_post:
                term_dated = [(dt, r) for r in active_terms_post if (dt := _row_valid_pub_dt(r)) is not None]
                if term_dated:
                    max_tdt, rep_term = max(term_dated, key=lambda x: (x[0], str(x[1]["line_id"])))
                    term_lid = str(rep_term["line_id"])
                    rep_term_lk = str(rep_term.get("lot_key_norm") or "1")
                    rep_term_explicit_lot = extract_explicit_lot_key(str(rep_term.get("title") or ""), None, None)
                    rep_term_base = LotKeyCanonicalizer.canonical_lot_key(str(rep_term_explicit_lot)) if rep_term_explicit_lot else rep_term_lk
                    _cst_tz = timezone(timedelta(hours=8))
                    rep_term_title = str(rep_term.get("title") or "")
                    reopened_by_tender_lid = None
                    active_tenders_only = [r for r in active_candidates_post if r["stage"] == "tender"]
                    single_tender_lot = len({str(r.get("lot_key_norm") or "1") for r in active_tenders_only}) == 1
                    has_active_ac = any(r["stage"] in ("award", "candidate") for r in active_candidates_post)
                    for r in active_candidates_post:
                        r_lk = str(r.get("lot_key_norm") or "1")
                        r_tlk = extract_explicit_lot_key(str(r.get("title") or ""), None, None)
                        r_tlk_norm = LotKeyCanonicalizer.canonical_lot_key(r_tlk) if r_tlk else None
                        matches_lot = (
                            r_lk == rep_term_base
                            or r_lk.startswith(f"{rep_term_base}::")
                            or r_lk.startswith(f"{rep_term_base}-")
                            or r_tlk_norm == rep_term_base
                        )
                        if r["stage"] == "tender":
                            if has_active_ac or not single_tender_lot:
                                continue
                            if rep_term_explicit_lot is not None and not matches_lot:
                                continue
                        elif not matches_lot:
                            continue
                        t_dt = _row_valid_pub_dt(r)
                        if t_dt is None:
                            if r["stage"] in ("tender", "candidate"):
                                r["is_project_active"] = False
                                r["superseded_reason"] = "terminated_or_failed"
                                r["superseded_by_line_id"] = term_lid
                            continue
                        same_cst_day = t_dt.astimezone(_cst_tz).date() == max_tdt.astimezone(_cst_tz).date()
                        if same_cst_day and is_higher_rebid_round(str(r.get("title") or ""), rep_term_title):
                            reopened_by_tender_lid = str(r["line_id"])
                            continue
                        if max_tdt > t_dt or (r["stage"] == "candidate" and max_tdt >= t_dt):
                            r["is_project_active"] = False
                            r["superseded_reason"] = "terminated_or_failed"
                            r["superseded_by_line_id"] = term_lid
                    if reopened_by_tender_lid is not None:
                        for tr in active_terms_post:
                            tr["is_project_active"] = False
                            tr["superseded_reason"] = "reopened_next_round"
                            tr["superseded_by_line_id"] = reopened_by_tender_lid

    # Post-Step-2 guard: never leave >1 normal (non-terminal) stage='other' row project-active in one cluster.
    active_other_normal = [
        r for r in non_dup
        if r["is_project_active"]
        and r["stage"] == "other"
        and str(r.get("notice_type") or "") not in ("termination", "failure")
    ]
    if len(active_other_normal) > 1:
        by_other_f: dict[str, list[dict]] = {}
        for r in active_other_normal:
            by_other_f.setdefault(str(r["fact_id"]), []).append(r)
        if len(by_other_f) > 1:
            keep_fid = _best_fact_id(by_other_f)
            keep_lid = str(sorted(by_other_f[keep_fid], key=lambda x: str(x["line_id"]))[0]["line_id"])
            for fid, frows in by_other_f.items():
                if fid == keep_fid:
                    continue
                for r in frows:
                    r["is_project_active"] = False
                    r["is_stage_active"] = False
                    r["superseded_reason"] = "same_stage_duplicate"
                    r["superseded_by_line_id"] = keep_lid

    # Step 2b (W1b-1): Absorb active unpartitioned contract|1 lines whose same-winner amount matches
    # the full sum or a unique subset (size >= 1) of active named award lots in the same cluster.
    from miaoqia.domain_intelligence.domain.project_lot_ledger import ProjectLotLedger
    from miaoqia.domain_intelligence.domain.project_lots import UNPARTITIONED_LOT_KEYS

    _f_lot_keys_2b: dict[str, set[str]] = {}
    for _r in non_dup:
        _f_lot_keys_2b.setdefault(str(_r.get("fact_id") or ""), set()).add(str(_r.get("lot_key_norm") or "1"))
    active_named_awards = [
        r for r in non_dup
        if r["is_project_active"]
        and r["stage"] == "award"
        and (
            str(r.get("lot_key_norm") or "1").strip().lower() not in UNPARTITIONED_LOT_KEYS
            or max(int(r.get("fact_lot_count") or 1), len(_f_lot_keys_2b.get(str(r.get("fact_id") or ""), ()))) >= 2
        )
        and _to_dec(r.get("pro_rata_amount_cny")) > 0
    ]
    if active_named_awards:
        for cr in non_dup:
            if not (cr["is_project_active"] and cr["stage"] == "contract"):
                continue
            cr_lk = str(cr.get("lot_key_norm") or "1").strip().lower()
            if cr_lk not in UNPARTITIONED_LOT_KEYS:
                continue
            cr_win = str(cr.get("winner_name") or "").strip()
            cr_amt = _to_dec(cr.get("pro_rata_amount_cny"))
            if not cr_win or cr_amt <= 0:
                continue
            same_win_awards = [
                ar for ar in active_named_awards
                if str(ar.get("winner_name") or "").strip() == cr_win
            ]
            if not same_win_awards:
                continue
            cand_lids = [str(ar["line_id"]) for ar in same_win_awards]
            amt_map = {str(ar["line_id"]): _to_dec(ar.get("pro_rata_amount_cny")) for ar in same_win_awards}
            if len(same_win_awards) == 1:
                from miaoqia.domain_intelligence.domain.project_lot_ledger import _within_tolerance
                if not _within_tolerance(cr_amt, amt_map[cand_lids[0]]):
                    continue
                absorbed = cand_lids
            else:
                absorbed = ProjectLotLedger.match_unnumbered_contract_to_lots(
                    notice_type="contract",
                    notice_amount=cr_amt,
                    candidate_lot_keys=cand_lids,
                    lot_award_amounts=amt_map,
                )
            if absorbed:
                cr["is_project_active"] = False
                cr["superseded_reason"] = "absorbed_by_named_lot"
                cr["superseded_by_line_id"] = absorbed[0]

    if non_dup and not any(r["is_project_active"] for r in non_dup):
        # Defensive safety net: never leave a non-dup cluster with 0 project-active lines.
        for r in active_stage_lines or non_dup:
            r["is_project_active"] = True
            if r["superseded_reason"] == "higher_stage":
                r["superseded_reason"] = None
                r["superseded_by_line_id"] = None

    # Step 3: Preserve independent tender budgets across cross-stage outcome supersession (1 row/lot only).
    tender_budget_rows = [
        r for r in non_dup
        if r["is_stage_active"]
        and r["stage"] == "tender"
        and r.get("is_lead", True)
        and (_to_dec(r.get("budget_cny")) > 0 or _to_dec(r.get("max_price_cny")) > 0)
    ]
    if tender_budget_rows:
        for r in tender_budget_rows:
            r["is_budget_active"] = True
    else:
        seen_budget_fids: set[str] = set()
        for r in sorted((x for x in non_dup if x["is_project_active"]), key=lambda x: str(x["line_id"])):
            fid = str(r["fact_id"])
            if fid in seen_budget_fids:
                continue
            if r.get("is_lead", True) and (_to_dec(r.get("budget_cny")) > 0 or _to_dec(r.get("max_price_cny")) > 0):
                r["is_budget_active"] = True
                seen_budget_fids.add(fid)

    return out
