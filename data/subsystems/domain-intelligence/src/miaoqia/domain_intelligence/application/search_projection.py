"""Reconcile current owner versions into a minimal public discovery DTO."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
import re
import time

from sqlalchemy import text

from miaoqia.acquisition.api import ID as SOURCE_ID
from miaoqia.evidence.api import ProvenanceIntegrityError, Unbound
from miaoqia.kernel import outbox, payloads
from miaoqia.sdk.derivation import fingerprint

from ..api import FACT_UPSERTED
from ..api.search_projection import DiscoveryDecision, InvalidProjectionEvent, ProjectionUnavailable
from ..domain.award_lines import (
    _split_dec,
    extract_award_brand_lines,
    extract_award_lines,
    resolve_cluster_line_activity,
)
from ..domain.clustering import elect_cluster_representatives, project_stage_rank
from ..domain.notice_projection import (
    TERMINAL_DEADLINE_NOTICE_TYPES,
    TERMINAL_PROJECT_STAGES,
    _instant_dt,
    derive_fallback_project_stage,
    derive_project_effective_deadlines,
    effective_region_code,
    extract_search_metadata_fields,
    has_junk_project_code,
    is_junk_project_code,
    resolve_effective_published_at,
    sanitize_published_at,
)
from . import requirements

DOMAIN = "INF-PROC"
KINDS = {"tendering.notice": ("notice", "ntc"), "tendering.procurement_project": ("fact", "pp")}
RIGHTS_CHANGED = "acquisition.source.rights_changed.v1"
EVENT_SOURCES = {
    FACT_UPSERTED: "domain-intelligence",
    RIGHTS_CHANGED: "acquisition",
    "evidence.snapshot.created.v1": "evidence",
    "evidence.extraction.revised.v1": "evidence",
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
SELECT f.id, f.object_type, f.current_version, v.content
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
    subject_field = {FACT_UPSERTED: "fact_id", RIGHTS_CHANGED: "source_id"}.get(name)
    if subject_field and value.get("subject") != data[subject_field]:
        raise InvalidProjectionEvent("owner event subject mismatch")
    return name, data


def _kind(object_type, fact_id):
    kind, prefix = KINDS[object_type]
    match = _FACT_ID.fullmatch(fact_id)
    if match is None or match[1] != prefix:
        raise InvalidProjectionEvent("fact type and identity mismatch")
    return kind


def _sources(conn, fact):
    if fact["classification"] != "public":
        return frozenset()
    try:
        closure = requirements.read(conn, fact)
    except Unbound:
        return frozenset()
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


def _wrapped(fact, field, key="value"):
    return fact.get(field, {}).get(key)


def _chunk_metadata(fact, *, current_notice: dict | None = None):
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
        ("region", effective_region_code(fact)),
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


def _metadata(fact, *, current_notice: dict | None = None):
    fields = _chunk_metadata(fact, current_notice=current_notice)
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
    extracted = extract_search_metadata_fields(fact)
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


def _build_two_grain_search_entries(fact_lines: list[dict], fact_brand_lines: list[dict]) -> dict:
    """Build dedup_roles, winner_entries, buyer_entities, buyers, and brand_entries from Two-Grain lines."""
    roles: list[str] = []
    if any(bool(r.get("is_project_active")) for r in fact_lines):
        roles.append("cluster_rep")
    if any(bool(r.get("is_stage_active")) for r in fact_lines):
        roles.append("stage_rep")
    if any(bool(r.get("is_budget_active")) for r in fact_lines):
        roles.append("budget_active")
    out: dict = {"dedup_roles": sorted(roles)}

    # Precompute lot-level budget / max_price split evenly across winning lines in each lot
    # so multi-winner awards never double-count lot budgets on winner_entries.
    raw_winner_rows = [
        r for r in fact_lines
        if r.get("stage") in ("award", "contract")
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
        for k in ("full_lot_award_cny", "pro_rata_amount_cny", "effective_amount_cny"):
            if (fv := _safe_float_cny(r.get(k))) is not None:
                entry[k] = fv
        if lk in lot_budget_shares and idx_in_lot < len(lot_budget_shares[lk]):
            if (fv := _safe_float_cny(lot_budget_shares[lk][idx_in_lot])) is not None:
                entry["budget_cny"] = fv
        if lk in lot_max_shares and idx_in_lot < len(lot_max_shares[lk]):
            if (fv := _safe_float_cny(lot_max_shares[lk][idx_in_lot])) is not None:
                entry["max_price_cny"] = fv
        winner_entries.append(entry)
    if winner_entries:
        out["winner_entries"] = winner_entries

    # Buyer entities: collect ordered distinct buyers (capped at 16) and split non-duplicating lot sums 1/K per activity group.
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
            gkey = (
                bool(r.get("is_project_active")),
                bool(r.get("is_stage_active")),
                bool(r.get("is_budget_active")),
            )
            grouped_lines.setdefault(gkey, []).append(r)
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

    # Brand entries: aggregate dom_award_brand_lines by (brand, attribution_basis, is_project_active, is_stage_active, is_budget_active)
    brand_groups: dict[tuple[str, str, bool, bool, bool], dict[str, Decimal]] = {}
    for br in fact_brand_lines:
        b_name = str(br.get("brand") or "").strip()[:256]
        if not b_name:
            continue
        basis = str(br.get("attribution_basis") or "equal_split")
        bkey = (
            b_name,
            basis,
            bool(br.get("is_project_active")),
            bool(br.get("is_stage_active")),
            bool(br.get("is_budget_active")),
        )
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
        if name not in (FACT_UPSERTED, RIGHTS_CHANGED):
            # These registered event families do not own notice/project revisions.
            return Prepared([], self, {}, {}, frozenset(), None)
        with self.database.tx() as conn:
            if name == FACT_UPSERTED:
                fact_id = data["fact_id"]
                if not isinstance(fact_id, str) or not _FACT_ID.fullmatch(fact_id):
                    # Unsupported object types may have other prefixes; validate via _for_fact after shared lock.
                    self._lock_facts(conn, (), deadline)
                    return self._prepare(conn, self._for_fact(conn, data), deadline)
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
            has_res = conn.execute(text("SELECT to_regclass('public.dom_notice_link_resolutions')")).scalar_one() is not None
            res_guard = (
                "AND NOT EXISTS (SELECT 1 FROM dom_notice_link_resolutions r "
                "WHERE r.notice_id = :nid AND r.project_id = :pid AND r.status = 'confirmed')"
                if has_res else ""
            )
            same_tx_singleton = bool(conn.execute(
                text(f"""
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
                          {res_guard}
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
        has_clusters = conn.execute(text("SELECT to_regclass('public.dom_project_cluster_members')")).scalar_one() is not None
        if not has_clusters:
            self._lock_facts(conn, (fact_id,), deadline)
            return self._prepare(conn, self._for_fact(conn, data), deadline)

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

    def _for_fact(self, conn, data):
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
        if any(data[key] != value for key, value in fixed.items()):
            raise InvalidProjectionEvent("event does not match the fixed fact")
        if row["current_version"] > data["fact_version"]:
            return []
        if row["current_version"] != data["fact_version"]:
            raise ProjectionUnavailable("current version has not caught up with the event")
        return [row] if supported else []

    def _for_source(self, conn, source_id, *, after, include_new):
        has_clusters = conn.execute(text("SELECT to_regclass('public.dom_project_cluster_members')")).scalar_one() is not None
        cluster_branch = (
            """
              UNION
              SELECT m2.fact_id
              FROM dom_project_cluster_members m1
              JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id
              WHERE m1.source_id = :source
            """
            if has_clusters else ""
        )
        return conn.execute(text(_CURRENT + f"""
          WHERE f.id IN (
              SELECT fact_id FROM dom_search_projection WHERE source_ids @> ARRAY[:source]::text[]
              UNION
              SELECT r.fact_id FROM dom_version_requirements r
              JOIN dom_facts cf ON (cf.id,cf.current_version)=(r.fact_id,r.version)
              WHERE :include_new AND (r.closure->'sources') @> jsonb_build_array(jsonb_build_object('source_id', :source)){cluster_branch}
          )
          AND f.info_domain=:domain AND f.object_type=ANY(:types)
          AND f.id COLLATE "C" > :after
          ORDER BY f.id COLLATE "C" LIMIT :limit
        """), {"source": source_id, "include_new": include_new, "domain": DOMAIN,
               "after": after, "types": list(_TYPES), "limit": self.page_size + 1}).mappings().all()

    def _prepare(self, conn, rows, deadline, *, trigger=None):
        versions, candidates = {}, []
        notice_ids = []
        for row in rows:
            fact = row["content"]
            fact_id, version = row["id"], row["current_version"]
            if fact["id"] != fact_id or fact["version"] != version or fact["info_domain"] != DOMAIN:
                raise ProjectionUnavailable("fixed fact identity mismatch")
            kind = _kind(row["object_type"], fact_id)
            versions[fact_id] = version
            try:
                sources = _sources(conn, fact)
            except ProvenanceIntegrityError as exc:
                raise ProjectionUnavailable("fixed source closure is inconsistent") from exc
            candidates.append((fact, kind, sources))
            if kind == "notice":
                notice_ids.append(fact_id)

        cluster_id_by_fact: dict[str, str] = {}
        members_by_cluster: dict[str, list[dict]] = {}
        cluster_sources: set[str] = set()
        if notice_ids and conn.execute(text("SELECT to_regclass('public.dom_project_cluster_members')")).scalar_one() is not None:
            cluster_rows = conn.execute(
                text("""
                    WITH target_clusters AS (
                        SELECT DISTINCT cluster_id
                        FROM dom_project_cluster_members
                        WHERE fact_id = ANY(:fids)
                    )
                    SELECT m.cluster_id, m.fact_id, m.source_id, m.is_content_dup,
                           k.notice_type, k.completeness_score, k.source_tier,
                           k.effective_pub_at, k.has_amount, k.has_budget, k.has_award,
                           k.subproject_token, k.code_norm,
                           dv.content->'title'->>'value' AS member_title,
                           dv.content->'acceptance'->>'result' AS acceptance_result,
                           CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' THEN jsonb_array_length(dv.content->'lots') ELSE 0 END AS lot_count,
                           CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->>'lot_key' ELSE NULL END AS lot0_key,
                           CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->'name'->>'value' ELSE NULL END AS lot0_name,
                           COALESCE(cur.award_amount_cny, cur.budget_cny) AS effective_amount_cny
                    FROM target_clusters tc
                    JOIN dom_project_cluster_members m ON m.cluster_id = tc.cluster_id
                    JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                    JOIN dom_facts df ON df.id = m.fact_id
                    JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                    WHERE dv.content->>'classification' = 'public'
                      AND dv.rights_tags = jsonb_build_array('public:' || m.source_id)
                """),
                {"fids": notice_ids},
            ).mappings().all()
            target_set = set(notice_ids)
            for cr in cluster_rows:
                rec = dict(cr)
                rec["project_stage"] = derive_fallback_project_stage({
                    "notice_type": rec.get("notice_type"),
                    "title": {"value": rec.get("member_title") or ""},
                    "acceptance": {"result": rec.pop("acceptance_result", None)},
                })
                cid = rec["cluster_id"]
                members_by_cluster.setdefault(cid, []).append(rec)
                if rec["fact_id"] in target_set:
                    cluster_id_by_fact[rec["fact_id"]] = cid
                if isinstance(rec.get("source_id"), str) and rec["source_id"]:
                    cluster_sources.add(rec["source_id"])

        al_by_fact: dict[str, list[dict]] = {}
        al_by_cluster: dict[str, list[dict]] = {}
        abl_by_fact: dict[str, list[dict]] = {}
        al_sources: set[str] = set()
        if notice_ids:
            has_al = conn.execute(text("SELECT to_regclass('public.dom_award_lines')")).scalar_one() is not None
            if has_al:
                seed_cids = sorted(set(cluster_id_by_fact.values()))
                al_rows = conn.execute(
                    text("""
                        WITH seed_clusters AS (
                            SELECT DISTINCT cluster_id
                            FROM dom_award_lines
                            WHERE fact_id = ANY(:fids)
                               OR (cardinality(CAST(:cids AS text[])) > 0 AND cluster_id = ANY(:cids))
                        )
                        SELECT al.line_id, al.fact_id, al.fact_version, al.source_id, al.notice_type,
                               al.project_id, al.cluster_id, al.is_content_dup, al.lot_key_norm, al.lot_name,
                               al.stage, al.stage_rank, al.is_stage_active, al.is_project_active, al.is_budget_active,
                               al.superseded_by_line_id, al.superseded_reason,
                               al.buyer_name, al.buyer_org_id, al.buyer_names, al.buyer_org_ids,
                               al.winner_name, al.winner_org_id, al.winner_role, al.candidate_rank,
                               al.consortium_size, al.is_lead,
                               al.budget_cny, al.max_price_cny, al.lot_amount_cny, al.full_lot_award_cny,
                               al.pro_rata_amount_cny, al.effective_amount_cny, al.candidate_rank1_amount_cny,
                               al.published_at
                        FROM dom_award_lines al
                        JOIN seed_clusters sc ON sc.cluster_id = al.cluster_id
                    """),
                    {"fids": notice_ids, "cids": seed_cids},
                ).mappings().all()
                for ar in al_rows:
                    d = dict(ar)
                    al_by_fact.setdefault(str(d["fact_id"]), []).append(d)
                    if d.get("cluster_id"):
                        al_by_cluster.setdefault(str(d["cluster_id"]), []).append(d)
                    if isinstance(d.get("source_id"), str) and d["source_id"]:
                        al_sources.add(d["source_id"])
            has_abl = conn.execute(text("SELECT to_regclass('public.dom_award_brand_lines')")).scalar_one() is not None
            if has_abl:
                abl_rows = conn.execute(
                    text("""
                        SELECT line_id, fact_id, fact_version, source_id, notice_type, cluster_id,
                               is_content_dup, lot_key_norm, stage, stage_rank,
                               is_stage_active, is_project_active, is_budget_active,
                               brand, attribution_basis,
                               budget_cny, max_price_cny, award_amount_cny, effective_amount_cny, candidate_rank1_amount_cny
                        FROM dom_award_brand_lines
                        WHERE fact_id = ANY(:fids)
                    """),
                    {"fids": notice_ids},
                ).mappings().all()
                for abr in abl_rows:
                    d = dict(abr)
                    abl_by_fact.setdefault(str(d["fact_id"]), []).append(d)

        source_ids = frozenset().union(*(groups for _, _, groups in candidates)) | frozenset(cluster_sources) | frozenset(al_sources)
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
        for fact, kind, sources in candidates:
            live = bool(sources and sources <= decision.approved)
            cid = cluster_id_by_fact.get(fact["id"]) if live and kind == "notice" else None
            c_info = (cid, members_by_cluster[cid]) if cid and cid in members_by_cluster else None
            award_lines_pair = None
            if live and kind == "notice":
                fid = fact["id"]
                persisted_fl = al_by_fact.get(fid)
                if persisted_fl and all(int(r.get("fact_version") or 0) == int(fact["version"]) for r in persisted_fl):
                    al_cid = str(persisted_fl[0].get("cluster_id") or cid or fid)
                    cluster_lines = al_by_cluster.get(al_cid, persisted_fl)
                    elected_by_fact = (
                        elect_cluster_representatives(members_by_cluster[cid], approved).get("by_fact") or {}
                        if cid and cid in members_by_cluster
                        else {}
                    )
                    needs_recompute = any(
                        ((str(r.get("source_id") or "") not in approved) != (r.get("superseded_reason") == "source_excluded"))
                        or (
                            str(r["fact_id"]) in elected_by_fact
                            and bool(r.get("is_content_dup")) != bool(elected_by_fact[str(r["fact_id"])]["is_content_dup"])
                        )
                        for r in cluster_lines
                    )
                    if needs_recompute:
                        resolved_cl = recomputed_clusters_cache.get(al_cid)
                        if resolved_cl is None:
                            work_lines = [dict(r) for r in cluster_lines]
                            for r in work_lines:
                                if str(r["fact_id"]) in elected_by_fact:
                                    r["is_content_dup"] = bool(elected_by_fact[str(r["fact_id"])]["is_content_dup"])
                            unapproved_in_cl = {
                                str(r.get("source_id") or "")
                                for r in work_lines
                                if str(r.get("source_id") or "") not in approved
                            }
                            resolved_cl = resolve_cluster_line_activity(work_lines, excluded_sources=unapproved_in_cl)
                            recomputed_clusters_cache[al_cid] = resolved_cl
                        fact_lines = [r for r in resolved_cl if str(r["fact_id"]) == fid]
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
                        for br in abl_by_fact.get(fid, ()):
                            nbr = dict(br)
                            lk = str(nbr.get("lot_key_norm") or "1")
                            sa, pa, ba = flags_by_lot.get(lk, (False, False, False))
                            nbr["is_stage_active"] = sa
                            nbr["is_project_active"] = pa
                            nbr["is_budget_active"] = ba
                            fact_brand_lines.append(nbr)
                    else:
                        fact_lines = persisted_fl
                        fact_brand_lines = list(abl_by_fact.get(fid, ()))
                    award_lines_pair = (fact_lines, fact_brand_lines)
            projected = self._record(
                conn, fact, kind, sources, live, deadline,
                approved_sources=approved, cluster_info=c_info, award_lines_info=award_lines_pair,
            )
            if projected:
                mutations.extend(projected)
                revisions[fact["id"]] = projected[0]["revision"]
        _budget(conn, deadline)
        return Prepared(mutations, self, versions, revisions, source_ids, decision)

    def _resolve_notice_project(self, conn, fact, approved_sources):
        fact_id = fact["id"]
        version = fact["version"]
        has_res = conn.execute(text("SELECT to_regclass('public.dom_notice_link_resolutions')")).scalar_one() is not None
        has_curr = conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None
        res_expr = (
            "(SELECT r.project_id FROM dom_notice_link_resolutions r "
            "WHERE r.notice_id = :nid AND r.notice_version = :ver AND r.status = 'confirmed' "
            "ORDER BY r.recorded_at DESC LIMIT 1)"
            if has_res else "CAST(NULL AS text)"
        )
        curr_expr = (
            "(SELECT c.project_id FROM dom_proc_notices_current c "
            "WHERE c.fact_id = :nid AND c.project_id IS NOT NULL LIMIT 1)"
            if has_curr else "CAST(NULL AS text)"
        )
        project_id = conn.execute(
            text(f"""
                SELECT COALESCE(
                    {res_expr},
                    (SELECT l.project_id FROM dom_notice_links l
                     WHERE l.notice_id = :nid AND l.notice_version = :ver AND l.status = 'confirmed' LIMIT 1),
                    {curr_expr}
                )
            """),
            {"nid": fact_id, "ver": version},
        ).scalar_one_or_none()
        if not project_id:
            return None
        proj_content = conn.execute(
            text("""SELECT v.content FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                    WHERE f.id = :pid"""),
            {"pid": project_id},
        ).scalar_one_or_none()
        if not isinstance(proj_content, dict):
            return None
        if has_junk_project_code(proj_content):
            return None
        try:
            proj_sources = _sources(conn, proj_content)
        except ProvenanceIntegrityError:
            return None
        if not proj_sources or not proj_sources <= approved_sources:
            return None
        out = {"project_id": project_id, "project_group_key": project_id}
        stage = proj_content.get("stage")
        if isinstance(stage, str) and stage:
            out["project_stage"] = stage
        notice_ids = proj_content.get("notice_ids")
        out["project_notice_count"] = max(1, len(notice_ids) if isinstance(notice_ids, list) else 1)
        if isinstance(stage, str) and stage not in TERMINAL_PROJECT_STAGES:
            refs = [
                (ref["id"], ref["version"])
                for ref in (proj_content.get("notice_refs") or ())
                if isinstance(ref, dict) and isinstance(ref.get("id"), str) and isinstance(ref.get("version"), int)
            ]
            if refs:
                m_contents = [
                    c for c in conn.execute(
                        text("""
                            SELECT v.content
                            FROM unnest(CAST(:mids AS text[]), CAST(:mvers AS integer[])) AS req(fid, ver)
                            JOIN dom_fact_versions v ON v.fact_id = req.fid AND v.version = req.ver
                        """),
                        {"mids": [r[0] for r in refs], "mvers": [r[1] for r in refs]},
                    ).scalars().all()
                    if isinstance(c, dict)
                ]
                eff_deadlines = derive_project_effective_deadlines(stage, m_contents)
                for ts_key, ts_val in eff_deadlines.items():
                    out[f"_effective_{ts_key}"] = ts_val
        return out

    def _record(self, conn, fact, kind, sources, live, deadline, *, approved_sources=frozenset(), cluster_info=None, award_lines_info=None):
        fact_id = fact["id"]
        old = conn.execute(text("SELECT * FROM dom_search_projection WHERE fact_id=:id"),
                           {"id": fact_id}).mappings().one_or_none()
        if not live and old is None:
            return []
        version = fact["version"] if live else old["public_version"]
        mutation = {
            "ref": {"kind": kind, "domain": DOMAIN, "id": fact_id, "version": str(version)},
            "withdrawn": not live,
        }
        current_notice = None
        if live and kind == "notice":
            has_curr = conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None
            if has_curr:
                row = conn.execute(text("""
                    SELECT published_at, published_at_source, published_at_estimated, first_observed_at
                    FROM dom_proc_notices_current WHERE fact_id = :id
                """), {"id": fact_id}).mappings().one_or_none()
                if row is not None:
                    current_notice = dict(row)
        if live:
            mutation["source_ids"] = sorted(sources)
            mutation.update(_metadata(fact, current_notice=current_notice))
            if kind == "notice":
                mutation["project_group_key"] = fact_id
                proj_meta = self._resolve_notice_project(conn, fact, approved_sources)
                if proj_meta:
                    eff_bid = proj_meta.pop("_effective_bid_submission_at", None)
                    eff_doc = proj_meta.pop("_effective_doc_obtain_end_at", None)
                    mutation.update(proj_meta)
                    if fact.get("notice_type") not in TERMINAL_DEADLINE_NOTICE_TYPES:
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
                self_election_roles: set[str] | None = None
                if cluster_info is not None:
                    cluster_id, cluster_members = cluster_info
                    elected = elect_cluster_representatives(cluster_members, approved_sources)
                    self_member = next((m for m in cluster_members if m["fact_id"] == fact_id), None)
                    is_dup = bool(self_member["is_content_dup"]) if self_member else False
                    self_election = elected["by_fact"].get(fact_id) or {
                        "is_cluster_rep": not is_dup,
                        "is_content_dup": is_dup,
                        "dedup_roles": [],
                    }
                    self_election_roles = set(self_election["dedup_roles"])
                    mutation["cluster_id"] = cluster_id
                    mutation["project_group_key"] = cluster_id
                    mutation["is_content_dup"] = bool(self_election["is_content_dup"])
                    mutation["is_cluster_rep"] = bool(self_election["is_cluster_rep"])
                    cluster_stage = elected["cluster_stage"]
                    if isinstance(cluster_stage, str) and project_stage_rank(cluster_stage) > project_stage_rank(
                        mutation.get("project_stage")
                    ):
                        mutation["project_stage"] = cluster_stage
                else:
                    mutation["is_content_dup"] = False
                    mutation["is_cluster_rep"] = True

                if award_lines_info is not None:
                    fact_lines, fact_brand_lines = award_lines_info
                else:
                    src_id = sorted(sources)[0] if sources else ""
                    eff_cl_id = mutation.get("cluster_id") or mutation.get("project_id") or fact_id
                    if fact.get("notice_type") and fact.get("observed_at") and fact.get("recorded_at"):
                        line_fact = fact
                    else:
                        fallback_ts = (
                            current_notice["published_at"].isoformat()
                            if isinstance(current_notice, dict) and isinstance(current_notice.get("published_at"), datetime)
                            else datetime(1970, 1, 1, tzinfo=timezone.utc).isoformat()
                        )
                        line_fact = {
                            **fact,
                            "notice_type": fact.get("notice_type") or "tender",
                            "observed_at": fact.get("observed_at") or fallback_ts,
                            "recorded_at": fact.get("recorded_at") or fallback_ts,
                        }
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
                    fact_lines = resolve_cluster_line_activity(raw_lines)
                    if self_election_roles is not None:
                        rep_proj = "cluster_rep" in self_election_roles
                        rep_stage = "stage_rep" in self_election_roles
                        for r in fact_lines:
                            r["is_project_active"] = bool(r.get("is_project_active")) and rep_proj
                            r["is_stage_active"] = bool(r.get("is_stage_active")) and rep_stage
                            if not rep_stage and not rep_proj:
                                r["is_budget_active"] = False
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

                tg = _build_two_grain_search_entries(fact_lines, fact_brand_lines)
                mutation["dedup_roles"] = tg["dedup_roles"]
                mutation.pop("brand_entries", None)
                for tg_key in ("winner_entries", "buyer_entities", "buyers", "brand_entries"):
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
        chunk_meta = _chunk_metadata(fact, current_notice=current_notice) if (live and texts) else None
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
        if old is None or old["digest"] != digest:
            revision += 1
            conn.execute(text("""
                INSERT INTO dom_search_projection(fact_id,public_version,revision,digest,source_ids,chunk_slots)
                VALUES(:id,:version,:revision,:digest,:sources,:slots)
                ON CONFLICT(fact_id) DO UPDATE SET public_version=excluded.public_version,
                    revision=excluded.revision,digest=excluded.digest,source_ids=excluded.source_ids,
                    chunk_slots=excluded.chunk_slots
            """), {"id": fact_id, "version": version, "revision": revision,
                    "digest": digest, "sources": sorted(sources) if live else old["source_ids"], "slots": chunk_slots})
        return [{**row, "revision": revision} for row in (mutation, *chunk_mutations)]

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
