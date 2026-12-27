"""Application service & streaming backfill for normalized dom_award_lines rows."""
from __future__ import annotations

from collections.abc import Sequence, Set as AbstractSet
from datetime import datetime, timezone
from functools import lru_cache
import os
from pathlib import Path

from sqlalchemy import Connection, text
import yaml

from .award_item_quotes import (
    recompute_cluster_quote_state,
    sync_body_item_quotes_for_notice,
)
from .source_catalog import load_default_excluded_sources as _load_default_excluded_sources


def resolve_post_award_reopened_stage(
    reduced_stage: str,
    eligible_facts: list[dict],
    cluster_id: str,
    *,
    has_positive_reduced_award: bool = False,
    is_multilot_confirmed_award: bool = False,
) -> str | None:
    """Resolve whether an awarded/contracted cluster was reopened by a post-award active retender notice."""
    if reduced_stage not in ("awarded", "contracted") or not eligible_facts:
        return None
    from .projects import resolve_cluster_post_award_retender_stage

    return resolve_cluster_post_award_retender_stage(
        eligible_facts,
        cluster_id,
        has_positive_reduced_award=has_positive_reduced_award,
        is_multilot_confirmed_award=is_multilot_confirmed_award,
    )
from ..domain.award_lines import (
    extract_award_brand_lines,
    extract_award_lines,
)
from ..domain.project_ledger_reducer import (
    PROJECTION_RULE_VER,
    ProjectLedgerReducer,
    apply_reduced_project_to_award_lines,
    notice_fact_to_ledger_record,
)


_INSERT_AWARD_LINE_SQL = text("""
    INSERT INTO dom_award_lines (
        line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id,
        is_content_dup, lot_key_norm, lot_name, stage, stage_rank,
        is_stage_active, is_project_active, is_budget_active, superseded_by_line_id, superseded_reason,
        buyer_name, buyer_uscc, buyer_org_id, buyer_names, buyer_org_ids, agency_name,
        winner_name, winner_uscc, winner_org_id, winner_role, candidate_rank,
        consortium_size, is_lead, brands, primary_brand, item_name, model_spec,
        procurement_category, categories, region_code, province_code, city_code,
        method, trading_system, project_stage,
        budget_cny, max_price_cny, lot_amount_cny, full_lot_award_cny,
        pro_rata_amount_cny, effective_amount_cny, candidate_rank1_amount_cny,
        allocation_method, attribution_scope, projection_rule_ver,
        winner_evidence_ref, amount_evidence_ref, brand_evidence_ref,
        published_at, observed_at, rights_tags
    ) VALUES (
        :line_id, :fact_id, :fact_version, :source_id, :notice_type, :project_id, :cluster_id,
        :is_content_dup, :lot_key_norm, :lot_name, :stage, :stage_rank,
        :is_stage_active, :is_project_active, :is_budget_active, :superseded_by_line_id, :superseded_reason,
        :buyer_name, :buyer_uscc, :buyer_org_id, :buyer_names, :buyer_org_ids, :agency_name,
        :winner_name, :winner_uscc, :winner_org_id, :winner_role, :candidate_rank,
        :consortium_size, :is_lead, :brands, :primary_brand, :item_name, :model_spec,
        :procurement_category, :categories, :region_code, :province_code, :city_code,
        :method, :trading_system, :project_stage,
        :budget_cny, :max_price_cny, :lot_amount_cny, :full_lot_award_cny,
        :pro_rata_amount_cny, :effective_amount_cny, :candidate_rank1_amount_cny,
        :allocation_method, :attribution_scope, :projection_rule_ver,
        :winner_evidence_ref, :amount_evidence_ref, :brand_evidence_ref,
        :published_at, :observed_at, :rights_tags
    )
""")

_INSERT_BRAND_LINE_SQL = text("""
    INSERT INTO dom_award_brand_lines (
        line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id,
        is_content_dup, lot_key_norm, stage, stage_rank,
        is_stage_active, is_project_active, is_budget_active,
        brand, attribution_basis, attribution_scope, projection_rule_ver,
        buyer_org_id, winner_org_ids,
        budget_cny, max_price_cny, award_amount_cny, effective_amount_cny, candidate_rank1_amount_cny,
        brand_evidence_ref, published_at, observed_at, rights_tags
    ) VALUES (
        :line_id, :fact_id, :fact_version, :source_id, :notice_type, :project_id, :cluster_id,
        :is_content_dup, :lot_key_norm, :stage, :stage_rank,
        :is_stage_active, :is_project_active, :is_budget_active,
        :brand, :attribution_basis, :attribution_scope, :projection_rule_ver,
        :buyer_org_id, :winner_org_ids,
        :budget_cny, :max_price_cny, :award_amount_cny, :effective_amount_cny, :candidate_rank1_amount_cny,
        :brand_evidence_ref, :published_at, :observed_at, :rights_tags
    )
""")


def _advisory_lock_clusters(conn: Connection, cluster_ids: Sequence[str]) -> None:
    for cid in sorted({c for c in cluster_ids if c}):
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"awl:{cid}"})


