"""Application service synchronizing & backfilling independent SKU quotes (dom_award_item_quotes)."""
from __future__ import annotations

from collections.abc import Sequence, Set as AbstractSet
from datetime import datetime
import re
from typing import Any

from sqlalchemy import Connection, text

from ..domain.award_item_quotes import extract_body_item_quotes
from .source_catalog import load_default_excluded_sources

_SNP_RE = re.compile(r"^snp_[0-9A-HJKMNP-TV-Z]{26}$")
_EXR_RE = re.compile(r"^exr_[0-9A-HJKMNP-TV-Z]{26}$")

_INSERT_QUOTE_SQL = text("""
    INSERT INTO dom_award_item_quotes (
        quote_id, fact_id, fact_version, snapshot_ref, revision_ref,
        source_id, notice_type, project_id, cluster_id, lot_key_norm,
        quote_source, attachment_sha256, attachment_name, parser_version, row_ordinal,
        item_name, item_name_norm, brand_raw, brand_canonical, model_raw, model_norm,
        spec_raw, manufacturer_name, manufacturer_org_id,
        winner_name, winner_org_id, buyer_name, buyer_org_id,
        region_code, province_code, categories, published_at, observed_at,
        quantity_value, quantity_unit_raw, quantity_unit_norm,
        unit_price_cny, unit_price_unit_raw, unit_price_unit_norm,
        total_price_cny, tax_regime, delivery_scope,
        price_basis, is_comparable_unit_price, comparability_reason,
        arithmetic_checked, arithmetic_consistent,
        is_stage_active, is_project_active, is_content_dup,
        item_evidence_ref, brand_evidence_ref, model_evidence_ref,
        unit_price_evidence_ref, total_price_evidence_ref, winner_evidence_ref
    )
    VALUES (
        :quote_id, :fact_id, :fact_version, :snapshot_ref, :revision_ref,
        :source_id, :notice_type, :project_id, :cluster_id, :lot_key_norm,
        :quote_source, :attachment_sha256, :attachment_name, :parser_version, :row_ordinal,
        :item_name, :item_name_norm, :brand_raw, :brand_canonical, :model_raw, :model_norm,
        :spec_raw, :manufacturer_name, :manufacturer_org_id,
        :winner_name, :winner_org_id, :buyer_name, :buyer_org_id,
        :region_code, :province_code, :categories, :published_at, :observed_at,
        :quantity_value, :quantity_unit_raw, :quantity_unit_norm,
        :unit_price_cny, :unit_price_unit_raw, :unit_price_unit_norm,
        :total_price_cny, :tax_regime, :delivery_scope,
        :price_basis, :is_comparable_unit_price, :comparability_reason,
        :arithmetic_checked, :arithmetic_consistent,
        :is_stage_active, :is_project_active, :is_content_dup,
        :item_evidence_ref, :brand_evidence_ref, :model_evidence_ref,
        :unit_price_evidence_ref, :total_price_evidence_ref, :winner_evidence_ref
    )
""")


def _resolve_fact_version_refs(
    conn: Connection,
    fact_id: str,
    fact: dict,
    *,
    fact_version: int | None = None,
    snapshot_ref: str | None = None,
    revision_ref: str | None = None,
) -> tuple[int, str, str] | None:
    fv = fact_version if fact_version is not None else fact.get("version")
    sref = snapshot_ref or fact.get("snapshot_ref")
    rref = revision_ref or fact.get("revision_ref")
    if (
        fv is not None
        and isinstance(sref, str)
        and _SNP_RE.fullmatch(sref)
        and isinstance(rref, str)
        and _EXR_RE.fullmatch(rref)
    ):
        return int(fv), sref, rref
    row = conn.execute(
        text("""
            SELECT f.current_version, dv.snapshot_ref, dv.revision_ref
            FROM dom_facts f
            JOIN dom_fact_versions dv
              ON dv.fact_id = f.id AND dv.version = f.current_version
            WHERE f.id = :fid
        """),
        {"fid": fact_id},
    ).one_or_none()
    if row is None:
        return None
    eff_fv, eff_sref, eff_rref = int(row[0]), str(row[1] or ""), str(row[2] or "")
    if not (_SNP_RE.fullmatch(eff_sref) and _EXR_RE.fullmatch(eff_rref)):
        return None
    return eff_fv, eff_sref, eff_rref


