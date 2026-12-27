"""Reconcile current owner versions into a minimal public discovery DTO."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
import json
import re
import time

from sqlalchemy import text

from miaoqia.acquisition.api import ID as SOURCE_ID
from miaoqia.evidence.api import ProvenanceIntegrityError, Unbound
from miaoqia.kernel import outbox, payloads
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.derivation import fingerprint

from ..api import FACT_RETRACTED, FACT_UPSERTED
from ..api.search_projection import DiscoveryDecision, InvalidProjectionEvent, ProjectionUnavailable
from ..domain.award_lines import (
    _split_dec,
    extract_award_brand_lines,
    extract_award_lines,
)
from ..domain.project_ledger_reducer import (
    ProjectLedgerReducer,
    apply_reduced_project_to_award_lines,
    notice_fact_to_ledger_record,
)
from ..domain.brand_attribution import resolve_exact_brands_for_winner
from ..domain.clustering import project_stage_rank
from ..domain.notice_projection import (
    TERMINAL_DEADLINE_NOTICE_TYPES,
    TERMINAL_PROJECT_STAGES,
    _instant_dt,
    collapsed_project_notice_count,
    derive_fallback_project_stage,
    derive_notice_sme_reserved,
    derive_project_effective_amount_cny,
    derive_project_effective_deadlines,
    effective_region_code,
    extract_search_metadata_fields,
    has_junk_project_code,
    is_junk_project_code,
    resolve_cluster_finer_region,
    resolve_effective_published_at,
    sanitize_published_at,
)
from . import requirements
from .search_enrichments import fetch_notice_search_enrichments, overlay_notice_enrichments

DOMAIN = "INF-PROC"
KINDS = {"tendering.notice": ("notice", "ntc"), "tendering.procurement_project": ("fact", "pp")}
RIGHTS_CHANGED = "acquisition.source.rights_changed.v1"
EVENT_SOURCES = {
    FACT_UPSERTED: "domain-intelligence",
    FACT_RETRACTED: "domain-intelligence",
    RIGHTS_CHANGED: "acquisition",
    "evidence.snapshot.created.v1": "evidence",
    "evidence.extraction.revised.v1": "evidence",
    "evidence.extraction.retracted.v1": "evidence",
    "evidence.enrichment.completed.v1": "evidence",
    "evidence.enricher.promoted.v1": "evidence",
    "entity.entity.created.v1": "entity-graph",
    "entity.entity.updated.v1": "entity-graph",
    "entity.merge.applied.v1": "entity-graph",
    "entity.merge.reverted.v1": "entity-graph",
}
MAX_BATCH = 32
_FACT_ID = re.compile(r"(ntc|pp)_[0-9A-HJKMNP-TV-Z]{26}")
_CURRENT = """
SELECT f.id, f.object_type, f.current_version, f.source_key, v.content
FROM dom_facts f JOIN dom_fact_versions v ON (v.fact_id,v.version) = (f.id,f.current_version)
"""
_TYPES = tuple(KINDS)


@lru_cache
def _validator(name):
    return payloads.validator(name, {})


def _event(value):
    try:
        outbox.validate(value)
    except outbox.InvalidEnvelope as exc:
        raise InvalidProjectionEvent("invalid CloudEvent envelope") from exc
    name = value["type"]
    producer = EVENT_SOURCES.get(name)
    if producer is None or value["miaoqiazone"] != "public" or value["source"] != f"miaoqia/{producer}":
        raise InvalidProjectionEvent("unexpected projection event producer or scope")
    data = value["data"]
    if not _validator(name).is_valid(data):
        raise InvalidProjectionEvent("invalid projection event payload")
    subject_field = {FACT_UPSERTED: "fact_id", FACT_RETRACTED: "fact_id", RIGHTS_CHANGED: "source_id"}.get(name)
    if subject_field and value.get("subject") != data[subject_field]:
        raise InvalidProjectionEvent("owner event subject mismatch")
    return name, data


def _kind(object_type, fact_id):
    kind, prefix = KINDS[object_type]
    match = _FACT_ID.fullmatch(fact_id)
    if match is None or match[1] != prefix:
        raise InvalidProjectionEvent("fact type and identity mismatch")
    return kind


def _sources_from_closure(fact, closure_or_exc):
    if fact["classification"] != "public":
        return frozenset()
    if isinstance(closure_or_exc, Unbound):
        return frozenset()
    if isinstance(closure_or_exc, Exception):
        raise closure_or_exc
    closure = closure_or_exc
    # Pure public source input only. References and derivations with special tags
    # require a separately reviewed discovery contract.
    if closure.references or not 1 <= len(closure.sources) <= 64 or not closure.dependencies:
        return frozenset()
    if any(not SOURCE_ID.fullmatch(g.source_id) or g.tags != (f"public:{g.source_id}",) for g in closure.sources):
        return frozenset()
    sources = frozenset(g.source_id for g in closure.sources)
    if sorted(fact["rights_tags"]) != sorted(f"public:{source}" for source in sources):
        raise ProjectionUnavailable("fact metadata disagrees with its source closure")
    return sources


def _sources(conn, fact):
    if fact["classification"] != "public":
        return frozenset()
    try:
        closure = requirements.read(conn, fact)
    except Unbound:
        return frozenset()
    return _sources_from_closure(fact, closure)


def _sources_batch(conn, facts):
    public_facts = [f for f in facts if f["classification"] == "public"]
    closures = requirements.read_batch(conn, public_facts)
    out = {}
    for f in facts:
        if f["classification"] != "public":
            out[(f["id"], int(f["version"]))] = frozenset()
        else:
            key = (f["id"], int(f["version"]))
            out[key] = _sources_from_closure(f, closures[key])
    return out


def _wrapped(fact, field, key="value"):
    return fact.get(field, {}).get(key)


def _chunk_metadata(fact, *, current_notice: dict | None = None, source_key: str | None = None):
    """Minimal metadata matching contracts/apis/data-api/openapi.yaml NoticeChunkReadMetadata."""
    fields = {}
    identifiers = [fact["id"]]
    for value in (_wrapped(fact, "notice_code"), _wrapped(fact, "project_code")):
        if value and value not in identifiers:
            identifiers.append(value)
    fields["identifiers"] = identifiers
    for key, value in (
        ("title", _wrapped(fact, "title")),
        ("notice_type", fact.get("notice_type")),
        ("region", effective_region_code(fact, source_key=source_key)),
    ):
        if value:
            fields[key] = value
    # The project's first_published_at is a different field from the notice's publication.
    obs_raw = fact.get("observed_at")
    obs_dt = None
    if isinstance(obs_raw, str) and obs_raw.strip():
        obs_dt = datetime.fromisoformat(obs_raw.strip().replace("Z", "+00:00"))
        if obs_dt.tzinfo is None:
            raise ProjectionUnavailable("stored observation time lacks timezone")
    published = _wrapped(fact, "published_at")
    body_pub_dt = None
    if published:
        body_pub_dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
        if body_pub_dt.tzinfo is None:
            raise ProjectionUnavailable("stored publication time lacks timezone")
    if isinstance(fact.get("id"), str) and fact["id"].startswith("ntc_"):
        cn_pub = current_notice.get("published_at") if isinstance(current_notice, dict) else None
        cn_src = current_notice.get("published_at_source") if isinstance(current_notice, dict) else None
        cn_est = current_notice.get("published_at_estimated") if isinstance(current_notice, dict) else None
        cn_first_obs = current_notice.get("first_observed_at") if isinstance(current_notice, dict) else None
        if isinstance(cn_pub, datetime) and cn_pub.tzinfo is not None and isinstance(cn_src, str) and cn_src:
            eff_pub_dt, pub_source, pub_est = cn_pub, cn_src, bool(cn_est)
        else:
            eff_pub_dt, pub_source, pub_est = resolve_effective_published_at(body_pub_dt, None, cn_first_obs, obs_dt)
        if eff_pub_dt is not None:
            fields["published_at"] = eff_pub_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            fields["_published_at_source"] = pub_source
            fields["_published_at_estimated"] = pub_est
    elif body_pub_dt is not None:
        dt = sanitize_published_at(body_pub_dt, obs_dt)
        if dt is not None:
            fields["published_at"] = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return fields


def _metadata(fact, *, current_notice: dict | None = None, source_key: str | None = None):
    fields = _chunk_metadata(fact, current_notice=current_notice, source_key=source_key)
    pub_source = fields.pop("_published_at_source", None)
    pub_est = fields.pop("_published_at_estimated", None)
    if isinstance(pub_source, str) and pub_source:
        fields["published_at_source"] = pub_source
    if isinstance(pub_est, bool):
        fields["published_at_estimated"] = pub_est
    obs = fact.get("observed_at")
    if isinstance(obs, str) and obs.strip():
        dt = datetime.fromisoformat(obs.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ProjectionUnavailable("stored observation time lacks timezone")
        fields["observed_at"] = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    cn_source_id = current_notice.get("source_id") if isinstance(current_notice, dict) else None
    extracted = extract_search_metadata_fields(fact, source_id=cn_source_id if isinstance(cn_source_id, str) else None)
    identifiers = list(fields["identifiers"])
    for value in extracted.pop("extra_identifiers", ()):
        if value and value not in identifiers:
            identifiers.append(value)
    fields["identifiers"] = identifiers[:65]
    for ts_key in ("bid_submission_at", "doc_obtain_end_at"):
        ts_val = extracted.pop(ts_key, None)
        if ts_val is not None:
            fields[ts_key] = ts_val.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    fields.update(extracted)
    return fields


_MAX_PROJECTION_AMOUNT_CNY = Decimal("50000000000")


def _safe_float_cny(val: object) -> float | None:
    if val is None:
        return None
    try:
        dec = val if isinstance(val, Decimal) else Decimal(str(val))
    except Exception:
        return None
    if dec < 0 or dec > _MAX_PROJECTION_AMOUNT_CNY:
        return None
    return float(dec.quantize(Decimal("0.01")))


def _line_fact_with_defaults(fact: dict, cur_pub: object = None) -> dict:
    if fact.get("notice_type") and fact.get("observed_at") and fact.get("recorded_at"):
        return fact
    fallback_ts = (
        cur_pub.isoformat()
        if isinstance(cur_pub, datetime)
        else datetime(1970, 1, 1, tzinfo=timezone.utc).isoformat()
    )
    return {
        **fact,
        "notice_type": fact.get("notice_type") or "tender",
        "observed_at": fact.get("observed_at") or fallback_ts,
        "recorded_at": fact.get("recorded_at") or fallback_ts,
    }


def _cluster_stage_from_award_lines(
    rows: list[dict],
    approved_sources: frozenset[str],
    *,
    allow_row_project_stage: bool = True,
) -> str | None:
    best_stage: str | None = None
    best_key: tuple[int, int] = (0, 0)
    for r in rows:
        sid = str(r.get("source_id") or "")
        if sid and sid not in approved_sources:
            continue
        fallback_stage = _STAGE_FROM_NOTICE_TYPE.get(str(r.get("notice_type") or "").strip(), "announced")
        cands = (
            (r.get("project_stage"), fallback_stage)
            if allow_row_project_stage or not r.get("project_id")
            else (fallback_stage,)
        )
        for cand in cands:
            if isinstance(cand, str):
                cand_key = (project_stage_rank(cand), 1 if cand == "awarded" else 0)
                if cand_key > best_key:
                    best_key = cand_key
                    best_stage = cand
    return best_stage


_STAGE_FROM_NOTICE_TYPE = {
    "contract": "contracted",
    "award": "awarded",
    "candidate": "candidate_published",
    "amendment": "amended",
    "clarification": "amended",
    "termination": "terminated",
    "failure": "terminated",
    "intent": "intent",
}


def _build_two_grain_search_entries(
    fact_lines: list[dict],
    fact_brand_lines: list[dict],
    *,
    root_effective_amount_cny: object = None,
) -> dict:
    """Build dedup_roles, active_*_cny totals, and active-only nested entries from Two-Grain lines."""
    roles: list[str] = []
    if any(bool(r.get("is_project_active")) for r in fact_lines):
        roles.append("cluster_rep")
    if any(bool(r.get("is_stage_active")) for r in fact_lines):
        roles.append("stage_rep")
    if any(bool(r.get("is_budget_active")) for r in fact_lines):
        roles.append("budget_active")
    out: dict = {"dedup_roles": sorted(roles)}

    # Root-level active non-double-counted amounts for partially superseded multi-lot notices (Step 2 P1-2).
    act_aw_vals = [
        Decimal(str(r["pro_rata_amount_cny"]))
        for r in fact_lines
        if bool(r.get("is_project_active")) and r.get("stage") in ("award", "contract") and r.get("pro_rata_amount_cny") is not None
    ]
    if act_aw_vals and (fv := _safe_float_cny(sum(act_aw_vals, Decimal(0)))) is not None:
        out["active_award_amount_cny"] = fv

    has_partial_supersession = (
        any(bool(r.get("is_project_active")) for r in fact_lines)
        and any(not bool(r.get("is_project_active")) for r in fact_lines)
    )
    act_eff_vals = [
        Decimal(str(r["effective_amount_cny"]))
        for r in fact_lines
        if bool(r.get("is_project_active")) and r.get("effective_amount_cny") is not None
    ]
    if has_partial_supersession and act_eff_vals and (fv := _safe_float_cny(sum(act_eff_vals, Decimal(0)))) is not None:
        out["active_effective_amount_cny"] = fv
    elif not has_partial_supersession and root_effective_amount_cny is not None and (fv := _safe_float_cny(root_effective_amount_cny)) is not None:
        out["active_effective_amount_cny"] = fv
    elif act_eff_vals and (fv := _safe_float_cny(sum(act_eff_vals, Decimal(0)))) is not None:
        out["active_effective_amount_cny"] = fv

    act_bud_vals = [
        Decimal(str(r["budget_cny"]))
        for r in fact_lines
        if bool(r.get("is_budget_active")) and r.get("budget_cny") is not None
    ]
    if act_bud_vals and (fv := _safe_float_cny(sum(act_bud_vals, Decimal(0)))) is not None:
        out["active_budget_cny"] = fv

    act_mp_vals = [
        Decimal(str(r["max_price_cny"]))
        for r in fact_lines
        if bool(r.get("is_budget_active")) and r.get("max_price_cny") is not None
    ]
    if act_mp_vals and (fv := _safe_float_cny(sum(act_mp_vals, Decimal(0)))) is not None:
        out["active_max_price_cny"] = fv

    # Prune dead winner rows: only project-active or stage-active winners are ever queried in OpenSearch.
    raw_winner_rows = [
        r for r in fact_lines
        if (bool(r.get("is_project_active")) or bool(r.get("is_stage_active")))
        and r.get("stage") in ("award", "contract")
        and r.get("winner_role") in ("winner", "consortium_member", "supplier")
        and isinstance(r.get("winner_name"), str)
        and r["winner_name"].strip()
    ]
    lot_win_counts: dict[str, int] = {}
    for r in raw_winner_rows:
        lk = str(r.get("lot_key_norm") or "1")
        lot_win_counts[lk] = lot_win_counts.get(lk, 0) + 1
    lot_budget_totals: dict[str, Decimal] = {}
    lot_max_price_totals: dict[str, Decimal] = {}
    for r in fact_lines:
        lk = str(r.get("lot_key_norm") or "1")
        if r.get("budget_cny") is not None:
            lot_budget_totals[lk] = lot_budget_totals.get(lk, Decimal(0)) + Decimal(str(r["budget_cny"]))
        if r.get("max_price_cny") is not None:
            lot_max_price_totals[lk] = lot_max_price_totals.get(lk, Decimal(0)) + Decimal(str(r["max_price_cny"]))

    raw_winner_rows.sort(
        key=lambda r: (
            str(r.get("lot_key_norm") or "1"),
            0 if r.get("is_lead", True) else 1,
            -float(r.get("pro_rata_amount_cny") or 0),
            str(r.get("winner_name") or ""),
            str(r.get("line_id") or ""),
        )
    )
    lot_budget_shares: dict[str, list[Decimal]] = {
        lk: _split_dec(tot, cnt)
        for lk, tot in lot_budget_totals.items()
        if (cnt := lot_win_counts.get(lk, 0)) > 0 and tot > 0
    }
    lot_max_shares: dict[str, list[Decimal]] = {
        lk: _split_dec(tot, cnt)
        for lk, tot in lot_max_price_totals.items()
        if (cnt := lot_win_counts.get(lk, 0)) > 0 and tot > 0
    }
    lot_win_pos: dict[str, int] = {}
    winner_entries: list[dict] = []
    for r in raw_winner_rows[:64]:
        lk = str(r.get("lot_key_norm") or "1")
        idx_in_lot = lot_win_pos.get(lk, 0)
        lot_win_pos[lk] = idx_in_lot + 1
        c_size = max(1, int(r.get("consortium_size") or 1))
        is_lead = bool(r.get("is_lead", True))
        c_role = "solo" if c_size <= 1 else ("lead" if is_lead else "member")
        entry: dict = {
            "winner_name": str(r["winner_name"]).strip()[:512],
            "winner_role": str(r.get("winner_role") or "winner"),
            "consortium_role": c_role,
            "is_lead": is_lead,
            "consortium_size": c_size,
            "lot_key_norm": lk[:256],
            "stage": str(r.get("stage")),
            "is_project_active": bool(r.get("is_project_active")),
            "is_stage_active": bool(r.get("is_stage_active")),
        }
        woid = r.get("winner_org_id")
        if isinstance(woid, str) and woid:
            entry["winner_org_id"] = woid[:128]
        for k in ("full_lot_award_cny", "pro_rata_amount_cny"):
            if (fv := _safe_float_cny(r.get(k))) is not None:
                entry[k] = fv
        if lk in lot_budget_shares and idx_in_lot < len(lot_budget_shares[lk]):
            if (fv := _safe_float_cny(lot_budget_shares[lk][idx_in_lot])) is not None:
                entry["budget_cny"] = fv
        if lk in lot_max_shares and idx_in_lot < len(lot_max_shares[lk]):
            if (fv := _safe_float_cny(lot_max_shares[lk][idx_in_lot])) is not None:
                entry["max_price_cny"] = fv
        exact_brands = resolve_exact_brands_for_winner(r, fact_brand_lines)
        if exact_brands:
            entry["brands"] = exact_brands[:8]
        winner_entries.append(entry)
    if winner_entries:
        out["winner_entries"] = winner_entries

    # Buyer entities: collect ordered distinct buyers (capped at 16) and split non-duplicating lot sums 1/K per ACTIVE activity group.
    buyer_pairs: list[tuple[str, str | None]] = []
    seen_buyers: set[str] = set()
    for r in fact_lines:
        b_names = r.get("buyer_names") or ()
        b_oids = r.get("buyer_org_ids") or ()
        if b_names:
            for idx, bn in enumerate(b_names):
                if not isinstance(bn, str) or not bn.strip():
                    continue
                bn_clean = bn.strip()[:512]
                boid = b_oids[idx] if idx < len(b_oids) and isinstance(b_oids[idx], str) and b_oids[idx] else None
                bkey = boid or bn_clean.lower()
                if bkey not in seen_buyers:
                    seen_buyers.add(bkey)
                    buyer_pairs.append((bn_clean, boid))
                    if len(buyer_pairs) >= 16:
                        break
        elif isinstance(r.get("buyer_name"), str) and r["buyer_name"].strip():
            bn_clean = r["buyer_name"].strip()[:512]
            boid = r.get("buyer_org_id") if isinstance(r.get("buyer_org_id"), str) and r["buyer_org_id"] else None
            bkey = boid or bn_clean.lower()
            if bkey not in seen_buyers:
                seen_buyers.add(bkey)
                buyer_pairs.append((bn_clean, boid))
        if len(buyer_pairs) >= 16:
            break

    if buyer_pairs:
        out["buyers"] = [bn for bn, _ in buyer_pairs]
        k_buyers = len(buyer_pairs)
        grouped_lines: dict[tuple[bool, bool, bool], list[dict]] = {}
        for r in fact_lines:
            pa = bool(r.get("is_project_active"))
            sa = bool(r.get("is_stage_active"))
            ba = bool(r.get("is_budget_active"))
            if not (pa or sa or ba):
                continue
            grouped_lines.setdefault((pa, sa, ba), []).append(r)
        ordered_groups = sorted(
            grouped_lines.items(),
            key=lambda kv: (not kv[0][0], not kv[0][1], not kv[0][2]),
        )
        buyer_entities: list[dict] = []
        for (pa, sa, ba), grp_rows in ordered_groups:
            if len(buyer_entities) >= 64:
                break
            has_b = any(r.get("budget_cny") is not None for r in grp_rows)
            has_mp = any(r.get("max_price_cny") is not None for r in grp_rows)
            has_aw = any(r.get("stage") in ("award", "contract") and r.get("pro_rata_amount_cny") is not None for r in grp_rows)
            has_eff = any(r.get("effective_amount_cny") is not None for r in grp_rows)
            has_cr1 = any(r.get("candidate_rank1_amount_cny") is not None for r in grp_rows)

            b_shares = _split_dec(sum((Decimal(str(r["budget_cny"])) for r in grp_rows if r.get("budget_cny") is not None), Decimal(0)), k_buyers) if has_b else None
            mp_shares = _split_dec(sum((Decimal(str(r["max_price_cny"])) for r in grp_rows if r.get("max_price_cny") is not None), Decimal(0)), k_buyers) if has_mp else None
            aw_shares = _split_dec(sum((Decimal(str(r["pro_rata_amount_cny"])) for r in grp_rows if r.get("stage") in ("award", "contract") and r.get("pro_rata_amount_cny") is not None), Decimal(0)), k_buyers) if has_aw else None
            eff_shares = _split_dec(sum((Decimal(str(r["effective_amount_cny"])) for r in grp_rows if r.get("effective_amount_cny") is not None), Decimal(0)), k_buyers) if has_eff else None
            cr1_shares = _split_dec(sum((Decimal(str(r["candidate_rank1_amount_cny"])) for r in grp_rows if r.get("candidate_rank1_amount_cny") is not None), Decimal(0)), k_buyers) if has_cr1 else None

            for b_idx, (b_name, b_oid) in enumerate(buyer_pairs):
                if len(buyer_entities) >= 64:
                    break
                be: dict = {
                    "buyer_name": b_name,
                    "is_project_active": pa,
                    "is_stage_active": sa,
                    "is_budget_active": ba,
                }
                if b_oid:
                    be["buyer_org_id"] = b_oid[:128]
                for fld, shares in (
                    ("budget_cny", b_shares),
                    ("max_price_cny", mp_shares),
                    ("award_amount_cny", aw_shares),
                    ("effective_amount_cny", eff_shares),
                    ("candidate_rank1_amount_cny", cr1_shares),
                ):
                    if shares is not None and (fv := _safe_float_cny(shares[b_idx])) is not None:
                        be[fld] = fv
                buyer_entities.append(be)
        if buyer_entities:
            out["buyer_entities"] = buyer_entities

    # Brand entries: aggregate ONLY active dom_award_brand_lines (prune dead inactive rows from Lucene).
    brand_groups: dict[tuple[str, str, bool, bool, bool], dict[str, Decimal]] = {}
    for br in fact_brand_lines:
        pa = bool(br.get("is_project_active"))
        sa = bool(br.get("is_stage_active"))
        ba = bool(br.get("is_budget_active"))
        if not (pa or sa or ba):
            continue
        b_name = str(br.get("brand") or "").strip()[:256]
        if not b_name:
            continue
        basis = str(br.get("attribution_basis") or "equal_split")
        bkey = (b_name, basis, pa, sa, ba)
        acc = brand_groups.setdefault(bkey, {})
        for fld in ("budget_cny", "max_price_cny", "award_amount_cny", "effective_amount_cny", "candidate_rank1_amount_cny"):
            if br.get(fld) is not None:
                acc[fld] = acc.get(fld, Decimal(0)) + Decimal(str(br[fld]))
    brand_entries: list[dict] = []
    for (b_name, basis, pa, sa, ba), acc in sorted(brand_groups.items(), key=lambda kv: (not kv[0][2], not kv[0][3], not kv[0][4], kv[0][0]))[:16]:
        ent: dict = {
            "brand": b_name,
            "attribution_basis": basis,
            "is_project_active": pa,
            "is_stage_active": sa,
            "is_budget_active": ba,
        }
        for fld, tot in acc.items():
            if (fv := _safe_float_cny(tot)) is not None:
                ent[fld] = fv
        brand_entries.append(ent)
    if brand_entries:
        out["brand_entries"] = brand_entries
    return out


def _budget(conn, deadline):
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0:
        raise ProjectionUnavailable("projection deadline")
    conn.execute(
        text("SELECT set_config('statement_timeout', :ms, true), "
             "set_config('idle_in_transaction_session_timeout', :ms, true)"),
        {"ms": str(remaining)},
    )


@dataclass
class Prepared:
    mutations: list[dict]
    owner: "Projection"
    versions: dict
    revisions: dict
    source_ids: frozenset[str]
    decision: DiscoveryDecision | None
    next_after: str | None = None

    def confirm(self, *, deadline):
        if self.decision is not None:
            self.owner.confirm(self, deadline=deadline)


class Projection:
    def __init__(self, database, policy, *, notice_chunks=None):
        self.database = database
        self.policy = policy
        self.notice_chunks = notice_chunks

    @property
    def page_size(self):
        # Opening one normalized notice can expand a fact into twelve chunks.
        return 1 if self.notice_chunks is not None else MAX_BATCH

    def _decide(self, source_ids, deadline):
        decision = self.policy.resolve(source_ids, deadline=deadline)
        if (
            not isinstance(decision, DiscoveryDecision)
            or type(decision.epoch) is not int or decision.epoch < 0
            or not isinstance(decision.approved, frozenset)
            or not decision.approved <= source_ids
        ):
            raise ProjectionUnavailable("invalid discovery policy decision")
        return decision

    def prepare(self, event, *, deadline, after=""):
        name, data = _event(event)
        if after and not (
            (name == RIGHTS_CHANGED or (name == FACT_UPSERTED and data.get("object_type") in ("tendering.procurement_project", "tendering.notice")))
            and _FACT_ID.fullmatch(after)
        ):
            raise InvalidProjectionEvent("invalid source refresh continuation")
        if name not in (FACT_UPSERTED, FACT_RETRACTED, RIGHTS_CHANGED):
            # These registered event families do not own notice/project revisions.
            return Prepared([], self, {}, {}, frozenset(), None)
        with self.database.tx() as conn:
            if name in (FACT_UPSERTED, FACT_RETRACTED):
                fact_id = data["fact_id"]
                if not isinstance(fact_id, str) or not _FACT_ID.fullmatch(fact_id):
                    # Unsupported object types may have other prefixes; validate via _for_fact after shared lock.
                    self._lock_facts(conn, (), deadline)
                    return self._prepare(conn, self._for_fact(conn, data, is_retraction=(name == FACT_RETRACTED)), deadline)
                if name == FACT_RETRACTED:
                    self._lock_facts(conn, (fact_id,), deadline)
                    return self._prepare(conn, self._for_fact(conn, data, is_retraction=True), deadline)
                if fact_id.startswith("pp_") and data.get("object_type") == "tendering.procurement_project":
                    return self._prepare_project_upsert(conn, data, after, deadline)
                if fact_id.startswith("ntc_") and data.get("object_type") == "tendering.notice":
                    return self._prepare_notice_upsert(conn, data, after, deadline)
                self._lock_facts(conn, (fact_id,), deadline)
                return self._prepare(conn, self._for_fact(conn, data), deadline)
            self._lock_global(conn, deadline)
            source_id = data["source_id"]
            trigger = self._decide(frozenset({source_id}), deadline)
            if trigger.epoch < data["rights_version"]:
                raise ProjectionUnavailable("current rights have not caught up with the event")
            page_size = self.page_size
            rows = self._for_source(conn, source_id, after=after, include_new=source_id in trigger.approved)
            prepared = self._prepare(conn, rows[:page_size], deadline, trigger=(source_id, trigger))
            if len(rows) > page_size:
                prepared.next_after = rows[page_size - 1]["id"]
            return prepared

    def prepare_snapshot_page(self, handles, *, deadline):
        if not isinstance(handles, list) or not 1 <= len(handles) <= self.page_size:
            raise ValueError("snapshot page requires a bounded list of fixed handles")
        expected = {}
        for handle in handles:
            if not isinstance(handle, dict) or set(handle) != {"id", "version"}:
                raise ValueError("invalid snapshot handle")
            fact_id, version = handle["id"], handle["version"]
            if (not isinstance(fact_id, str) or not _FACT_ID.fullmatch(fact_id)
                    or type(version) is not int or not 1 <= version < 2**31 or fact_id in expected):
                raise ValueError("invalid or repeated snapshot handle")
            expected[fact_id] = version
        with self.database.tx() as conn:
            self._lock_facts(conn, sorted(expected), deadline)
            rows = conn.execute(
                text(_CURRENT + " WHERE f.id=ANY(:ids) AND f.info_domain=:domain "
                     'AND f.object_type=ANY(:types) ORDER BY f.id COLLATE "C"'),
                {"ids": sorted(expected), "domain": DOMAIN, "types": list(_TYPES)},
            ).mappings().all()
            if {r["id"]: r["current_version"] for r in rows} != expected:
                raise ProjectionUnavailable("snapshot page no longer matches the current fixed versions")
            return self._prepare(conn, rows, deadline)

    def _lock_global(self, conn, deadline):
        _budget(conn, deadline)
        # Exclusive global lock for source-wide RIGHTS_CHANGED sweeps so no concurrent
        # per-fact export can commit stale rights revisions across the transition.
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('dom.public-search-projection'), 0)"))
        _budget(conn, deadline)

    def _lock_facts(self, conn, fact_ids, deadline):
        _budget(conn, deadline)
        # Lock-order DAG: shared global lock FIRST (blocks only against exclusive RIGHTS_CHANGED),
        # then exclusive per-fact lock(s) in ascending integer hash order (DISTINCT k ORDER BY k),
        # guaranteeing deadlock freedom even under 32-bit hashtext collisions and using 1 round-trip.
        conn.execute(text("SELECT pg_advisory_xact_lock_shared(hashtext('dom.public-search-projection'), 0)"))
        unique_ids = sorted(set(fact_ids))
        if unique_ids:
            _budget(conn, deadline)
            conn.execute(
                text("""
                    SELECT pg_advisory_xact_lock(hashtext('dom.public-search-projection:fact'), k)
                    FROM (
                        SELECT DISTINCT hashtext(id) AS k
                        FROM unnest(CAST(:ids AS text[])) AS id
                        ORDER BY k
                    ) AS keys
                """),
                {"ids": unique_ids},
            )
        _budget(conn, deadline)

    def _prepare_project_upsert(self, conn, data, after, deadline):
        fact_id = data["fact_id"]
        fact_version = data["fact_version"]
        dep_ids = conn.execute(
            text("""SELECT notice_id FROM dom_project_dependencies
                    WHERE project_id = :pid AND project_version = :ver"""),
            {"pid": fact_id, "ver": fact_version},
        ).scalars().all()
        same_tx_singleton = False
        if after == "" and fact_version == 1 and len(dep_ids) == 1:
            same_tx_singleton = bool(conn.execute(
                text("""
                    SELECT EXISTS (
                        SELECT 1 FROM dom_fact_versions vp
                        JOIN dom_fact_versions vn ON vn.fact_id = :nid AND vn.version = 1
                        JOIN dom_facts fn ON fn.id = :nid
                        JOIN dom_notice_links nl
                          ON nl.notice_id = :nid
                         AND nl.notice_version = 1
                         AND nl.project_id = :pid
                         AND nl.status = 'confirmed'
                        WHERE vp.fact_id = :pid
                          AND vp.version = 1
                          AND fn.current_version = 1
                          AND vp.revision_ref = vn.revision_ref
                          AND vp.snapshot_ref = vn.snapshot_ref
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_notice_link_resolutions r
                              WHERE r.notice_id = :nid AND r.project_id = :pid AND r.status = 'confirmed'
                          )
                    )
                """),
                {"pid": fact_id, "nid": dep_ids[0]},
            ).scalar_one())
        if after == "" and fact_version == 1 and (not dep_ids or same_tx_singleton):
            self._lock_facts(conn, (fact_id,), deadline)
            return self._prepare(conn, self._for_fact(conn, data), deadline)

        all_ids = sorted({fact_id, *(nid for nid in dep_ids if isinstance(nid, str) and _FACT_ID.fullmatch(nid))})
        remaining = [fid for fid in all_ids if fid > after]
        page_size = self.page_size
        page_ids = remaining[:page_size]
        next_after = page_ids[-1] if len(remaining) > page_size else None

        self._lock_facts(conn, sorted({fact_id, *page_ids}), deadline)
        pp_rows = self._for_fact(conn, data)
        if not pp_rows:
            return self._prepare(conn, [], deadline)
        pp_fact = pp_rows[0]["content"]
        try:
            pp_sources = _sources(conn, pp_fact)
        except ProvenanceIntegrityError as exc:
            raise ProjectionUnavailable("fixed source closure is inconsistent") from exc
        pp_live = bool(pp_sources and pp_sources <= self._decide(pp_sources, deadline).approved)
        if not pp_live:
            if after == "":
                return self._prepare(conn, pp_rows, deadline)
            return self._prepare(conn, [], deadline)

        rows = conn.execute(
            text(_CURRENT + ' WHERE f.id=ANY(:ids) AND f.info_domain=:domain '
                 'AND f.object_type=ANY(:types) ORDER BY f.id COLLATE "C"'),
            {"ids": page_ids, "domain": DOMAIN, "types": list(_TYPES)},
        ).mappings().all()
        prepared = self._prepare(conn, rows, deadline)
        if next_after is not None:
            prepared.next_after = next_after
        return prepared

    def _prepare_notice_upsert(self, conn, data, after, deadline):
        fact_id = data["fact_id"]
        sibling_ids = conn.execute(
            text("""
                SELECT m2.fact_id
                FROM dom_project_cluster_members m1
                JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id
                WHERE m1.fact_id = :fid
            """),
            {"fid": fact_id},
        ).scalars().all()
        if after == "" and len(sibling_ids) <= 1:
            self._lock_facts(conn, (fact_id,), deadline)
            return self._prepare(conn, self._for_fact(conn, data), deadline)

        all_ids = sorted({fact_id, *(sid for sid in sibling_ids if isinstance(sid, str) and _FACT_ID.fullmatch(sid))})
        remaining = [fid for fid in all_ids if fid > after]
        page_size = self.page_size
        page_ids = remaining[:page_size]
        next_after = page_ids[-1] if len(remaining) > page_size else None

        self._lock_facts(conn, sorted({fact_id, *page_ids}), deadline)
        self_rows = self._for_fact(conn, data)
        if not self_rows:
            return self._prepare(conn, [], deadline)
        self_fact = self_rows[0]["content"]
        try:
            self_sources = _sources(conn, self_fact)
        except ProvenanceIntegrityError as exc:
            raise ProjectionUnavailable("fixed source closure is inconsistent") from exc
        self_live = bool(self_sources and self_sources <= self._decide(self_sources, deadline).approved)
        if not self_live:
            if after == "":
                return self._prepare(conn, self_rows, deadline)
            return self._prepare(conn, [], deadline)

        rows = conn.execute(
            text(_CURRENT + ' WHERE f.id=ANY(:ids) AND f.info_domain=:domain '
                 'AND f.object_type=ANY(:types) ORDER BY f.id COLLATE "C"'),
            {"ids": page_ids, "domain": DOMAIN, "types": list(_TYPES)},
        ).mappings().all()
        prepared = self._prepare(conn, rows, deadline)
        if next_after is not None:
            prepared.next_after = next_after
        return prepared

    def _for_fact(self, conn, data, *, is_retraction=False):
        fact_id = data["fact_id"]
        supported = data["info_domain"] == DOMAIN and data["object_type"] in KINDS
        if supported:
            _kind(data["object_type"], fact_id)
        fixed = conn.execute(
            text("""SELECT v.snapshot_ref,v.revision_ref,v.schema_version,v.changed_fields,v.rights_tags
                    FROM dom_fact_versions v WHERE v.fact_id=:id AND v.version=:version"""),
            {"id": fact_id, "version": data["fact_version"]},
        ).mappings().one_or_none()
        row = conn.execute(
            text(_CURRENT + " WHERE f.id=:id AND f.info_domain=:domain AND f.object_type=:type"),
            {"id": fact_id, "domain": data["info_domain"], "type": data["object_type"]},
        ).mappings().one_or_none()
        if row is None or fixed is None:
            raise ProjectionUnavailable("fact referenced by event is not available")
        if is_retraction:
            if data["snapshot_ref"] != fixed["snapshot_ref"]:
                raise InvalidProjectionEvent("retraction event does not match the fixed fact")
        elif any(data[key] != value for key, value in fixed.items()):
            raise InvalidProjectionEvent("event does not match the fixed fact")
        if row["current_version"] > data["fact_version"]:
            return []
        if row["current_version"] != data["fact_version"]:
            raise ProjectionUnavailable("current version has not caught up with the event")
        if is_retraction:
            ret_row = conn.execute(
                text("SELECT revision_ref FROM dom_fact_retractions WHERE fact_id = :id"),
                {"id": fact_id},
            ).scalar_one_or_none()
            if ret_row is None:
                raise ProjectionUnavailable("retraction state has not caught up with the event")
        return [row] if supported else []

    def _for_source(self, conn, source_id, *, after, include_new):
        return conn.execute(text(_CURRENT + """
          WHERE f.id IN (
              SELECT fact_id FROM dom_search_projection WHERE source_ids @> ARRAY[:source]::text[]
              UNION
              SELECT r.fact_id FROM dom_version_requirements r
              JOIN dom_facts cf ON (cf.id,cf.current_version)=(r.fact_id,r.version)
              WHERE :include_new AND (r.closure->'sources') @> jsonb_build_array(jsonb_build_object('source_id', :source))
              UNION
              SELECT m2.fact_id
              FROM dom_project_cluster_members m1
              JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id
              WHERE m1.source_id = :source
          )
          AND f.info_domain=:domain AND f.object_type=ANY(:types)
          AND f.id COLLATE "C" > :after
          ORDER BY f.id COLLATE "C" LIMIT :limit
        """), {"source": source_id, "include_new": include_new, "domain": DOMAIN,
               "after": after, "types": list(_TYPES), "limit": self.page_size + 1}).mappings().all()

    def _prepare(self, conn, rows, deadline, *, trigger=None):
        versions, candidates = {}, []
        notice_ids = []
        facts_in_page = []
        kinds_in_page = []
        source_keys_by_fid: dict[str, str] = {}
        for row in rows:
            fact = row["content"]
            fact_id, version = row["id"], row["current_version"]
            if row.get("source_key"):
                source_keys_by_fid[fact_id] = str(row["source_key"])
            if fact["id"] != fact_id or fact["version"] != version or fact["info_domain"] != DOMAIN:
                raise ProjectionUnavailable("fixed fact identity mismatch")
            kind = _kind(row["object_type"], fact_id)
            versions[fact_id] = version
            facts_in_page.append(fact)
            kinds_in_page.append(kind)
            if kind == "notice":
                notice_ids.append(fact_id)

        try:
            sources_by_key = _sources_batch(conn, facts_in_page)
        except ProvenanceIntegrityError as exc:
            raise ProjectionUnavailable("fixed source closure is inconsistent") from exc
        for fact, kind in zip(facts_in_page, kinds_in_page):
            candidates.append((fact, kind, sources_by_key[(fact["id"], int(fact["version"]))]))

        # Prefetch dom_search_projection + dom_proc_notices_current in 1 round-trip each.
        old_proj_by_fid: dict[str, dict] = {}
        retracted_by_fid: dict[str, int] = {}
        curr_by_fid: dict[str, dict] = {}
        enrich_by_fid: dict[str, dict] = {}
        resolved_project_by_fid: dict[str, dict] = {}
        proj_sources_all: set[str] = set()
        if facts_in_page:
            all_fids = [f["id"] for f in facts_in_page]
            for pr in conn.execute(
                text("SELECT fact_id, public_version, revision, digest, source_ids, chunk_slots FROM dom_search_projection WHERE fact_id = ANY(:fids)"),
                {"fids": all_fids},
            ).mappings().all():
                old_proj_by_fid[str(pr["fact_id"])] = dict(pr)
            for rr in conn.execute(
                text("SELECT fact_id, fact_version FROM dom_fact_retractions WHERE fact_id = ANY(:fids)"),
                {"fids": all_fids},
            ).all():
                retracted_by_fid[str(rr[0])] = int(rr[1])

        if notice_ids:
            enrich_by_fid = fetch_notice_search_enrichments(conn, notice_ids)
            for cr in conn.execute(
                text("""
                    SELECT fact_id, project_id, published_at, published_at_source, published_at_estimated, first_observed_at
                    FROM dom_proc_notices_current
                    WHERE fact_id = ANY(:fids)
                """),
                {"fids": notice_ids},
            ).mappings().all():
                curr_by_fid[str(cr["fact_id"])] = dict(cr)

            # Batch-resolve linked procurement_project_ids and project metadata/deadlines.
            # Prefer live non-retracted dom_proc_notices_current.project_id first so consolidated splits never fall back
            # to a stale retracted pp_* in historical dom_notice_links/dom_notice_link_resolutions rows.
            live_curr_pids: set[str] = set()
            curr_pids = sorted({
                str(cr["project_id"])
                for cr in curr_by_fid.values()
                if isinstance(cr.get("project_id"), str) and cr.get("project_id")
            })
            if curr_pids:
                live_curr_pids = {
                    str(pid)
                    for pid in conn.execute(
                        text("""
                            SELECT f.id
                            FROM dom_facts f
                            WHERE f.id = ANY(:pids)
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_fact_retractions fr
                                  WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                              )
                        """),
                        {"pids": curr_pids},
                    ).scalars().all()
                    if isinstance(pid, str) and pid
                }
            ntc_pairs = [(f["id"], int(f["version"])) for f, kind, srcs in candidates if kind == "notice" and srcs]
            pid_by_nid: dict[str, str] = {}
            if ntc_pairs:
                for lr in conn.execute(
                    text("""
                        SELECT req.fid,
                               COALESCE(res.project_id, lnk.project_id) AS project_id
                        FROM unnest(CAST(:fids AS text[]), CAST(:vers AS integer[])) AS req(fid, ver)
                        LEFT JOIN LATERAL (
                          SELECT r.project_id FROM dom_notice_link_resolutions r
                          JOIN dom_facts pf ON pf.id = r.project_id
                          WHERE r.notice_id = req.fid AND r.notice_version = req.ver AND r.status = 'confirmed'
                            AND NOT EXISTS (
                                SELECT 1 FROM dom_fact_retractions fr
                                WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                            )
                          ORDER BY r.recorded_at DESC LIMIT 1
                        ) res ON true
                        LEFT JOIN LATERAL (
                            SELECT l.project_id FROM dom_notice_links l
                            JOIN dom_facts pf ON pf.id = l.project_id
                            WHERE l.notice_id = req.fid AND l.notice_version = req.ver AND l.status = 'confirmed'
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_fact_retractions fr
                                  WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                              )
                            LIMIT 1
                        ) lnk ON true
                    """),
                    {"fids": [p[0] for p in ntc_pairs], "vers": [p[1] for p in ntc_pairs]},
                ).all():
                    nid_k = str(lr[0])
                    cur_pid_raw = (curr_by_fid.get(nid_k) or {}).get("project_id")
                    cur_pid = cur_pid_raw if isinstance(cur_pid_raw, str) and cur_pid_raw in live_curr_pids else None
                    pid_val = cur_pid or lr[1]
                    if isinstance(pid_val, str) and pid_val:
                        pid_by_nid[nid_k] = pid_val

            distinct_pids = sorted(set(pid_by_nid.values()))
            pp_by_pid: dict[str, tuple[dict, frozenset[str]]] = {}
            if distinct_pids:
                pp_rows = conn.execute(
                    text("""
                        SELECT f.id, v.content
                        FROM dom_facts f
                        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                        WHERE f.id = ANY(:pids)
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                          )
                    """),
                    {"pids": distinct_pids},
                ).all()
                valid_pp_docs = [
                    (str(pid), content)
                    for pid, content in pp_rows
                    if isinstance(content, dict) and not has_junk_project_code(content)
                ]
                if valid_pp_docs:
                    pp_closures = requirements.read_batch(
                        conn, [doc for _, doc in valid_pp_docs]
                    )
                    non_term_refs: list[tuple[str, str, int]] = []
                    for pid, doc in valid_pp_docs:
                        key = (doc["id"], int(doc["version"]))
                        try:
                            p_srcs = _sources_from_closure(doc, pp_closures[key])
                        except ProvenanceIntegrityError:
                            continue
                        if not p_srcs:
                            continue
                        pp_by_pid[pid] = (doc, p_srcs)
                        proj_sources_all |= p_srcs
                        stage_val = doc.get("stage")
                        if isinstance(stage_val, str) and stage_val:
                            for ref in doc.get("notice_refs") or ():
                                if isinstance(ref, dict) and isinstance(ref.get("id"), str) and isinstance(ref.get("version"), int):
                                    non_term_refs.append((pid, ref["id"], ref["version"]))

                    member_contents_by_pid: dict[str, list[dict]] = {}
                    if non_term_refs:
                        uniq_m_pairs = sorted({(fid_r, ver_r) for _, fid_r, ver_r in non_term_refs})
                        mv_rows = conn.execute(
                            text("""
                                SELECT req.fid, req.ver, v.content, cur.observed_at, cm.cluster_id, cm.is_content_dup
                                FROM unnest(CAST(:mids AS text[]), CAST(:mvers AS integer[])) AS req(fid, ver)
                                JOIN dom_fact_versions v ON v.fact_id = req.fid AND v.version = req.ver
                                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = req.fid
                                LEFT JOIN dom_project_cluster_members cm ON cm.fact_id = req.fid
                            """),
                            {"mids": [p[0] for p in uniq_m_pairs], "mvers": [p[1] for p in uniq_m_pairs]},
                        ).all()
                        mv_map: dict[tuple[str, int], dict] = {}
                        for fid_m, ver_m, cnt, obs_m, cid_m, dup_m in mv_rows:
                            if not isinstance(cnt, dict):
                                continue
                            enriched = dict(cnt)
                            if not enriched.get("observed_at") and obs_m is not None:
                                enriched["observed_at"] = obs_m
                            if cid_m:
                                enriched["cluster_id"] = str(cid_m)
                            if dup_m:
                                enriched["is_content_dup"] = True
                            mv_map[(str(fid_m), int(ver_m))] = enriched
                        for pid, fid_r, ver_r in non_term_refs:
                            if (fid_r, ver_r) in mv_map:
                                member_contents_by_pid.setdefault(pid, []).append(mv_map[(fid_r, ver_r)])

                    proj_cur_meta: dict[str, dict] = {}
                    if pp_by_pid:
                        for cr in conn.execute(
                            text("""
                                SELECT project_id, categories, procurement_category, region_code
                                FROM dom_proc_notices_current
                                WHERE project_id = ANY(:pids)
                            """),
                            {"pids": sorted(pp_by_pid.keys())},
                        ).all():
                            cpid, ccats, cpc, creg = str(cr[0]), cr[1], cr[2], cr[3]
                            bucket = proj_cur_meta.setdefault(cpid, {"cats": [], "seen_cats": set(), "pcs": set(), "regs": []})
                            if isinstance(ccats, list):
                                for cc in ccats:
                                    if isinstance(cc, str) and cc and cc not in bucket["seen_cats"]:
                                        bucket["seen_cats"].add(cc)
                                        bucket["cats"].append(cc)
                            if isinstance(cpc, str) and cpc.strip():
                                bucket["pcs"].add(cpc.strip())
                            if isinstance(creg, str) and len(creg) == 6 and creg.isdigit() and creg not in ("000000", "100000"):
                                bucket["regs"].append(creg)

                    for pid, (doc, p_srcs) in pp_by_pid.items():
                        meta = {"project_id": pid, "project_group_key": pid, "_proj_sources": p_srcs}
                        stage_val = doc.get("stage")
                        has_open_lots_val = bool(doc.get("has_open_lots"))
                        if has_open_lots_val:
                            meta["has_open_lots"] = True
                        m_contents = member_contents_by_pid.get(pid) or ()
                        m_sme_vals = [
                            sr
                            for mc in m_contents
                            if isinstance(mc, dict)
                            and not mc.get("is_content_dup")
                            and (sr := derive_notice_sme_reserved(mc)) is not None
                        ]
                        if any(v is True for v in m_sme_vals):
                            meta["_project_sme_reserved"] = True
                        elif any(v is False for v in m_sme_vals):
                            meta["_project_sme_reserved"] = False
                        if isinstance(stage_val, str) and stage_val:
                            meta["project_stage"] = stage_val
                            if stage_val in ("announced", "amended", "candidate_published"):
                                has_prior_result = any(
                                    isinstance(mc, dict) and mc.get("notice_type") in ("award", "contract", "termination", "failure")
                                    for mc in m_contents
                                ) or any(
                                    isinstance(tl, dict) and tl.get("notice_type") in ("award", "contract", "termination", "failure")
                                    for tl in (doc.get("notice_timeline") or ())
                                )
                                if has_prior_result:
                                    meta["_stage_reopened"] = True
                        p_nids = doc.get("notice_ids")
                        raw_cnt = max(1, len(p_nids) if isinstance(p_nids, list) else 1)
                        if m_contents:
                            meta["project_notice_count"] = collapsed_project_notice_count(m_contents)
                        else:
                            meta["project_notice_count"] = raw_cnt
                        finer_reg = resolve_cluster_finer_region(doc, m_contents)
                        if (
                            isinstance(finer_reg, str)
                            and len(finer_reg) == 6
                            and finer_reg not in ("000000", "100000")
                            and not finer_reg.endswith("0000")
                        ):
                            meta["_project_region"] = finer_reg
                        p_eff = derive_project_effective_amount_cny(doc, m_contents)
                        if p_eff is not None:
                            meta["_project_effective_amount_cny"] = p_eff
                        cur_agg = proj_cur_meta.get(pid)
                        if cur_agg:
                            if cur_agg["cats"]:
                                meta["_project_categories"] = cur_agg["cats"][:64]
                            if len(cur_agg["pcs"]) == 1:
                                meta["_project_procurement_category"] = next(iter(cur_agg["pcs"]))
                            if "_project_region" not in meta and cur_agg["regs"]:
                                finer_regs = [r for r in cur_agg["regs"] if not r.endswith("0000")]
                                if finer_regs and len({r[:4] for r in finer_regs}) == 1:
                                    districts = [r for r in finer_regs if not r.endswith("00")]
                                    meta["_project_region"] = districts[0] if districts else finer_regs[0]
                        if isinstance(stage_val, str) and (stage_val not in TERMINAL_PROJECT_STAGES or has_open_lots_val):
                            if m_contents:
                                for ts_key, ts_val in derive_project_effective_deadlines(
                                    stage_val, m_contents, has_open_lots=has_open_lots_val
                                ).items():
                                    meta[f"_effective_{ts_key}"] = ts_val
                        resolved_project_by_fid[pid] = meta
                for nid_k, pid_v in list(pid_by_nid.items()):
                    if pid_v in resolved_project_by_fid:
                        resolved_project_by_fid[nid_k] = resolved_project_by_fid[pid_v]

        al_by_fact: dict[str, list[dict]] = {}
        al_by_cluster: dict[str, list[dict]] = {}
        abl_by_fact: dict[str, list[dict]] = {}
        al_sources: set[str] = set()
        if notice_ids:
            al_rows = conn.execute(
                text("""
                    WITH seed_clusters AS (
                        SELECT DISTINCT cluster_id
                        FROM dom_award_lines
                        WHERE fact_id = ANY(:fids)
                    )
                    SELECT al.line_id, al.fact_id, al.fact_version, al.source_id, al.notice_type,
                           al.project_id, al.cluster_id, al.is_content_dup, al.lot_key_norm, al.lot_name,
                           al.stage, al.stage_rank, al.is_stage_active, al.is_project_active, al.is_budget_active,
                           al.superseded_by_line_id, al.superseded_reason,
                           al.buyer_name, al.buyer_org_id, al.buyer_names, al.buyer_org_ids,
                           al.winner_name, al.winner_org_id, al.winner_role, al.candidate_rank,
                           al.consortium_size, al.is_lead, al.project_stage, al.brands,
                           al.budget_cny, al.max_price_cny, al.lot_amount_cny, al.full_lot_award_cny,
                           al.pro_rata_amount_cny, al.effective_amount_cny, al.candidate_rank1_amount_cny,
                           al.published_at, al.amount_evidence_ref, al.item_name, al.model_spec,
                           n.title, n.first_observed_at AS observed_at, n.bid_submission_at,
                           (
                               SELECT jsonb_agg(val)
                               FROM (
                                   SELECT l->'conditions'->'sme_policy'->>'value' AS val
                                   FROM jsonb_array_elements(CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' THEN dv.content->'lots' ELSE '[]'::jsonb END) l
                                   UNION ALL
                                   SELECT CASE WHEN jsonb_typeof(dv.content->'contract') = 'object' THEN dv.content->'contract'->'conditions'->'sme_policy'->>'value' END
                               ) s
                               WHERE val IS NOT NULL AND val <> ''
                           ) AS raw_sme_policies,
                           (
                               SELECT MAX(d->'at'->>'value')
                               FROM jsonb_array_elements(CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' THEN dv.content->'lots' ELSE '[]'::jsonb END) l,
                                    jsonb_array_elements(CASE WHEN jsonb_typeof(l->'deadlines') = 'array' THEN l->'deadlines' ELSE '[]'::jsonb END) d
                               WHERE d->>'type' IN ('doc_obtain_end', 'bid_submission', 'bid_opening')
                           ) AS doc_obtain_end_at,
                           jsonb_array_length(COALESCE(dv.content->'lots', '[]'::jsonb)) AS fact_lot_count
                    FROM dom_award_lines al
                    JOIN seed_clusters sc ON sc.cluster_id = al.cluster_id
                    LEFT JOIN dom_proc_notices_current n ON n.fact_id = al.fact_id
                    LEFT JOIN dom_facts df ON df.id = al.fact_id
                    LEFT JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                """),
                {"fids": notice_ids},
            ).mappings().all()
            for ar in al_rows:
                d = dict(ar)
                al_by_fact.setdefault(str(d["fact_id"]), []).append(d)
                if d.get("cluster_id"):
                    al_by_cluster.setdefault(str(d["cluster_id"]), []).append(d)
                if isinstance(d.get("source_id"), str) and d["source_id"]:
                    al_sources.add(d["source_id"])
        if notice_ids:
            abl_rows = conn.execute(
                text("""
                    SELECT line_id, fact_id, fact_version, source_id, notice_type, cluster_id,
                           is_content_dup, lot_key_norm, stage, stage_rank,
                           is_stage_active, is_project_active, is_budget_active,
                           brand, attribution_basis, winner_org_ids, attribution_scope,
                           budget_cny, max_price_cny, award_amount_cny, effective_amount_cny, candidate_rank1_amount_cny
                    FROM dom_award_brand_lines
                    WHERE fact_id = ANY(:fids)
                """),
                {"fids": notice_ids},
            ).mappings().all()
            for abr in abl_rows:
                d = dict(abr)
                abl_by_fact.setdefault(str(d["fact_id"]), []).append(d)

        # Only query dom_project_cluster_members for synthetic fixtures lacking dom_award_lines rows.
        fallback_fids = [
            fid for fid in notice_ids
            if not (al_by_fact.get(fid) and all(int(r.get("fact_version") or 0) == int(versions[fid]) for r in al_by_fact[fid]))
        ]
        fb_cluster_id_by_fact: dict[str, str] = {}
        fb_members_by_cluster: dict[str, list[dict]] = {}
        fb_sources: set[str] = set()
        if fallback_fids:
            fb_rows = conn.execute(
                text("""
                    WITH target_clusters AS (
                        SELECT DISTINCT cluster_id
                        FROM dom_project_cluster_members
                        WHERE fact_id = ANY(:fids)
                    )
                    SELECT m.cluster_id, m.fact_id, m.source_id, m.is_content_dup,
                           dv.content, cur.published_at AS cur_published_at,
                           cur.first_observed_at AS cur_first_observed_at,
                           cur.project_stage AS cur_project_stage
                    FROM target_clusters tc
                    JOIN dom_project_cluster_members m ON m.cluster_id = tc.cluster_id
                    JOIN dom_facts df ON df.id = m.fact_id
                    JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                    WHERE dv.content->>'classification' = 'public'
                      AND dv.rights_tags = jsonb_build_array('public:' || m.source_id)
                """),
                {"fids": fallback_fids},
            ).mappings().all()
            fb_set = set(fallback_fids)
            for cr in fb_rows:
                rec = dict(cr)
                cid = str(rec["cluster_id"])
                fb_members_by_cluster.setdefault(cid, []).append(rec)
                if str(rec["fact_id"]) in fb_set:
                    fb_cluster_id_by_fact[str(rec["fact_id"])] = cid
                if isinstance(rec.get("source_id"), str) and rec["source_id"]:
                    fb_sources.add(rec["source_id"])

        source_ids = (
            frozenset().union(*(groups for _, _, groups in candidates))
            | frozenset(al_sources)
            | frozenset(fb_sources)
            | frozenset(proj_sources_all)
        )
        if trigger is not None:
            source_id, previous = trigger
            source_ids |= {source_id}
        decision = self._decide(source_ids, deadline) if rows or trigger is not None else None
        if trigger is not None and (
            decision.epoch != previous.epoch or decision.approved & {source_id} != previous.approved
        ):
            raise ProjectionUnavailable("source rights changed during source refresh")

        mutations, revisions = [], {}
        approved = decision.approved if decision is not None else frozenset()
        recomputed_clusters_cache: dict[str, list[dict]] = {}
        fallback_resolved_cache: dict[tuple[str, bool], tuple[list[dict], list[dict], str | None]] = {}
        projection_upserts: list[tuple[str, int, int, str, list[str], int]] = []

        for fact, kind, sources in candidates:
            fid = fact["id"]
            is_retracted = retracted_by_fid.get(fid, 0) >= int(fact["version"])
            live = bool(sources and sources <= approved and not is_retracted)
            old = old_proj_by_fid.get(fid)
            if not live and old is None:
                continue

            cur_notice = curr_by_fid.get(fid)
            proj_meta = None
            award_lines_pair = None
            cluster_state = None  # (cluster_id, is_cluster_rep, is_content_dup, cluster_stage)

            if live and kind == "notice":
                raw_pm = resolved_project_by_fid.get(fid)
                if raw_pm and raw_pm["_proj_sources"] <= approved:
                    proj_meta = {k: v for k, v in raw_pm.items() if k != "_proj_sources"}

                persisted_fl = al_by_fact.get(fid)
                if persisted_fl and all(int(r.get("fact_version") or 0) == int(fact["version"]) for r in persisted_fl):
                    al_cid = str(persisted_fl[0].get("cluster_id") or fid)
                    cluster_lines = al_by_cluster.get(al_cid, persisted_fl)
                    needs_recompute = any(
                        (str(r.get("source_id") or "") not in approved) != (r.get("superseded_reason") == "source_excluded")
                        for r in cluster_lines
                    )
                    if needs_recompute:
                        resolved_cl = recomputed_clusters_cache.get(al_cid)
                        if resolved_cl is None:
                            unapproved_in_cl = {
                                str(r.get("source_id") or "")
                                for r in cluster_lines
                                if str(r.get("source_id") or "") not in approved
                            }
                            cl_fids = sorted({str(r["fact_id"]) for r in cluster_lines if r.get("fact_id")})
                            cl_content_rows = conn.execute(
                                text("""
                                    SELECT df.id AS fact_id, df.source_id, dv.content,
                                           cur.first_observed_at AS observed_at,
                                           cur.published_at AS cur_published_at,
                                           cur.published_at_source,
                                           k.source_tier
                                    FROM dom_facts df
                                    JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = df.id
                                    LEFT JOIN dom_notice_canonical_keys k ON k.fact_id = df.id
                                    WHERE df.id = ANY(:fids)
                                """),
                                {"fids": cl_fids},
                            ).mappings().all() if cl_fids else ()
                            cl_ledger = []
                            for cr in cl_content_rows:
                                if not isinstance(cr.get("content"), dict) or str(cr["source_id"] or "") in unapproved_in_cl:
                                    continue
                                cr_fc = cr["content"]
                                if cr.get("published_at_source") == "portal_list" and isinstance(cr.get("cur_published_at"), datetime):
                                    cr_pdt = cr["cur_published_at"]
                                    if cr_pdt.tzinfo is None:
                                        cr_pdt = cr_pdt.replace(tzinfo=timezone.utc)
                                    cr_fc = {**cr_fc, "_portal_published_at": cr_pdt.isoformat()}
                                cl_ledger.append(
                                    notice_fact_to_ledger_record(
                                        str(cr["fact_id"]),
                                        str(cr["source_id"] or ""),
                                        cr_fc,
                                        source_tier=int(cr.get("source_tier") or 3),
                                        observed_at=cr.get("observed_at"),
                                    )
                                )
                            cl_reduced = ProjectLedgerReducer().reduce(al_cid, cl_ledger)
                            resolved_cl = apply_reduced_project_to_award_lines(
                                cl_reduced,
                                [dict(r) for r in cluster_lines],
                                excluded_sources=unapproved_in_cl,
                            )
                            recomputed_clusters_cache[al_cid] = resolved_cl
                        fact_lines = [r for r in resolved_cl if str(r["fact_id"]) == fid]
                        flags_by_lot: dict[str, tuple[bool, bool, bool]] = {}
                        fact_sa = any(bool(r.get("is_stage_active")) for r in fact_lines)
                        fact_pa = any(bool(r.get("is_project_active")) for r in fact_lines)
                        fact_ba = any(bool(r.get("is_budget_active")) for r in fact_lines)
                        for r in fact_lines:
                            lk = str(r.get("lot_key_norm") or "1")
                            prev_f = flags_by_lot.get(lk, (False, False, False))
                            flags_by_lot[lk] = (
                                prev_f[0] or bool(r.get("is_stage_active")),
                                prev_f[1] or bool(r.get("is_project_active")),
                                prev_f[2] or bool(r.get("is_budget_active")),
                            )
                        fact_brand_lines = []
                        for br in abl_by_fact.get(fid, ()):
                            nbr = dict(br)
                            lk = str(nbr.get("lot_key_norm") or "1")
                            sa, pa, ba = flags_by_lot.get(
                                lk,
                                (fact_sa, fact_pa, fact_ba) if (lk == "1" or lk.startswith("1::")) else (False, False, False),
                            )
                            nbr["is_stage_active"] = sa
                            nbr["is_project_active"] = pa
                            nbr["is_budget_active"] = ba
                            fact_brand_lines.append(nbr)
                        c_stage = _cluster_stage_from_award_lines(
                            resolved_cl,
                            approved,
                            allow_row_project_stage=proj_meta is not None,
                        )
                    else:
                        fact_lines = persisted_fl
                        fact_brand_lines = list(abl_by_fact.get(fid, ()))
                        c_stage = _cluster_stage_from_award_lines(
                            cluster_lines,
                            approved,
                            allow_row_project_stage=proj_meta is not None,
                        )

                    is_rep = any(bool(r.get("is_project_active")) for r in fact_lines)
                    is_dup = bool(fact_lines) and all(r.get("superseded_reason") == "content_dup" for r in fact_lines)
                    cl_sme: bool | None = None
                    for r in cluster_lines:
                        if str(r.get("source_id") or "") not in approved or bool(r.get("is_content_dup")):
                            continue
                        for pol_txt in r.get("raw_sme_policies") or ():
                            sr_val = _canon.classify_sme_reserved(pol_txt)
                            if sr_val is True:
                                cl_sme = True
                                break
                            if sr_val is False:
                                cl_sme = False
                        if cl_sme is True:
                            break
                    if cl_sme is not None and proj_meta is not None and "_project_sme_reserved" not in proj_meta:
                        proj_meta["_project_sme_reserved"] = cl_sme
                    elif cl_sme is not None and proj_meta is None:
                        proj_meta = {"_project_sme_reserved": cl_sme}
                    cluster_state = (
                        al_cid if al_cid.startswith("pcl_") else None,
                        is_rep,
                        is_dup,
                        c_stage,
                    )
                    award_lines_pair = (fact_lines, fact_brand_lines)
                elif (fb_cid := fb_cluster_id_by_fact.get(fid)) and fb_cid in fb_members_by_cluster:
                    fb_cache_key = (fb_cid, proj_meta is not None)
                    cached = fallback_resolved_cache.get(fb_cache_key)
                    if cached is None:
                        raw_cl: list[dict] = []
                        raw_br_by_fid: dict[str, list[dict]] = {}
                        unapproved_fb: set[str] = set()
                        fb_ledger: list[dict] = []
                        for mr in fb_members_by_cluster[fb_cid]:
                            m_fid = str(mr["fact_id"])
                            m_src = str(mr["source_id"])
                            if m_src not in approved:
                                unapproved_fb.add(m_src)
                            m_doc = mr["content"]
                            if isinstance(m_doc, dict) and m_src not in unapproved_fb:
                                fb_ledger.append(
                                    notice_fact_to_ledger_record(
                                        m_fid,
                                        m_src,
                                        m_doc,
                                        observed_at=mr.get("cur_first_observed_at"),
                                    )
                                )
                            m_line_fact = _line_fact_with_defaults(m_doc, mr.get("cur_published_at"))
                            m_lines = extract_award_lines(
                                m_line_fact,
                                source_id=m_src,
                                cluster_id=fb_cid,
                                project_id=None,
                                project_stage=(mr.get("cur_project_stage") if proj_meta is not None else None) or derive_fallback_project_stage(m_doc),
                                is_content_dup=bool(mr.get("is_content_dup", False)),
                                first_observed_at=mr.get("cur_first_observed_at"),
                                published_at_override=mr.get("cur_published_at"),
                            )
                            raw_cl.extend(m_lines)
                            raw_br_by_fid[m_fid] = extract_award_brand_lines(
                                m_line_fact,
                                source_id=m_src,
                                cluster_id=fb_cid,
                                project_id=None,
                                is_content_dup=bool(mr.get("is_content_dup", False)),
                                outcome_rows=m_lines,
                                first_observed_at=mr.get("cur_first_observed_at"),
                                published_at_override=mr.get("cur_published_at"),
                            )
                        fb_reduced = ProjectLedgerReducer().reduce(fb_cid, fb_ledger)
                        res_cl = apply_reduced_project_to_award_lines(
                            fb_reduced,
                            raw_cl,
                            excluded_sources=unapproved_fb,
                        )
                        fb_stage = _cluster_stage_from_award_lines(
                            res_cl,
                            approved,
                            allow_row_project_stage=proj_meta is not None,
                        )
                        fb_sme: bool | None = None
                        for mr in fb_members_by_cluster[fb_cid]:
                            m_src = str(mr["source_id"])
                            if m_src in unapproved_fb or bool(mr.get("is_content_dup", False)):
                                continue
                            sr_fb = derive_notice_sme_reserved(mr.get("content"))
                            if sr_fb is True:
                                fb_sme = True
                                break
                            if sr_fb is False:
                                fb_sme = False
                        all_fb_brands = [br for brs in raw_br_by_fid.values() for br in brs]
                        cached = (res_cl, all_fb_brands, fb_stage, fb_sme)
                        fallback_resolved_cache[fb_cache_key] = cached
                    res_cl, all_fb_brands, fb_stage, fb_sme = cached
                    if fb_sme is not None and proj_meta is not None and "_project_sme_reserved" not in proj_meta:
                        proj_meta["_project_sme_reserved"] = fb_sme
                    elif fb_sme is not None and proj_meta is None:
                        proj_meta = {"_project_sme_reserved": fb_sme}
                    fact_lines = [r for r in res_cl if str(r["fact_id"]) == fid]
                    fact_sa = any(bool(r.get("is_stage_active")) for r in fact_lines)
                    fact_pa = any(bool(r.get("is_project_active")) for r in fact_lines)
                    fact_ba = any(bool(r.get("is_budget_active")) for r in fact_lines)
                    flags_by_lot = {}
                    for r in fact_lines:
                        lk = str(r.get("lot_key_norm") or "1")
                        pf = flags_by_lot.get(lk, (False, False, False))
                        flags_by_lot[lk] = (
                            pf[0] or bool(r.get("is_stage_active")),
                            pf[1] or bool(r.get("is_project_active")),
                            pf[2] or bool(r.get("is_budget_active")),
                        )
                    fact_brand_lines = []
                    for br in all_fb_brands:
                        if str(br.get("fact_id")) != fid:
                            continue
                        nbr = dict(br)
                        lk = str(nbr.get("lot_key_norm") or "1")
                        sa, pa, ba = flags_by_lot.get(
                            lk,
                            (fact_sa, fact_pa, fact_ba) if (lk == "1" or lk.startswith("1::")) else (False, False, False),
                        )
                        nbr["is_stage_active"] = sa
                        nbr["is_project_active"] = pa
                        nbr["is_budget_active"] = ba
                        fact_brand_lines.append(nbr)
                    is_rep = any(bool(r.get("is_project_active")) for r in fact_lines)
                    is_dup = bool(fact_lines) and all(r.get("superseded_reason") == "content_dup" for r in fact_lines)
                    cluster_state = (fb_cid, is_rep, is_dup, fb_stage)
                    award_lines_pair = (fact_lines, fact_brand_lines)

            fact_for_proj = (
                overlay_notice_enrichments(fact, enrich_by_fid.get(fid))
                if kind == "notice" and fid in enrich_by_fid
                else fact
            )
            projected, upsert_item = self._build_mutation_bundle(
                fact_for_proj, kind, sources, live, deadline,
                old=old,
                source_key=source_keys_by_fid.get(fid),
                current_notice=cur_notice,
                proj_meta=proj_meta,
                cluster_state=cluster_state,
                award_lines_info=award_lines_pair,
            )
            if projected:
                mutations.extend(projected)
                revisions[fid] = projected[0]["revision"]
            if upsert_item is not None:
                projection_upserts.append(upsert_item)

        if projection_upserts:
            conn.execute(
                text("""
                    INSERT INTO dom_search_projection(fact_id, public_version, revision, digest, source_ids, chunk_slots)
                    SELECT u.fact_id, u.public_version, u.revision, u.digest, u.source_ids, u.chunk_slots
                    FROM unnest(
                        CAST(:fids AS text[]),
                        CAST(:vers AS integer[]),
                        CAST(:revs AS integer[]),
                        CAST(:digs AS text[]),
                        CAST(:srcs AS text[]),
                        CAST(:slots AS integer[])
                    ) AS req(fact_id, public_version, revision, digest, srcs_json, chunk_slots)
                    CROSS JOIN LATERAL (
                        SELECT req.fact_id, req.public_version, req.revision, req.digest,
                               ARRAY(SELECT jsonb_array_elements_text(CAST(req.srcs_json AS jsonb))) AS source_ids,
                               req.chunk_slots
                    ) AS u
                    ON CONFLICT(fact_id) DO UPDATE SET
                        public_version = excluded.public_version,
                        revision = excluded.revision,
                        digest = excluded.digest,
                        source_ids = excluded.source_ids,
                        chunk_slots = excluded.chunk_slots
                """),
                {
                    "fids": [u[0] for u in projection_upserts],
                    "vers": [u[1] for u in projection_upserts],
                    "revs": [u[2] for u in projection_upserts],
                    "digs": [u[3] for u in projection_upserts],
                    "srcs": [json.dumps(u[4]) for u in projection_upserts],
                    "slots": [u[5] for u in projection_upserts],
                },
            )
        _budget(conn, deadline)
        return Prepared(mutations, self, versions, revisions, source_ids, decision)

    def _build_mutation_bundle(
        self,
        fact,
        kind,
        sources,
        live,
        deadline,
        *,
        old,
        source_key=None,
        current_notice=None,
        proj_meta=None,
        cluster_state=None,
        award_lines_info=None,
    ):
        fact_id = fact["id"]
        if not live and old is None:
            return [], None
        version = fact["version"] if live else old["public_version"]
        mutation = {
            "ref": {"kind": kind, "domain": DOMAIN, "id": fact_id, "version": str(version)},
            "withdrawn": not live,
        }
        if live:
            mutation["source_ids"] = sorted(sources)
            mutation.update(_metadata(fact, current_notice=current_notice, source_key=source_key))
            if kind == "notice":
                mutation["project_group_key"] = fact_id
                stage_reopened = False
                if proj_meta:
                    eff_bid = proj_meta.pop("_effective_bid_submission_at", None)
                    eff_doc = proj_meta.pop("_effective_doc_obtain_end_at", None)
                    proj_region = proj_meta.pop("_project_region", None)
                    proj_eff_amt = proj_meta.pop("_project_effective_amount_cny", None)
                    proj_union_cats = proj_meta.pop("_project_categories", None)
                    proj_union_pc = proj_meta.pop("_project_procurement_category", None)
                    proj_sme_res = proj_meta.pop("_project_sme_reserved", None)
                    stage_reopened = bool(proj_meta.pop("_stage_reopened", False))
                    mutation.update(proj_meta)
                    if proj_sme_res is True:
                        mutation["project_sme_reserved"] = True
                    if isinstance(proj_sme_res, bool) and "sme_reserved" not in mutation:
                        mutation["sme_reserved"] = proj_sme_res
                    if isinstance(proj_eff_amt, (int, float)) and not isinstance(proj_eff_amt, bool) and proj_eff_amt > 0:
                        mutation["project_effective_amount_cny"] = float(proj_eff_amt)
                    if proj_union_cats and not mutation.get("categories"):
                        mutation["categories"] = proj_union_cats
                    if proj_union_pc and not mutation.get("procurement_category"):
                        mutation["procurement_category"] = proj_union_pc
                    cur_reg = mutation.get("region")
                    if (
                        isinstance(proj_region, str)
                        and isinstance(cur_reg, str)
                        and len(cur_reg) == 6
                        and cur_reg.endswith("0000")
                        and cur_reg not in ("000000", "100000")
                        and cur_reg[:2] == proj_region[:2]
                    ):
                        mutation["region"] = proj_region
                    if fact.get("notice_type") not in TERMINAL_DEADLINE_NOTICE_TYPES or mutation.get("has_open_lots") is True:
                        prefer_amended = proj_meta.get("project_stage") == "amended"
                        if eff_bid:
                            eff_bid_dt = _instant_dt(eff_bid)
                            cur_bid_dt = _instant_dt(mutation.get("bid_submission_at"))
                            if prefer_amended or cur_bid_dt is None or (eff_bid_dt is not None and eff_bid_dt > cur_bid_dt):
                                mutation["bid_submission_at"] = eff_bid
                        if eff_doc:
                            eff_doc_dt = _instant_dt(eff_doc)
                            cur_doc_dt = _instant_dt(mutation.get("doc_obtain_end_at"))
                            if prefer_amended or cur_doc_dt is None or (eff_doc_dt is not None and eff_doc_dt > cur_doc_dt):
                                mutation["doc_obtain_end_at"] = eff_doc
                else:
                    fallback_stage = derive_fallback_project_stage(fact)
                    if fallback_stage:
                        mutation["project_stage"] = fallback_stage
                    mutation.setdefault("project_notice_count", 1)
                if mutation.get("sme_reserved") is True:
                    mutation["project_sme_reserved"] = True
                if mutation.get("effective_amount_cny") is not None:
                    mutation.setdefault("project_effective_amount_cny", mutation["effective_amount_cny"])
                if (
                    fact.get("notice_type") == "award"
                    and mutation.get("project_stage") in ("announced", "amended", "candidate_published")
                ):
                    mutation["project_stage"] = "awarded"

                if cluster_state is not None:
                    c_id, is_rep, is_dup, c_stage = cluster_state
                    if c_id:
                        mutation["cluster_id"] = c_id
                        mutation["project_group_key"] = c_id
                    mutation["is_content_dup"] = bool(is_dup)
                    mutation["is_cluster_rep"] = bool(is_rep)
                    _cluster_upgrade_only = ("contracted", "accepted", "partially_accepted", "acceptance_failed")
                    if isinstance(c_stage, str) and project_stage_rank(c_stage) > project_stage_rank(
                        mutation.get("project_stage")
                    ):
                        if not (
                            stage_reopened
                            and c_stage not in _cluster_upgrade_only
                        ):
                            mutation["project_stage"] = c_stage
                else:
                    mutation["is_content_dup"] = False
                    mutation["is_cluster_rep"] = True

                if award_lines_info is not None:
                    fact_lines, fact_brand_lines = award_lines_info
                else:
                    src_id = sorted(sources)[0] if sources else ""
                    eff_cl_id = mutation.get("cluster_id") or mutation.get("project_id") or fact_id
                    line_fact = _line_fact_with_defaults(
                        fact,
                        current_notice.get("published_at") if isinstance(current_notice, dict) else None,
                    )
                    raw_lines = extract_award_lines(
                        line_fact,
                        source_id=src_id,
                        cluster_id=eff_cl_id,
                        project_id=mutation.get("project_id"),
                        project_stage=mutation.get("project_stage"),
                        is_content_dup=bool(mutation.get("is_content_dup", False)),
                        first_observed_at=(current_notice.get("first_observed_at") if isinstance(current_notice, dict) else None),
                        published_at_override=(current_notice.get("published_at") if isinstance(current_notice, dict) else None),
                    )
                    s_reduced = ProjectLedgerReducer().reduce(
                        eff_cl_id,
                        [
                            notice_fact_to_ledger_record(
                                str(fact_id),
                                str(src_id),
                                line_fact,
                                observed_at=(current_notice.get("first_observed_at") if isinstance(current_notice, dict) else None),
                            )
                        ],
                    )
                    fact_lines = apply_reduced_project_to_award_lines(s_reduced, raw_lines)
                    raw_brand_lines = extract_award_brand_lines(
                        line_fact,
                        source_id=src_id,
                        cluster_id=eff_cl_id,
                        project_id=mutation.get("project_id"),
                        is_content_dup=bool(mutation.get("is_content_dup", False)),
                        outcome_rows=fact_lines,
                        first_observed_at=(current_notice.get("first_observed_at") if isinstance(current_notice, dict) else None),
                        published_at_override=(current_notice.get("published_at") if isinstance(current_notice, dict) else None),
                    )
                    flags_by_lot: dict[str, tuple[bool, bool, bool]] = {}
                    for r in fact_lines:
                        lk = str(r.get("lot_key_norm") or "1")
                        prev_f = flags_by_lot.get(lk, (False, False, False))
                        flags_by_lot[lk] = (
                            prev_f[0] or bool(r.get("is_stage_active")),
                            prev_f[1] or bool(r.get("is_project_active")),
                            prev_f[2] or bool(r.get("is_budget_active")),
                        )
                    fact_brand_lines = []
                    for br in raw_brand_lines:
                        nbr = dict(br)
                        sa, pa, ba = flags_by_lot.get(str(nbr.get("lot_key_norm") or "1"), (False, False, False))
                        nbr["is_stage_active"] = sa
                        nbr["is_project_active"] = pa
                        nbr["is_budget_active"] = ba
                        fact_brand_lines.append(nbr)

                tg = _build_two_grain_search_entries(
                    fact_lines,
                    fact_brand_lines,
                    root_effective_amount_cny=mutation.get("effective_amount_cny"),
                )
                mutation["dedup_roles"] = tg["dedup_roles"]
                mutation.pop("brand_entries", None)
                for tg_key in (
                    "winner_entries",
                    "buyer_entities",
                    "buyers",
                    "brand_entries",
                    "active_award_amount_cny",
                    "active_effective_amount_cny",
                    "active_budget_cny",
                    "active_max_price_cny",
                ):
                    if tg_key in tg:
                        mutation[tg_key] = tg[tg_key]

        texts = ()
        if live and kind == "notice" and self.notice_chunks is not None:
            document = self.notice_chunks.read(
                fact["snapshot_ref"], lambda groups: bool(groups) and all(
                    group.source_id in sources and group.tags == (f"public:{group.source_id}",) for group in groups
                ), deadline=deadline,
            )
            if document is None:
                raise ProjectionUnavailable("approved notice chunk snapshot unavailable")
            texts = tuple(span.text for span in document.spans)
        chunk_slots = max(old["chunk_slots"] if old else 0, len(texts))
        chunk_meta = _chunk_metadata(fact, current_notice=current_notice, source_key=source_key) if (live and texts) else None
        chunk_mutations = []
        for ordinal in range(chunk_slots):
            piece = {"ref": {**mutation["ref"], "kind": "chunk", "id": f"{fact_id}~{ordinal:02d}"},
                     "withdrawn": ordinal >= len(texts)}
            if not piece["withdrawn"]:
                piece["source_ids"] = sorted(sources)
                piece.update({k: chunk_meta[k] for k in ("identifiers", "region", "notice_type", "published_at")
                              if k in chunk_meta})
                piece["identifiers"] = [*piece["identifiers"], piece["ref"]["id"]]
                piece["text"] = texts[ordinal]
            chunk_mutations.append(piece)
        digest = fingerprint([mutation, *chunk_mutations]) if chunk_slots else fingerprint(mutation)
        revision = old["revision"] if old else 0
        upsert_item = None
        if old is None or old["digest"] != digest:
            revision += 1
            upsert_item = (fact_id, version, revision, digest, sorted(sources) if live else list(old["source_ids"]), chunk_slots)
        return [{**row, "revision": revision} for row in (mutation, *chunk_mutations)], upsert_item

    def confirm(self, prepared, *, deadline):
        if prepared.versions:
            with self.database.tx(deadline=deadline) as conn:
                rows = conn.execute(text("""
                  SELECT f.id, f.current_version, p.revision
                  FROM dom_facts f LEFT JOIN dom_search_projection p ON p.fact_id=f.id
                  WHERE f.id=ANY(:ids)
                """), {"ids": list(prepared.versions)}).all()
            if {row.id: row.current_version for row in rows} != prepared.versions or any(
                row.revision != prepared.revisions.get(row.id) for row in rows
            ):
                raise ProjectionUnavailable("current fact or export revision changed during export")
        if self._decide(prepared.source_ids, deadline) != prepared.decision:
            raise ProjectionUnavailable("current discovery rights changed during export")