def recompute_cluster_award_lines(
    conn: Connection,
    cluster_id: str,
    *,
    excluded_sources: AbstractSet[str] | None = None,
    acquire_locks: bool = True,
) -> int:
    """Re-evaluate intra-stage dedup, cross-stage supersession, and brand flags across one cluster in batched SQL."""
    if not cluster_id:
        return 0
    if acquire_locks:
        _advisory_lock_clusters(conn, [cluster_id])
    from .award_line_sync import AwardLineProjectSyncService

    AwardLineProjectSyncService.reconcile_cluster_project_metadata(conn, cluster_id)
    rows = conn.execute(
        text("""
            SELECT a.line_id, a.fact_id, a.source_id, a.notice_type, a.cluster_id, a.is_content_dup,
                   a.lot_key_norm, a.lot_name, a.stage, a.stage_rank,
                   a.is_stage_active, a.is_project_active, a.is_budget_active,
                   a.superseded_by_line_id, a.superseded_reason,
                   a.winner_name, a.winner_uscc, a.winner_org_id, a.winner_role, a.consortium_size, a.is_lead,
                   a.budget_cny, a.max_price_cny,
                   a.lot_amount_cny, a.full_lot_award_cny, a.pro_rata_amount_cny, a.effective_amount_cny,
                   a.allocation_method, a.attribution_scope, a.projection_rule_ver,
                   a.published_at, a.amount_evidence_ref, a.item_name, a.model_spec
            FROM dom_award_lines a
            WHERE a.cluster_id = :cid
            ORDER BY a.line_id COLLATE "C" ASC
        """),
        {"cid": cluster_id},
    ).mappings().all()
    if not rows:
        return 0
    eff_excluded = _load_default_excluded_sources() if excluded_sources is None else frozenset(excluded_sources)
    raw_lines = [dict(r) for r in rows]

    # Build eligible deduplicated ledger records by fetching dv.content ONCE per distinct fact_id
    # (never joined directly onto dom_award_lines, which amplifies JSONB memory N× on multi-winner lots).
    ledger_by_fid: dict[str, dict] = {}
    dup_by_fid: dict[str, bool] = {}
    src_by_fid: dict[str, str] = {}
    for r in raw_lines:
        fid_s = str(r["fact_id"])
        src_by_fid[fid_s] = str(r.get("source_id") or "")
        dup_by_fid[fid_s] = bool(r.get("is_content_dup"))
    raw_fids = sorted(src_by_fid.keys())

    # Fetch JSONB content once per distinct fact_id across raw_lines UNION non-retracted cluster members.
    fact_rows = conn.execute(
        text("""
            WITH target_fids AS (
                SELECT unnest(CAST(:fids AS text[])) AS fact_id
                UNION
                SELECT m.fact_id
                FROM dom_project_cluster_members m
                JOIN dom_facts df0 ON df0.id = m.fact_id
                WHERE m.cluster_id = :cid
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = df0.id AND fr.fact_version >= df0.current_version
                  )
            )
            SELECT df.id AS fact_id,
                   COALESCE(m.source_id, df.source_id) AS source_id,
                   m.is_content_dup,
                   k.source_tier,
                   cur.first_observed_at AS observed_at,
                   cur.published_at_source,
                   cur.published_at AS cur_published_at,
                   dv.content AS fact_content
            FROM target_fids tf
            JOIN dom_facts df ON df.id = tf.fact_id
            JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
            LEFT JOIN dom_project_cluster_members m ON m.fact_id = df.id AND m.cluster_id = :cid
            LEFT JOIN dom_notice_canonical_keys k ON k.fact_id = df.id
            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = df.id
            ORDER BY df.id COLLATE "C" ASC
        """),
        {"cid": cluster_id, "fids": raw_fids},
    ).mappings().all()
    fact_content_by_fid: dict[str, dict] = {}
    for fr in fact_rows:
        fid_s = str(fr["fact_id"])
        src_s = src_by_fid.setdefault(fid_s, str(fr.get("source_id") or ""))
        dup_by_fid.setdefault(fid_s, bool(fr.get("is_content_dup")))
        if eff_excluded and src_s in eff_excluded:
            continue
        if isinstance(fr.get("fact_content"), dict):
            fc = fr["fact_content"]
            if fr.get("published_at_source") == "portal_list" and isinstance(fr.get("cur_published_at"), datetime):
                pdt = fr["cur_published_at"]
                if pdt.tzinfo is None:
                    pdt = pdt.replace(tzinfo=timezone.utc)
                fc = {**fc, "_portal_published_at": pdt.isoformat()}
            fact_content_by_fid[fid_s] = fc
            if fid_s not in ledger_by_fid:
                ledger_by_fid[fid_s] = notice_fact_to_ledger_record(
                    fid_s,
                    src_s,
                    fc,
                    source_tier=int(fr.get("source_tier") or 3),
                    observed_at=fr.get("observed_at"),
                )

    # Filter content_dup records unless no non-dup record exists for that notice_type
    # OR the tender notice is strictly later than a failure/termination notice (Round-2 failover).
    from ..domain.typed_project_codes import parse_dt_utc as _parse_dt_utc

    max_term_dt = max(
        (
            dt
            for rec in ledger_by_fid.values()
            if str(rec.get("nt") or "") in ("failure", "termination")
            and (dt := _parse_dt_utc(rec.get("pub"))) is not None
        ),
        default=None,
    )
    non_dup_nts = {
        str(rec.get("nt") or "")
        for fid_s, rec in ledger_by_fid.items()
        if not dup_by_fid.get(fid_s, False)
    }
    kept_fids = [
        fid_s
        for fid_s, rec in ledger_by_fid.items()
        if not dup_by_fid.get(fid_s, False)
        or str(rec.get("nt") or "") not in non_dup_nts
        or (
            max_term_dt is not None
            and str(rec.get("nt") or "") in ("tender", "inquiry", "consultation", "negotiation")
            and (_parse_dt_utc(rec.get("pub")) is not None and _parse_dt_utc(rec.get("pub")) > max_term_dt)
        )
    ]
    ledger_records = [ledger_by_fid[fid_s] for fid_s in kept_fids]
    reduced = ProjectLedgerReducer().reduce(cluster_id, ledger_records)

    eligible_facts = [
        {**fact_content_by_fid[fid_s], "id": fid_s}
        for fid_s in kept_fids
        if fid_s in fact_content_by_fid
    ]
    reopened_stage = resolve_post_award_reopened_stage(
        reduced.stage,
        eligible_facts,
        cluster_id,
        has_positive_reduced_award=bool(reduced.award_amount_cny is not None and reduced.award_amount_cny > 0),
        is_multilot_confirmed_award=bool(
            reduced.stage in ("awarded", "contracted")
            and len(reduced.atomic_basis) >= 2
            and (reduced.active_winner_lines or reduced.award_cover)
        ),
    )

    resolved = apply_reduced_project_to_award_lines(
        reduced,
        raw_lines,
        excluded_sources=eff_excluded,
        reopened_stage=reopened_stage,
    )
    by_lid = {r["line_id"]: r for r in raw_lines}

    lids: list[str] = []
    lks: list[str] = []
    sas: list[bool] = []
    pas: list[bool] = []
    bas: list[bool] = []
    dups: list[bool] = []
    sup_bys: list[str | None] = []
    sup_reasons: list[str | None] = []
    full_lots: list[object] = []
    pro_ratas: list[object] = []
    eff_amts: list[object] = []
    alloc_methods: list[str | None] = []
    attr_scopes: list[str] = []
    rule_vers: list[str] = []
    w_usccs: list[str | None] = []
    w_oids: list[str | None] = []
    cszs: list[int] = []
    is_leads: list[bool] = []
    w_roles: list[str | None] = []
    lot_amts: list[object] = []
    budgets: list[object] = []
    max_prices: list[object] = []
    for upd in resolved:
        orig = by_lid[upd["line_id"]]
        new_lk = str(upd.get("lot_key_norm") or "1")[:256]
        new_fl = upd.get("full_lot_award_cny")
        new_pr = upd.get("pro_rata_amount_cny")
        new_eff = upd.get("effective_amount_cny")
        new_am = upd.get("allocation_method")
        new_as = str(upd.get("attribution_scope") or "lot_exact")
        new_rv = str(upd.get("projection_rule_ver") or PROJECTION_RULE_VER)
        new_wu = upd.get("winner_uscc")
        new_woid = upd.get("winner_org_id")
        new_csz = max(1, int(upd.get("consortium_size") or 1))
        new_lead = bool(upd.get("is_lead"))
        new_wrole = upd.get("winner_role")
        new_la = upd.get("lot_amount_cny")
        new_bud = upd.get("budget_cny")
        new_mp = upd.get("max_price_cny")
        if (
            str(orig.get("lot_key_norm") or "1") != new_lk
            or bool(orig["is_content_dup"]) != bool(upd["is_content_dup"])
            or bool(orig["is_stage_active"]) != bool(upd["is_stage_active"])
            or bool(orig["is_project_active"]) != bool(upd["is_project_active"])
            or bool(orig["is_budget_active"]) != bool(upd["is_budget_active"])
            or orig["superseded_by_line_id"] != upd["superseded_by_line_id"]
            or orig["superseded_reason"] != upd["superseded_reason"]
            or orig.get("full_lot_award_cny") != new_fl
            or orig.get("pro_rata_amount_cny") != new_pr
            or orig.get("effective_amount_cny") != new_eff
            or orig.get("allocation_method") != new_am
            or str(orig.get("attribution_scope") or "lot_exact") != new_as
            or orig.get("projection_rule_ver") != new_rv
            or orig.get("winner_uscc") != new_wu
            or orig.get("winner_org_id") != new_woid
            or int(orig.get("consortium_size") or 1) != new_csz
            or bool(orig.get("is_lead")) != new_lead
            or orig.get("winner_role") != new_wrole
            or orig.get("lot_amount_cny") != new_la
            or orig.get("budget_cny") != new_bud
            or orig.get("max_price_cny") != new_mp
        ):
            lids.append(str(upd["line_id"]))
            lks.append(new_lk)
            sas.append(bool(upd["is_stage_active"]))
            pas.append(bool(upd["is_project_active"]))
            bas.append(bool(upd["is_budget_active"]))
            dups.append(bool(upd["is_content_dup"]))
            sup_bys.append(upd["superseded_by_line_id"])
            sup_reasons.append(upd["superseded_reason"])
            full_lots.append(new_fl)
            pro_ratas.append(new_pr)
            eff_amts.append(new_eff)
            alloc_methods.append(new_am)
            attr_scopes.append(new_as)
            rule_vers.append(new_rv)
            w_usccs.append(new_wu)
            w_oids.append(new_woid)
            cszs.append(new_csz)
            is_leads.append(new_lead)
            w_roles.append(new_wrole)
            lot_amts.append(new_la)
            budgets.append(new_bud)
            max_prices.append(new_mp)

    if lids:
        conn.execute(
            text("""
                UPDATE dom_award_lines AS t
                SET lot_key_norm = u.lot_key_norm,
                    is_content_dup = u.is_dup,
                    is_stage_active = u.sa,
                    is_project_active = u.pa,
                    is_budget_active = u.ba,
                    superseded_by_line_id = u.sup_by,
                    superseded_reason = u.sup_reason,
                    budget_cny = u.budget_cny,
                    max_price_cny = u.max_price_cny,
                    lot_amount_cny = COALESCE(u.lot_amt, t.lot_amount_cny),
                    full_lot_award_cny = u.full_lot,
                    pro_rata_amount_cny = u.pro_rata,
                    effective_amount_cny = u.eff_amt,
                    allocation_method = u.alloc_method,
                    attribution_scope = u.attr_scope,
                    projection_rule_ver = u.rule_ver,
                    winner_uscc = COALESCE(u.w_uscc, t.winner_uscc),
                    winner_org_id = COALESCE(u.w_oid, t.winner_org_id),
                    consortium_size = u.csz,
                    is_lead = u.is_lead,
                    winner_role = COALESCE(u.w_role, t.winner_role),
                    updated_at = now()
                FROM unnest(
                    CAST(:lids AS text[]),
                    CAST(:lks AS text[]),
                    CAST(:dups AS boolean[]),
                    CAST(:sas AS boolean[]),
                    CAST(:pas AS boolean[]),
                    CAST(:bas AS boolean[]),
                    CAST(:sup_bys AS text[]),
                    CAST(:sup_reasons AS text[]),
                    CAST(:full_lots AS numeric[]),
                    CAST(:pro_ratas AS numeric[]),
                    CAST(:eff_amts AS numeric[]),
                    CAST(:alloc_methods AS text[]),
                    CAST(:attr_scopes AS text[]),
                    CAST(:rule_vers AS text[]),
                    CAST(:w_usccs AS text[]),
                    CAST(:w_oids AS text[]),
                    CAST(:cszs AS integer[]),
                    CAST(:is_leads AS boolean[]),
                    CAST(:w_roles AS text[]),
                    CAST(:lot_amts AS numeric[]),
                    CAST(:budgets AS numeric[]),
                    CAST(:max_prices AS numeric[])
                ) AS u(lid, lot_key_norm, is_dup, sa, pa, ba, sup_by, sup_reason, full_lot, pro_rata, eff_amt, alloc_method, attr_scope, rule_ver, w_uscc, w_oid, csz, is_lead, w_role, lot_amt, budget_cny, max_price_cny)
                WHERE t.line_id = u.lid
            """),
            {
                "lids": lids,
                "lks": lks,
                "dups": dups,
                "sas": sas,
                "pas": pas,
                "bas": bas,
                "sup_bys": sup_bys,
                "sup_reasons": sup_reasons,
                "full_lots": full_lots,
                "pro_ratas": pro_ratas,
                "eff_amts": eff_amts,
                "alloc_methods": alloc_methods,
                "attr_scopes": attr_scopes,
                "rule_vers": rule_vers,
                "w_usccs": w_usccs,
                "w_oids": w_oids,
                "cszs": cszs,
                "is_leads": is_leads,
                "w_roles": w_roles,
                "lot_amts": lot_amts,
                "budgets": budgets,
                "max_prices": max_prices,
            },
        )

    promoted_non_dup_fids = sorted({
        str(upd["fact_id"])
        for upd in resolved
        if bool(by_lid[upd["line_id"]]["is_content_dup"]) and not bool(upd["is_content_dup"])
    })
    if promoted_non_dup_fids:
        conn.execute(
            text("""
                UPDATE dom_project_cluster_members
                SET is_content_dup = false
                WHERE cluster_id = :cid
                  AND fact_id = ANY(:fids)
                  AND is_content_dup = true
            """),
            {"cid": cluster_id, "fids": promoted_non_dup_fids},
        )
        conn.execute(
            text("""
                UPDATE dom_notice_canonical_keys
                SET is_content_dup = false,
                    content_dup_of = NULL,
                    updated_at = now()
                WHERE fact_id = ANY(:fids)
                  AND is_content_dup = true
            """),
            {"fids": promoted_non_dup_fids},
        )
        conn.execute(
            text("""
                UPDATE dom_award_brand_lines
                SET is_content_dup = false,
                    updated_at = now()
                WHERE cluster_id = :cid
                  AND fact_id = ANY(:fids)
                  AND is_content_dup = true
            """),
            {"cid": cluster_id, "fids": promoted_non_dup_fids},
        )
        conn.execute(
            text("""
                UPDATE dom_award_item_quotes
                SET is_content_dup = false,
                    updated_at = now()
                WHERE cluster_id = :cid
                  AND fact_id = ANY(:fids)
                  AND is_content_dup = true
            """),
            {"cid": cluster_id, "fids": promoted_non_dup_fids},
        )

    conn.execute(
        text("""
            UPDATE dom_award_brand_lines AS b
            SET lot_key_norm = lk_agg.lk,
                updated_at = now()
            FROM (
                SELECT fact_id, min(lot_key_norm) AS lk
                FROM dom_award_lines
                WHERE cluster_id = :cid
                GROUP BY fact_id
                HAVING count(DISTINCT lot_key_norm) = 1
            ) AS lk_agg
            WHERE b.cluster_id = :cid
              AND b.fact_id = lk_agg.fact_id
              AND (b.lot_key_norm = '1' OR b.lot_key_norm ~ '^[0-9]+::')
              AND b.lot_key_norm IS DISTINCT FROM lk_agg.lk
        """),
        {"cid": cluster_id},
    )
    # Sync 1-to-1 cluster-unified winner_org_id remaps onto dom_award_brand_lines (never merge distinct winners on a shared lot).
    oid_remap: dict[str, str] = {}
    for upd in resolved:
        orig = by_lid[upd["line_id"]]
        old_o = str(orig.get("winner_org_id") or "").strip()
        new_o = str(upd.get("winner_org_id") or "").strip()
        if old_o and new_o and old_o != new_o:
            oid_remap[old_o] = new_o
    if oid_remap:
        for old_o, new_o in oid_remap.items():
            conn.execute(
                text("""
                    UPDATE dom_award_brand_lines
                    SET winner_org_ids = array_replace(winner_org_ids, :old_o, :new_o),
                        updated_at = now()
                    WHERE cluster_id = :cid
                      AND :old_o = ANY(winner_org_ids)
                """),
                {"cid": cluster_id, "old_o": old_o, "new_o": new_o},
            )
    conn.execute(
        text("""
            WITH lot_agg AS (
                SELECT fact_id,
                       lot_key_norm,
                       bool_or(is_stage_active) AS sa,
                       bool_or(is_project_active) AS pa,
                       bool_or(is_budget_active) AS ba
                FROM dom_award_lines
                WHERE cluster_id = :cid
                GROUP BY fact_id, lot_key_norm
            ),
            fact_agg AS (
                SELECT fact_id,
                       bool_or(is_stage_active) AS sa,
                       bool_or(is_project_active) AS pa,
                       bool_or(is_budget_active) AS ba
                FROM dom_award_lines
                WHERE cluster_id = :cid
                GROUP BY fact_id
            ),
            resolved AS (
                SELECT b2.line_id,
                       COALESCE(la.sa, fa.sa) AS sa,
                       COALESCE(la.pa, fa.pa) AS pa,
                       COALESCE(la.ba, fa.ba) AS ba,
                       COALESCE(la.attr_scope, fa.attr_scope, 'lot_exact') AS attr_scope
                FROM dom_award_brand_lines b2
                JOIN (
                    SELECT fact_id,
                           bool_or(is_stage_active) AS sa,
                           bool_or(is_project_active) AS pa,
                           bool_or(is_budget_active) AS ba,
                           CASE WHEN bool_or(attribution_scope = 'project_envelope') THEN 'project_envelope' ELSE 'lot_exact' END AS attr_scope
                    FROM dom_award_lines
                    WHERE cluster_id = :cid
                    GROUP BY fact_id
                ) fa ON fa.fact_id = b2.fact_id
                LEFT JOIN (
                    SELECT fact_id,
                           lot_key_norm,
                           bool_or(is_stage_active) AS sa,
                           bool_or(is_project_active) AS pa,
                           bool_or(is_budget_active) AS ba,
                           CASE WHEN bool_or(attribution_scope = 'project_envelope') THEN 'project_envelope' ELSE 'lot_exact' END AS attr_scope
                    FROM dom_award_lines
                    WHERE cluster_id = :cid
                    GROUP BY fact_id, lot_key_norm
                ) la ON la.fact_id = b2.fact_id AND la.lot_key_norm = b2.lot_key_norm
                WHERE b2.cluster_id = :cid
            )
            UPDATE dom_award_brand_lines AS b
            SET is_stage_active = r.sa,
                is_project_active = r.pa,
                is_budget_active = r.ba,
                attribution_scope = r.attr_scope,
                projection_rule_ver = :rule_ver,
                updated_at = now()
            FROM resolved r
            WHERE b.line_id = r.line_id
              AND (
                  b.is_stage_active IS DISTINCT FROM r.sa
                  OR b.is_project_active IS DISTINCT FROM r.pa
                  OR b.is_budget_active IS DISTINCT FROM r.ba
                  OR b.attribution_scope IS DISTINCT FROM r.attr_scope
                  OR b.projection_rule_ver IS DISTINCT FROM :rule_ver
              )
        """),
        {"cid": cluster_id, "rule_ver": PROJECTION_RULE_VER},
    )
    if ledger_records:
        effective_stage = reopened_stage or reduced.stage
        conn.execute(
            text("""
                UPDATE dom_project_clusters
                SET cluster_stage = :stg, updated_at = now()
                WHERE cluster_id = :cid
                  AND cluster_stage IS DISTINCT FROM :stg
            """),
            {"cid": cluster_id, "stg": effective_stage},
        )
        conn.execute(
            text("""
                UPDATE dom_proc_notices_current c
                SET project_stage = :stg
                FROM dom_project_cluster_members m
                WHERE m.cluster_id = :cid
                  AND c.fact_id = m.fact_id
                  AND c.project_stage IS DISTINCT FROM :stg
            """),
            {"cid": cluster_id, "stg": effective_stage},
        )
        conn.execute(
            text("""
                UPDATE dom_award_lines
                SET project_stage = :stg, updated_at = now()
                WHERE cluster_id = :cid
                  AND project_stage IS DISTINCT FROM :stg
            """),
            {"cid": cluster_id, "stg": effective_stage},
        )
        conn.execute(
            text("""
                UPDATE dom_award_lines
                SET lot_amount_cny = NULL, updated_at = now()
                WHERE cluster_id = :cid
                  AND lot_amount_cny > 50000000000
            """),
            {"cid": cluster_id},
        )
    recompute_cluster_quote_state(conn, cluster_id)
    return len(lids)