def sync_body_item_quotes_for_notice(
    conn: Connection,
    fact: dict,
    *,
    source_id: str,
    fact_version: int | None = None,
    snapshot_ref: str | None = None,
    revision_ref: str | None = None,
    cluster_id: str | None = None,
    project_id: str | None = None,
    is_content_dup: bool = False,
    published_at_override: datetime | None = None,
    portal_published_on: object = None,
    first_observed_at: datetime | None = None,
    excluded_sources: AbstractSet[str] | None = None,
) -> int:
    """Replace body/contract SKU quotes for one notice without clobbering current boq_attachment rows."""
    fact_id = str(fact["id"])
    eff_excluded = load_default_excluded_sources() if excluded_sources is None else frozenset(excluded_sources)
    if source_id in eff_excluded:
        conn.execute(
            text("DELETE FROM dom_award_item_quotes WHERE fact_id = :fid"),
            {"fid": fact_id},
        )
        return 0
    resolved = _resolve_fact_version_refs(
        conn,
        fact_id,
        fact,
        fact_version=fact_version,
        snapshot_ref=snapshot_ref,
        revision_ref=revision_ref,
    )
    conn.execute(
        text("""
            DELETE FROM dom_award_item_quotes
            WHERE fact_id = :fid
              AND quote_source IN ('body_item', 'contract_item')
        """),
        {"fid": fact_id},
    )
    if resolved is None:
        return 0
    eff_fv, eff_sref, eff_rref = resolved

    # Advance any surviving attachment BoQ rows onto the new fact_version so FK (fact_id, fact_version) stays current.
    conn.execute(
        text("""
            UPDATE dom_award_item_quotes
            SET fact_version = :fv,
                cluster_id = COALESCE(:cid, cluster_id),
                project_id = COALESCE(:pid, project_id),
                is_content_dup = :dup,
                updated_at = now()
            WHERE fact_id = :fid
              AND quote_source = 'boq_attachment'
              AND (fact_version IS DISTINCT FROM :fv OR cluster_id IS DISTINCT FROM COALESCE(:cid, cluster_id) OR project_id IS DISTINCT FROM COALESCE(:pid, project_id) OR is_content_dup IS DISTINCT FROM :dup)
        """),
        {
            "fid": fact_id,
            "fv": eff_fv,
            "cid": cluster_id,
            "pid": project_id,
            "dup": bool(is_content_dup),
        },
    )

    rows = extract_body_item_quotes(
        fact,
        source_id=source_id,
        fact_version=eff_fv,
        snapshot_ref=eff_sref,
        revision_ref=eff_rref,
        cluster_id=cluster_id,
        project_id=project_id,
        is_content_dup=bool(is_content_dup),
        published_at_override=published_at_override,
        portal_published_on=portal_published_on,
        first_observed_at=first_observed_at,
    )
    for row in rows:
        conn.execute(_INSERT_QUOTE_SQL, row)
    return len(rows)


def upsert_boq_item_quotes(
    conn: Connection,
    *,
    fact_id: str,
    attachment_sha256: str,
    quote_rows: Sequence[dict[str, Any]],
) -> int:
    """Atomically replace async BoQ attachment quotes for one (fact_id, attachment_sha256)."""
    if not fact_id or not attachment_sha256:
        return 0
    cid = conn.execute(
        text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = :fid"),
        {"fid": fact_id},
    ).scalar_one_or_none()
    if cid:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"awl:{cid}"})
    conn.execute(
        text("""
            DELETE FROM dom_award_item_quotes
            WHERE fact_id = :fid
              AND quote_source = 'boq_attachment'
              AND attachment_sha256 = :sha
        """),
        {"fid": fact_id, "sha": attachment_sha256},
    )
    for row in quote_rows:
        conn.execute(_INSERT_QUOTE_SQL, row)
    return len(quote_rows)