def sync_award_lines_for_notice(
    conn: Connection,
    fact: dict,
    *,
    source_id: str,
    source_key: str | None = None,
    cluster_id: str | None = None,
    project_id: str | None = None,
    project_stage: str | None = None,
    is_content_dup: bool | None = None,
    published_at_override: datetime | None = None,
    portal_published_on: object = None,
    first_observed_at: datetime | None = None,
    recompute_cluster: bool = True,
    excluded_sources: AbstractSet[str] | None = None,
) -> dict:
    """Materialize dom_award_lines for a single notice fact_id and recompute affected clusters."""
    fact_id = str(fact["id"])
    prev_clusters = {
        str(r[0])
        for r in conn.execute(
            text("SELECT DISTINCT cluster_id FROM dom_award_lines WHERE fact_id = :fid"),
            {"fid": fact_id},
        ).all()
        if r[0]
    }

    eff_cluster_id = cluster_id
    eff_is_dup = is_content_dup
    if eff_cluster_id is None or eff_is_dup is None:
        m_row = conn.execute(
            text("SELECT cluster_id, is_content_dup FROM dom_project_cluster_members WHERE fact_id = :fid"),
            {"fid": fact_id},
        ).mappings().one_or_none()
        if m_row is not None:
            if eff_cluster_id is None:
                eff_cluster_id = str(m_row["cluster_id"])
            if eff_is_dup is None:
                eff_is_dup = bool(m_row["is_content_dup"])

    eff_project_id = project_id
    eff_project_stage: str | None = project_stage
    eff_pub_override = published_at_override
    if eff_project_id is None or eff_project_stage is None or eff_pub_override is None:
        cur_row = conn.execute(
            text("""
                SELECT project_id, project_stage, published_at, first_observed_at
                FROM dom_proc_notices_current
                WHERE fact_id = :fid
            """),
            {"fid": fact_id},
        ).mappings().one_or_none()
        if cur_row is not None:
            if eff_project_id is None:
                eff_project_id = cur_row["project_id"]
            if eff_project_stage is None:
                eff_project_stage = cur_row["project_stage"]
            if eff_pub_override is None and cur_row["published_at"] is not None:
                eff_pub_override = cur_row["published_at"]
            if first_observed_at is None and cur_row["first_observed_at"] is not None:
                first_observed_at = cur_row["first_observed_at"]

    if not eff_cluster_id:
        eff_cluster_id = eff_project_id or fact_id
    if eff_is_dup is None:
        eff_is_dup = False

    lock_cids = sorted(prev_clusters | {eff_cluster_id})
    _advisory_lock_clusters(conn, lock_cids)

    fact_in = {**fact, "source_key": source_key} if (source_key and "source_key" not in fact) else fact
    lines = extract_award_lines(
        fact_in,
        source_id=source_id,
        cluster_id=eff_cluster_id,
        project_id=eff_project_id,
        project_stage=eff_project_stage,
        is_content_dup=bool(eff_is_dup),
        portal_published_on=portal_published_on,
        first_observed_at=first_observed_at,
        published_at_override=eff_pub_override,
    )

    conn.execute(text("DELETE FROM dom_award_lines WHERE fact_id = :fid"), {"fid": fact_id})
    for row in lines:
        conn.execute(
            _INSERT_AWARD_LINE_SQL,
            {
                **row,
                "attribution_scope": row.get("attribution_scope") or "lot_exact",
                "projection_rule_ver": row.get("projection_rule_ver") or PROJECTION_RULE_VER,
            },
        )

    brand_rows = extract_award_brand_lines(
        fact_in,
        source_id=source_id,
        cluster_id=eff_cluster_id,
        project_id=eff_project_id,
        is_content_dup=bool(eff_is_dup),
        outcome_rows=lines,
        portal_published_on=portal_published_on,
        first_observed_at=first_observed_at,
        published_at_override=eff_pub_override,
    )
    conn.execute(text("DELETE FROM dom_award_brand_lines WHERE fact_id = :fid"), {"fid": fact_id})
    for brow in brand_rows:
        conn.execute(
            _INSERT_BRAND_LINE_SQL,
            {
                **brow,
                "attribution_scope": brow.get("attribution_scope") or "lot_exact",
                "projection_rule_ver": brow.get("projection_rule_ver") or PROJECTION_RULE_VER,
            },
        )
    brand_lines_written = len(brand_rows)

    quotes_written = sync_body_item_quotes_for_notice(
        conn,
        fact_in,
        source_id=source_id,
        cluster_id=eff_cluster_id,
        project_id=eff_project_id,
        is_content_dup=bool(eff_is_dup),
        published_at_override=eff_pub_override,
        portal_published_on=portal_published_on,
        first_observed_at=first_observed_at,
    )

    recomputed = 0
    if recompute_cluster:
        for cid in lock_cids:
            recomputed += recompute_cluster_award_lines(conn, cid, excluded_sources=excluded_sources)

    return {
        "lines_written": len(lines),
        "brand_lines_written": brand_lines_written,
        "quotes_written": quotes_written,
        "cluster_id": eff_cluster_id,
        "recomputed_changes": recomputed,
    }