def recompute_cluster_quote_state(conn: Connection, cluster_id: str) -> int:
    """Propagate resolved lot_key_norm and stage/project activity from dom_award_lines onto dom_award_item_quotes."""
    if not cluster_id:
        return 0
    lk_res = conn.execute(
        text("""
            UPDATE dom_award_item_quotes AS q
            SET lot_key_norm = lk_agg.lk,
                updated_at = now()
            FROM (
                SELECT fact_id, min(lot_key_norm) AS lk
                FROM dom_award_lines
                WHERE cluster_id = :cid
                GROUP BY fact_id
                HAVING count(DISTINCT lot_key_norm) = 1
            ) AS lk_agg
            WHERE q.cluster_id = :cid
              AND q.fact_id = lk_agg.fact_id
              AND (q.lot_key_norm = '1' OR starts_with(q.lot_key_norm, '1::'))
              AND q.lot_key_norm IS DISTINCT FROM lk_agg.lk
        """),
        {"cid": cluster_id},
    )
    act_res = conn.execute(
        text("""
            WITH lot_agg AS (
                SELECT fact_id,
                       lot_key_norm,
                       bool_or(is_stage_active) AS sa,
                       bool_or(is_project_active) AS pa
                FROM dom_award_lines
                WHERE cluster_id = :cid
                GROUP BY fact_id, lot_key_norm
            ),
            fact_agg AS (
                SELECT fact_id,
                       bool_or(is_stage_active) AS sa,
                       bool_or(is_project_active) AS pa
                FROM dom_award_lines
                WHERE cluster_id = :cid
                GROUP BY fact_id
            ),
            resolved AS (
                SELECT q2.quote_id,
                       COALESCE(la.sa, fa.sa, true) AS sa,
                       COALESCE(la.pa, fa.pa, true) AS pa
                FROM dom_award_item_quotes q2
                JOIN fact_agg fa ON fa.fact_id = q2.fact_id
                LEFT JOIN lot_agg la ON la.fact_id = q2.fact_id AND la.lot_key_norm = q2.lot_key_norm
                WHERE q2.cluster_id = :cid
            )
            UPDATE dom_award_item_quotes AS q
            SET is_stage_active = r.sa,
                is_project_active = r.pa,
                updated_at = now()
            FROM resolved r
            WHERE q.quote_id = r.quote_id
              AND (
                  q.is_stage_active IS DISTINCT FROM r.sa
                  OR q.is_project_active IS DISTINCT FROM r.pa
              )
        """),
        {"cid": cluster_id},
    )
    dedup_res = conn.execute(
        text("""
            WITH scope_projects AS (
                SELECT DISTINCT project_id
                FROM dom_award_item_quotes
                WHERE cluster_id = :cid AND project_id IS NOT NULL
            ),
            ranked AS (
                SELECT quote_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY
                               COALESCE(project_id, cluster_id, fact_id),
                               lot_key_norm,
                               COALESCE(NULLIF(model_norm, ''), item_name_norm),
                               COALESCE(unit_price_unit_norm, 'unknown'),
                               COALESCE(NULLIF(winner_org_id, ''), lower(regexp_replace(COALESCE(winner_name, ''), '\\s+', '', 'g')), '')
                           ORDER BY
                               (CASE quote_source WHEN 'boq_attachment' THEN 0 WHEN 'contract_item' THEN 1 ELSE 2 END) ASC,
                               (CASE WHEN is_comparable_unit_price THEN 0 ELSE 1 END) ASC,
                               (CASE WHEN tax_regime <> 'unknown' THEN 0 ELSE 1 END) ASC,
                               published_at ASC NULLS LAST,
                               quote_id ASC
                       ) AS rn,
                       MIN(fact_id) OVER (
                           PARTITION BY
                               COALESCE(project_id, cluster_id, fact_id),
                               lot_key_norm,
                               COALESCE(NULLIF(model_norm, ''), item_name_norm),
                               COALESCE(unit_price_unit_norm, 'unknown'),
                               COALESCE(NULLIF(winner_org_id, ''), lower(regexp_replace(COALESCE(winner_name, ''), '\\s+', '', 'g')), '')
                       ) AS min_fid,
                       MAX(fact_id) OVER (
                           PARTITION BY
                               COALESCE(project_id, cluster_id, fact_id),
                               lot_key_norm,
                               COALESCE(NULLIF(model_norm, ''), item_name_norm),
                               COALESCE(unit_price_unit_norm, 'unknown'),
                               COALESCE(NULLIF(winner_org_id, ''), lower(regexp_replace(COALESCE(winner_name, ''), '\\s+', '', 'g')), '')
                       ) AS max_fid
                FROM dom_award_item_quotes
                WHERE (cluster_id = :cid OR project_id IN (SELECT project_id FROM scope_projects))
                  AND is_project_active = true
                  AND is_stage_active = true
                  AND NOT is_content_dup
            )
            UPDATE dom_award_item_quotes AS q
            SET is_project_active = false,
                updated_at = now()
            FROM ranked r
            WHERE q.quote_id = r.quote_id
              AND r.min_fid <> r.max_fid
              AND r.rn > 1
        """),
        {"cid": cluster_id},
    )
    mirror_dedup_res = conn.execute(
        text("""
            WITH scope_projects AS (
                SELECT DISTINCT project_id
                FROM dom_award_item_quotes
                WHERE cluster_id = :cid AND project_id IS NOT NULL
            ),
            mirror_ranked AS (
                SELECT quote_id,
                       lot_key_norm,
                       ROW_NUMBER() OVER (
                           PARTITION BY
                               COALESCE(project_id, cluster_id, fact_id),
                               item_name_norm,
                               COALESCE(model_norm, ''),
                               unit_price_cny,
                               COALESCE(NULLIF(winner_org_id, ''), lower(regexp_replace(COALESCE(winner_name, ''), '\\s+', '', 'g')), '')
                           ORDER BY
                               (CASE WHEN lot_key_norm <> '1' THEN 0 ELSE 1 END) ASC,
                               (CASE quote_source WHEN 'boq_attachment' THEN 0 WHEN 'contract_item' THEN 1 ELSE 2 END) ASC,
                               (CASE WHEN is_comparable_unit_price THEN 0 ELSE 1 END) ASC,
                               published_at ASC NULLS LAST,
                               quote_id ASC
                       ) AS rn,
                       MIN(fact_id) OVER (
                           PARTITION BY
                               COALESCE(project_id, cluster_id, fact_id),
                               item_name_norm,
                               COALESCE(model_norm, ''),
                               unit_price_cny,
                               COALESCE(NULLIF(winner_org_id, ''), lower(regexp_replace(COALESCE(winner_name, ''), '\\s+', '', 'g')), '')
                       ) AS min_fid,
                       MAX(fact_id) OVER (
                           PARTITION BY
                               COALESCE(project_id, cluster_id, fact_id),
                               item_name_norm,
                               COALESCE(model_norm, ''),
                               unit_price_cny,
                               COALESCE(NULLIF(winner_org_id, ''), lower(regexp_replace(COALESCE(winner_name, ''), '\\s+', '', 'g')), '')
                       ) AS max_fid,
                       BOOL_OR(lot_key_norm = '1') OVER (
                           PARTITION BY
                               COALESCE(project_id, cluster_id, fact_id),
                               item_name_norm,
                               COALESCE(model_norm, ''),
                               unit_price_cny,
                               COALESCE(NULLIF(winner_org_id, ''), lower(regexp_replace(COALESCE(winner_name, ''), '\\s+', '', 'g')), '')
                       ) AS has_lot1,
                       BOOL_OR(lot_key_norm <> '1') OVER (
                           PARTITION BY
                               COALESCE(project_id, cluster_id, fact_id),
                               item_name_norm,
                               COALESCE(model_norm, ''),
                               unit_price_cny,
                               COALESCE(NULLIF(winner_org_id, ''), lower(regexp_replace(COALESCE(winner_name, ''), '\\s+', '', 'g')), '')
                       ) AS has_named_lot
                FROM dom_award_item_quotes
                WHERE (cluster_id = :cid OR project_id IN (SELECT project_id FROM scope_projects))
                  AND is_project_active = true
                  AND is_stage_active = true
                  AND NOT is_content_dup
                  AND unit_price_cny IS NOT NULL
            )
            UPDATE dom_award_item_quotes AS q
            SET is_project_active = false,
                updated_at = now()
            FROM mirror_ranked r
            WHERE q.quote_id = r.quote_id
              AND r.min_fid <> r.max_fid
              AND r.has_lot1
              AND r.has_named_lot
              AND r.rn > 1
              AND q.lot_key_norm = '1'
        """),
        {"cid": cluster_id},
    )
    return int((lk_res.rowcount or 0) + (act_res.rowcount or 0) + (dedup_res.rowcount or 0) + (mirror_dedup_res.rowcount or 0))