def backfill_award_lines(
    database,
    *,
    batch_size: int = 500,
    limit: int = 0,
    fact_ids: Sequence[str] = (),
    cluster_ids: Sequence[str] = (),
    only_missing: bool = False,
    dry_run: bool = False,
    emit_outbox: bool = False,
    excluded_sources: AbstractSet[str] | None = None,
) -> dict:
    """Stream notices from dom_proc_notices_current + dom_fact_versions in bounded keyset batches."""
    batch_size = max(1, min(int(batch_size), 500))
    scanned = 0
    lines_written = 0
    brand_lines_written = 0
    clusters_touched: set[str] = set()
    clusters_recomputed = 0
    outbox_events_emitted = 0
    errors: list[dict] = []

    explicit_fids = [f.strip() for f in fact_ids if f and f.strip()]
    explicit_cids = [c.strip() for c in cluster_ids if c and c.strip()]
    if explicit_cids and not explicit_fids:
        with database.tx() as conn:
            rows = conn.execute(
                text("""
                    SELECT DISTINCT fact_id
                    FROM dom_project_cluster_members
                    WHERE cluster_id = ANY(:cids)
                    ORDER BY fact_id ASC
                """),
                {"cids": explicit_cids},
            ).all()
            explicit_fids = [str(r[0]) for r in rows]

    cursor = ""
    offset_explicit = 0
    while True:
        if limit and scanned >= limit:
            break
        take = min(batch_size, limit - scanned) if limit else batch_size

        with database.tx() as conn:
            join_cluster = "LEFT JOIN dom_project_cluster_members m ON m.fact_id = c.fact_id"
            cluster_cols = "m.cluster_id AS cluster_id, COALESCE(m.is_content_dup, false) AS is_content_dup"
            missing_clause = (
                "AND NOT EXISTS (SELECT 1 FROM dom_award_lines al WHERE al.fact_id = c.fact_id)"
                if only_missing
                else ""
            )

            if explicit_fids:
                chunk_fids = explicit_fids[offset_explicit : offset_explicit + take]
                offset_explicit += len(chunk_fids)
                if not chunk_fids:
                    break
                rows = conn.execute(
                    text(f"""
                        SELECT c.fact_id, c.source_id, df.source_key, c.project_id, c.project_stage,
                               c.published_at, c.first_observed_at,
                               {cluster_cols},
                               dv.content
                        FROM dom_proc_notices_current c
                        JOIN dom_facts df ON df.id = c.fact_id
                        JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                        {join_cluster}
                        WHERE c.fact_id = ANY(:fids)
                          {missing_clause}
                        ORDER BY c.fact_id ASC
                    """),
                    {"fids": chunk_fids},
                ).mappings().all()
            else:
                rows = conn.execute(
                    text(f"""
                        SELECT c.fact_id, c.source_id, df.source_key, c.project_id, c.project_stage,
                               c.published_at, c.first_observed_at,
                               {cluster_cols},
                               dv.content
                        FROM dom_proc_notices_current c
                        JOIN dom_facts df ON df.id = c.fact_id
                        JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                        {join_cluster}
                        WHERE c.fact_id > :after
                          {missing_clause}
                        ORDER BY c.fact_id ASC
                        LIMIT :limit
                    """),
                    {"after": cursor, "limit": take},
                ).mappings().all()

            if not rows:
                break

            batch_clusters: set[str] = set()
            batch_fids: list[str] = []
            for r in rows:
                cursor = str(r["fact_id"])
                scanned += 1
                try:
                    with conn.begin_nested():
                        res = sync_award_lines_for_notice(
                            conn,
                            r["content"],
                            source_id=str(r["source_id"]),
                            source_key=str(r["source_key"]) if r.get("source_key") else None,
                            cluster_id=str(r["cluster_id"]) if r["cluster_id"] else None,
                            project_id=r["project_id"],
                            project_stage=r["project_stage"],
                            is_content_dup=bool(r["is_content_dup"]),
                            published_at_override=r["published_at"],
                            first_observed_at=r["first_observed_at"],
                            recompute_cluster=False,
                            excluded_sources=excluded_sources,
                        )
                    lines_written += int(res["lines_written"])
                    brand_lines_written += int(res.get("brand_lines_written", 0))
                    batch_fids.append(str(r["fact_id"]))
                    if res["cluster_id"]:
                        batch_clusters.add(str(res["cluster_id"]))
                except Exception as exc:  # noqa: BLE001
                    errors.append({"fact_id": str(r["fact_id"]), "error": str(exc)[:200]})

            for cid in sorted(batch_clusters):
                clusters_touched.add(cid)
                recompute_cluster_award_lines(conn, cid, excluded_sources=excluded_sources)
                clusters_recomputed += 1

            if emit_outbox and not dry_run and batch_fids:
                from .clusters import _emit_fact_upserted_outbox

                outbox_events_emitted += _emit_fact_upserted_outbox(conn, batch_fids)

            if dry_run:
                conn.rollback()

    # Summarize final counts (outside rolled-back dry_run, read-only).
    stage_active = 0
    project_active = 0
    budget_active = 0
    brand_rows_total = 0
    alloc_breakdown: dict[str, int] = {}
    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        summary_row = conn.execute(
            text("""
                SELECT
                    count(*) FILTER (WHERE is_stage_active) AS sa,
                    count(*) FILTER (WHERE is_project_active) AS pa,
                    count(*) FILTER (WHERE is_budget_active) AS ba
                FROM dom_award_lines
            """)
        ).one()
        stage_active = int(summary_row[0] or 0)
        project_active = int(summary_row[1] or 0)
        budget_active = int(summary_row[2] or 0)
        for am, cnt in conn.execute(
            text("SELECT allocation_method, count(*) FROM dom_award_lines GROUP BY allocation_method ORDER BY count(*) DESC")
        ).all():
            alloc_breakdown[str(am)] = int(cnt)
        brand_rows_total = int(conn.execute(text("SELECT count(*) FROM dom_award_brand_lines")).scalar_one() or 0)

    return {
        "notices_scanned": scanned,
        "clusters_recomputed": clusters_recomputed,
        "unique_clusters_touched": len(clusters_touched),
        "lines_written": lines_written,
        "brand_lines_written": brand_lines_written,
        "stage_active_lines": stage_active,
        "project_active_lines": project_active,
        "budget_active_lines": budget_active,
        "brand_lines_total": brand_rows_total,
        "allocation_breakdown": alloc_breakdown,
        "errors": errors[:20],
        "error_count": len(errors),
        "outbox_events_emitted": outbox_events_emitted,
        "dry_run": dry_run,
    }