def backfill_body_item_quotes(
    database,
    *,
    batch_size: int = 200,
    dry_run: bool = False,
    notice_types: tuple[str, ...] = ("award", "contract"),
    excluded_sources: AbstractSet[str] | None = None,
) -> dict[str, Any]:
    """Keyset-paginated idempotent backfill of body/contract SKU quotes into dom_award_item_quotes."""
    take = max(1, min(int(batch_size), 500))
    cursor = ""
    notices_scanned = 0
    quotes_written = 0
    excluded_quotes_deleted = 0
    clusters_recomputed: set[str] = set()
    nts = [str(nt).strip().lower() for nt in notice_types if str(nt).strip()]
    eff_excluded = load_default_excluded_sources() if excluded_sources is None else frozenset(
        str(s).strip() for s in excluded_sources if str(s).strip()
    )
    excl_list = sorted(eff_excluded)

    if excl_list:
        with database.tx() as conn:
            del_res = conn.execute(
                text("DELETE FROM dom_award_item_quotes WHERE source_id = ANY(CAST(:excl AS text[]))"),
                {"excl": excl_list},
            )
            excluded_quotes_deleted = int(del_res.rowcount or 0)
            if dry_run:
                conn.rollback()

    excl_sql = "AND c.source_id <> ALL(CAST(:excl AS text[]))" if excl_list else ""

    while True:
        with database.tx() as conn:
            q_params: dict[str, Any] = {"after": cursor, "nts": nts, "take": take}
            if excl_list:
                q_params["excl"] = excl_list
            rows = conn.execute(
                text(f"""
                    SELECT
                        c.fact_id,
                        c.source_id,
                        c.project_id,
                        c.published_at,
                        c.first_observed_at,
                        f.source_key,
                        f.current_version,
                        dv.snapshot_ref,
                        dv.revision_ref,
                        dv.content,
                        pcm.cluster_id,
                        COALESCE(pcm.is_content_dup, false) AS is_content_dup
                    FROM dom_proc_notices_current c
                    JOIN dom_facts f ON f.id = c.fact_id
                    JOIN dom_fact_versions dv
                      ON dv.fact_id = c.fact_id AND dv.version = f.current_version
                    LEFT JOIN dom_project_cluster_members pcm ON pcm.fact_id = c.fact_id
                    WHERE c.fact_id > :after
                      AND c.notice_type = ANY(:nts)
                      {excl_sql}
                    ORDER BY c.fact_id ASC
                    LIMIT :take
                """),
                q_params,
            ).mappings().all()
            if not rows:
                break
            for row in rows:
                fid = str(row["fact_id"])
                cursor = fid
                notices_scanned += 1
                fact_in = dict(row["content"]) if isinstance(row["content"], dict) else {}
                fact_in["id"] = fid
                fact_in["version"] = int(row["current_version"])
                fact_in["snapshot_ref"] = row["snapshot_ref"]
                fact_in["revision_ref"] = row["revision_ref"]
                cid = str(row["cluster_id"]) if row["cluster_id"] else (str(row["project_id"]) if row["project_id"] else fid)
                written = sync_body_item_quotes_for_notice(
                    conn,
                    fact_in,
                    source_id=str(row["source_id"]),
                    fact_version=int(row["current_version"]),
                    snapshot_ref=str(row["snapshot_ref"]),
                    revision_ref=str(row["revision_ref"]),
                    cluster_id=cid,
                    project_id=str(row["project_id"]) if row["project_id"] else None,
                    is_content_dup=bool(row["is_content_dup"]),
                    published_at_override=row["published_at"],
                    first_observed_at=row["first_observed_at"],
                    excluded_sources=eff_excluded,
                )
                quotes_written += written
                if written > 0 and cid:
                    clusters_recomputed.add(cid)
            if dry_run:
                conn.rollback()

    recompute_changes = 0
    if not dry_run and clusters_recomputed:
        sorted_cids = sorted(clusters_recomputed)
        for i in range(0, len(sorted_cids), 100):
            chunk = sorted_cids[i : i + 100]
            with database.tx() as conn:
                for cid in chunk:
                    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"awl:{cid}"})
                    recompute_changes += recompute_cluster_quote_state(conn, cid)

    return {
        "notices_scanned": notices_scanned,
        "quotes_written": quotes_written,
        "excluded_quotes_deleted": excluded_quotes_deleted,
        "clusters_recomputed": len(clusters_recomputed),
        "recompute_changes": recompute_changes,
        "dry_run": dry_run,
    }