def _recompute_clusters_list(
    database,
    cluster_ids: Sequence[str],
    *,
    excluded_sources: AbstractSet[str],
    batch_size: int = 200,
    dry_run: bool = False,
) -> dict:
    """Recompute activity flags across a bounded list of cluster_ids."""
    chunk_size = max(1, min(int(batch_size), 500))
    clusters_recomputed = 0
    rows_changed = 0
    errors: list[dict] = []
    for idx in range(0, len(cluster_ids), chunk_size):
        chunk = cluster_ids[idx : idx + chunk_size]
        with database.tx() as conn:
            for cid in chunk:
                try:
                    with conn.begin_nested():
                        rows_changed += recompute_cluster_award_lines(
                            conn, cid, excluded_sources=excluded_sources
                        )
                    clusters_recomputed += 1
                except Exception as exc:  # noqa: BLE001
                    errors.append({"cluster_id": cid, "error": str(exc)[:200]})
            if dry_run:
                conn.rollback()

    return {
        "excluded_sources_count": len(excluded_sources),
        "clusters_found": len(cluster_ids),
        "clusters_recomputed": clusters_recomputed,
        "rows_changed": rows_changed,
        "errors": errors[:20],
        "error_count": len(errors),
        "dry_run": dry_run,
    }


def repair_b2_award_lines(
    database,
    *,
    excluded_sources: AbstractSet[str] | None = None,
    batch_size: int = 500,
    dry_run: bool = False,
) -> dict:
    """Fast targeted repair for Milestone B2 fields (buyer arrays, multi-winner brands, hyphenated section lots)."""
    eff_excluded = _load_default_excluded_sources() if excluded_sources is None else frozenset(str(s) for s in excluded_sources if s)
    chunk_lines = 5000
    buyer_arrays_updated = 0

    line_cursor = ""
    while True:
        with database.tx() as conn:
            target_lids = [
                str(r[0])
                for r in conn.execute(
                    text("""
                        SELECT line_id
                        FROM dom_award_lines
                        WHERE line_id > :after
                          AND buyer_org_id IS NOT NULL
                          AND buyer_org_ids = '{}'
                        ORDER BY line_id ASC
                        LIMIT :lim
                    """),
                    {"after": line_cursor, "lim": chunk_lines},
                ).all()
            ]
            if not target_lids:
                break
            line_cursor = target_lids[-1]
            res_upd = conn.execute(
                text("""
                    UPDATE dom_award_lines
                    SET buyer_names = CASE WHEN buyer_name IS NOT NULL AND buyer_name <> '' THEN ARRAY[buyer_name] ELSE '{}' END,
                        buyer_org_ids = ARRAY[buyer_org_id],
                        updated_at = now()
                    WHERE line_id = ANY(:lids)
                """),
                {"lids": target_lids},
            )
            buyer_arrays_updated += int(res_upd.rowcount or 0)
            if dry_run:
                conn.rollback()

    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        fids: set[str] = set()
        for (fid,) in conn.execute(
            text("SELECT DISTINCT fact_id FROM dom_award_brand_lines WHERE array_length(winner_org_ids, 1) > 1")
        ).all():
            if fid:
                fids.add(str(fid))
        buyer_sep_re = r"([、,，/;；&+\r\n]|(?:公司|院|局|委|校|厅|部|所|馆|站|社|行|学|处|心|署|办|会)[和及与])"
        for (fid,) in conn.execute(
            text("""
                SELECT c.fact_id
                FROM dom_proc_notices_current c
                JOIN dom_facts df ON df.id = c.fact_id
                JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                WHERE COALESCE(dv.content->'buyer'->>'name_raw', c.buyer_name, '') ~ :buyer_sep_re
                   OR COALESCE(c.buyer_name, '') ~ :buyer_sep_re
                   OR COALESCE(dv.content->'project_owner'->>'name_raw', '') <> ''
            """),
            {"buyer_sep_re": buyer_sep_re},
        ).all():
            if fid:
                fids.add(str(fid))
        hyph_lot_re = r"[A-Za-z]{1,12}[-_][0-9]{1,3}\s*(标段|标包|分包|包件|标项)"
        for (fid,) in conn.execute(
            text("""
                SELECT DISTINCT m.fact_id
                FROM dom_project_cluster_members m
                JOIN dom_proc_notices_current c ON c.fact_id = m.fact_id
                WHERE m.cluster_id IN (
                    SELECT cluster_id
                    FROM dom_project_cluster_members
                    GROUP BY cluster_id
                    HAVING count(*) >= 2
                )
                  AND (
                      c.title ~ :hyph_lot_re
                      OR EXISTS (
                          SELECT 1
                          FROM dom_award_lines al
                          WHERE al.fact_id = m.fact_id
                            AND al.lot_name ~ :hyph_lot_re
                      )
                  )
            """),
            {"hyph_lot_re": hyph_lot_re},
        ).all():
            if fid:
                fids.add(str(fid))

    sorted_fids = sorted(fids)
    rebackfill = (
        backfill_award_lines(
            database,
            batch_size=batch_size,
            fact_ids=sorted_fids,
            dry_run=dry_run,
            excluded_sources=eff_excluded,
        )
        if sorted_fids
        else {
            "notices_scanned": 0,
            "clusters_recomputed": 0,
            "unique_clusters_touched": 0,
            "lines_written": 0,
            "brand_lines_written": 0,
            "errors": [],
            "error_count": 0,
            "dry_run": dry_run,
        }
    )
    return {
        "buyer_arrays_updated": buyer_arrays_updated,
        "target_fact_ids": len(sorted_fids),
        "rebackfill": rebackfill,
        "error_count": int(rebackfill.get("error_count", 0)),
        "dry_run": dry_run,
    }


def recompute_excluded_clusters(
    database,
    *,
    excluded_sources: AbstractSet[str] | None = None,
    batch_size: int = 200,
    dry_run: bool = False,
) -> dict:
    """Recompute cluster activity flags for every cluster touching excluded/revoked or previously source_excluded rows."""
    eff_excluded = _load_default_excluded_sources() if excluded_sources is None else frozenset(str(s) for s in excluded_sources if s)
    excl_list = sorted(eff_excluded)

    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        if excl_list:
            cluster_ids = [
                str(r[0])
                for r in conn.execute(
                    text("""
                        SELECT DISTINCT cluster_id
                        FROM dom_award_lines
                        WHERE cluster_id IS NOT NULL
                          AND (source_id = ANY(:excl) OR superseded_reason = 'source_excluded')
                        ORDER BY cluster_id ASC
                    """),
                    {"excl": excl_list},
                ).all()
                if r[0]
            ]
        else:
            cluster_ids = [
                str(r[0])
                for r in conn.execute(
                    text("""
                        SELECT DISTINCT cluster_id
                        FROM dom_award_lines
                        WHERE cluster_id IS NOT NULL
                          AND superseded_reason = 'source_excluded'
                        ORDER BY cluster_id ASC
                    """)
                ).all()
                if r[0]
            ]

    return _recompute_clusters_list(
        database,
        cluster_ids,
        excluded_sources=eff_excluded,
        batch_size=batch_size,
        dry_run=dry_run,
    )


def recompute_b23_clusters(
    database,
    *,
    excluded_sources: AbstractSet[str] | None = None,
    batch_size: int = 200,
    dry_run: bool = False,
) -> dict:
    """Recompute all clusters affected by B2.3 fixes (source exclusion, content_dup failover, or lot_key='1' multi-fact disambiguation)."""
    eff_excluded = _load_default_excluded_sources() if excluded_sources is None else frozenset(str(s) for s in excluded_sources if s)
    excl_list = sorted(eff_excluded)

    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        cluster_ids = [
            str(r[0])
            for r in conn.execute(
                text("""
                    WITH multi_slot1 AS (
                        SELECT cluster_id
                        FROM dom_award_lines
                        WHERE cluster_id IS NOT NULL
                          AND (lot_key_norm = '1' OR starts_with(lot_key_norm, '1::'))
                        GROUP BY cluster_id, stage
                        HAVING count(DISTINCT fact_id) >= 2
                    ),
                    dup_or_excl AS (
                        SELECT DISTINCT cluster_id
                        FROM dom_award_lines
                        WHERE cluster_id IS NOT NULL
                          AND (
                              is_content_dup = true
                              OR superseded_reason = 'source_excluded'
                              OR (cardinality(CAST(:excl AS text[])) > 0 AND source_id = ANY(:excl))
                          )
                    )
                    SELECT DISTINCT cluster_id
                    FROM (
                        SELECT cluster_id FROM multi_slot1
                        UNION
                        SELECT cluster_id FROM dup_or_excl
                    ) u
                    ORDER BY cluster_id ASC
                """),
                {"excl": excl_list},
            ).all()
            if r[0]
        ]

    return _recompute_clusters_list(
        database,
        cluster_ids,
        excluded_sources=eff_excluded,
        batch_size=batch_size,
        dry_run=dry_run,
    )
