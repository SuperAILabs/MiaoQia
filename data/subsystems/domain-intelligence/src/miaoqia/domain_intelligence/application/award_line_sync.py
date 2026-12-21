"""Write-side single-source-of-truth projector syncing project metadata onto award and brand lines."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import Connection, text


class AwardLineProjectSyncService:
    """Keeps dom_award_lines and dom_award_brand_lines synchronized with dom_proc_notices_current.

    All write-side project linking, consolidation, and cluster recomputation call sites delegate
    here inside the same PostgreSQL transaction so derived read/aggregate tables never lag or
    drift from canonical notice project linkage.
    """

    @staticmethod
    def sync_project_metadata_for_notices(
        conn: Connection,
        *,
        notice_ids: Sequence[str],
        project_id: str | None,
        project_stage: str | None,
        project_region: str | None = None,
    ) -> tuple[int, int]:
        """Synchronize project_id, project_stage, and unanimous finer same-province region onto award/brand lines."""
        fids = sorted({str(fid) for fid in notice_ids if isinstance(fid, str) and fid})
        if not fids:
            return 0, 0
        eff_stage = str(project_stage).strip() if isinstance(project_stage, str) and project_stage.strip() else None
        finer_region = (
            str(project_region).strip()
            if isinstance(project_region, str)
            and len(project_region.strip()) == 6
            and project_region.strip().isdigit()
            and not project_region.strip().endswith("0000")
            and project_region.strip() not in ("000000", "100000")
            else None
        )
        finer_prov = (finer_region[:2] + "0000") if finer_region else None
        finer_city = (finer_region[:4] + "00") if finer_region else None

        al_res = conn.execute(
            text("""
                UPDATE dom_award_lines
                SET project_id = :pid,
                    project_stage = COALESCE(:stage, project_stage),
                    region_code = CASE
                        WHEN CAST(:preg AS text) IS NOT NULL
                             AND region_code IS NOT NULL
                             AND char_length(region_code) = 6
                             AND right(region_code, 4) = '0000'
                             AND region_code NOT IN ('000000', '100000')
                             AND left(region_code, 2) = left(CAST(:preg AS text), 2)
                        THEN CAST(:preg AS text)
                        ELSE region_code
                    END,
                    province_code = CASE
                        WHEN CAST(:preg AS text) IS NOT NULL
                             AND region_code IS NOT NULL
                             AND char_length(region_code) = 6
                             AND right(region_code, 4) = '0000'
                             AND region_code NOT IN ('000000', '100000')
                             AND left(region_code, 2) = left(CAST(:preg AS text), 2)
                        THEN COALESCE(CAST(:pprov AS text), province_code)
                        ELSE province_code
                    END,
                    city_code = CASE
                        WHEN CAST(:preg AS text) IS NOT NULL
                             AND region_code IS NOT NULL
                             AND char_length(region_code) = 6
                             AND right(region_code, 4) = '0000'
                             AND region_code NOT IN ('000000', '100000')
                             AND left(region_code, 2) = left(CAST(:preg AS text), 2)
                        THEN COALESCE(CAST(:pcity AS text), city_code)
                        ELSE city_code
                    END,
                    updated_at = now()
                WHERE fact_id = ANY(:fids)
                  AND (
                      project_id IS DISTINCT FROM :pid
                      OR (CAST(:stage AS text) IS NOT NULL AND project_stage IS DISTINCT FROM CAST(:stage AS text))
                      OR (
                          CAST(:preg AS text) IS NOT NULL
                          AND region_code IS NOT NULL
                          AND char_length(region_code) = 6
                          AND right(region_code, 4) = '0000'
                          AND region_code NOT IN ('000000', '100000')
                          AND left(region_code, 2) = left(CAST(:preg AS text), 2)
                          AND region_code IS DISTINCT FROM CAST(:preg AS text)
                      )
                  )
            """),
            {
                "pid": project_id,
                "stage": eff_stage,
                "fids": fids,
                "preg": finer_region,
                "pprov": finer_prov,
                "pcity": finer_city,
            },
        )
        abl_res = conn.execute(
            text("""
                UPDATE dom_award_brand_lines
                SET project_id = :pid,
                    updated_at = now()
                WHERE fact_id = ANY(:fids)
                  AND project_id IS DISTINCT FROM :pid
            """),
            {"pid": project_id, "fids": fids},
        )
        conn.execute(
            text("""
                UPDATE dom_award_item_quotes
                SET project_id = :pid,
                    region_code = CASE
                        WHEN CAST(:preg AS text) IS NOT NULL
                             AND region_code IS NOT NULL
                             AND char_length(region_code) = 6
                             AND right(region_code, 4) = '0000'
                             AND region_code NOT IN ('000000', '100000')
                             AND left(region_code, 2) = left(CAST(:preg AS text), 2)
                        THEN CAST(:preg AS text)
                        ELSE region_code
                    END,
                    province_code = CASE
                        WHEN CAST(:preg AS text) IS NOT NULL
                             AND region_code IS NOT NULL
                             AND char_length(region_code) = 6
                             AND right(region_code, 4) = '0000'
                             AND region_code NOT IN ('000000', '100000')
                             AND left(region_code, 2) = left(CAST(:preg AS text), 2)
                        THEN COALESCE(CAST(:pprov AS text), province_code)
                        ELSE province_code
                    END,
                    updated_at = now()
                WHERE fact_id = ANY(:fids)
                  AND (
                      project_id IS DISTINCT FROM :pid
                      OR (
                          CAST(:preg AS text) IS NOT NULL
                          AND region_code IS NOT NULL
                          AND char_length(region_code) = 6
                          AND right(region_code, 4) = '0000'
                          AND region_code NOT IN ('000000', '100000')
                          AND left(region_code, 2) = left(CAST(:preg AS text), 2)
                          AND region_code IS DISTINCT FROM CAST(:preg AS text)
                      )
                  )
            """),
            {"pid": project_id, "fids": fids, "preg": finer_region, "pprov": finer_prov},
        )
        return int(al_res.rowcount or 0), int(abl_res.rowcount or 0)

    @staticmethod
    def reconcile_cluster_project_metadata(conn: Connection, cluster_id: str) -> tuple[int, int]:
        """Pull canonical project_id, project_stage, and finer region from dom_proc_notices_current for one cluster."""
        if not cluster_id:
            return 0, 0
        # Keep dom_proc_notices_current.project_stage aligned with cluster_stage (W1 single truth).
        conn.execute(
            text("""
                UPDATE dom_proc_notices_current AS c
                SET project_stage = pcl.cluster_stage
                FROM dom_project_cluster_members AS m
                JOIN dom_project_clusters AS pcl ON pcl.cluster_id = m.cluster_id
                WHERE m.cluster_id = :cid
                  AND c.fact_id = m.fact_id
                  AND pcl.cluster_stage IS NOT NULL
                  AND c.project_stage IS DISTINCT FROM pcl.cluster_stage
            """),
            {"cid": cluster_id},
        )
        al_res = conn.execute(
            text("""
                UPDATE dom_award_lines AS al
                SET project_id = c.project_id,
                    project_stage = COALESCE(pcl.cluster_stage, pv.content->>'stage', c.project_stage, al.project_stage),
                    region_code = CASE
                        WHEN c.region_code IS NOT NULL
                             AND char_length(c.region_code) = 6
                             AND right(c.region_code, 4) <> '0000'
                             AND al.region_code IS NOT NULL
                             AND char_length(al.region_code) = 6
                             AND right(al.region_code, 4) = '0000'
                             AND al.region_code NOT IN ('000000', '100000')
                             AND left(al.region_code, 2) = left(c.region_code, 2)
                        THEN c.region_code
                        ELSE al.region_code
                    END,
                    city_code = CASE
                        WHEN c.region_code IS NOT NULL
                             AND char_length(c.region_code) = 6
                             AND right(c.region_code, 4) <> '0000'
                             AND al.region_code IS NOT NULL
                             AND char_length(al.region_code) = 6
                             AND right(al.region_code, 4) = '0000'
                             AND al.region_code NOT IN ('000000', '100000')
                             AND left(al.region_code, 2) = left(c.region_code, 2)
                        THEN left(c.region_code, 4) || '00'
                        ELSE al.city_code
                    END,
                    updated_at = now()
                FROM dom_proc_notices_current AS c
                LEFT JOIN dom_project_clusters AS pcl
                  ON pcl.cluster_id = :cid
                LEFT JOIN dom_facts AS pf
                  ON pf.id = c.project_id
                 AND pf.info_domain = 'INF-PROC'
                 AND pf.object_type = 'tendering.procurement_project'
                 AND NOT EXISTS (
                     SELECT 1 FROM dom_fact_retractions fr
                     WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                 )
                LEFT JOIN dom_fact_versions AS pv
                  ON pv.fact_id = pf.id
                 AND pv.version = pf.current_version
                WHERE al.cluster_id = :cid
                  AND c.fact_id = al.fact_id
                  AND (
                      al.project_id IS DISTINCT FROM c.project_id
                      OR (
                          COALESCE(pcl.cluster_stage, pv.content->>'stage', c.project_stage) IS NOT NULL
                          AND al.project_stage IS DISTINCT FROM COALESCE(pcl.cluster_stage, pv.content->>'stage', c.project_stage)
                      )
                      OR (
                          c.region_code IS NOT NULL
                          AND char_length(c.region_code) = 6
                          AND right(c.region_code, 4) <> '0000'
                          AND al.region_code IS NOT NULL
                          AND char_length(al.region_code) = 6
                          AND right(al.region_code, 4) = '0000'
                          AND al.region_code NOT IN ('000000', '100000')
                          AND left(al.region_code, 2) = left(c.region_code, 2)
                          AND al.region_code IS DISTINCT FROM c.region_code
                      )
                  )
            """),
            {"cid": cluster_id},
        )
        abl_res = conn.execute(
            text("""
                UPDATE dom_award_brand_lines AS abl
                SET project_id = c.project_id,
                    updated_at = now()
                FROM dom_proc_notices_current AS c
                WHERE abl.cluster_id = :cid
                  AND c.fact_id = abl.fact_id
                  AND abl.project_id IS DISTINCT FROM c.project_id
            """),
            {"cid": cluster_id},
        )
        conn.execute(
            text("""
                UPDATE dom_award_item_quotes AS q
                SET project_id = c.project_id,
                    region_code = CASE
                        WHEN c.region_code IS NOT NULL
                             AND char_length(c.region_code) = 6
                             AND right(c.region_code, 4) <> '0000'
                             AND q.region_code IS NOT NULL
                             AND char_length(q.region_code) = 6
                             AND right(q.region_code, 4) = '0000'
                             AND q.region_code NOT IN ('000000', '100000')
                             AND left(q.region_code, 2) = left(c.region_code, 2)
                        THEN c.region_code
                        ELSE q.region_code
                    END,
                    updated_at = now()
                FROM dom_proc_notices_current AS c
                WHERE q.cluster_id = :cid
                  AND c.fact_id = q.fact_id
                  AND (
                      q.project_id IS DISTINCT FROM c.project_id
                      OR (
                          c.region_code IS NOT NULL
                          AND char_length(c.region_code) = 6
                          AND right(c.region_code, 4) <> '0000'
                          AND q.region_code IS NOT NULL
                          AND char_length(q.region_code) = 6
                          AND right(q.region_code, 4) = '0000'
                          AND q.region_code NOT IN ('000000', '100000')
                          AND left(q.region_code, 2) = left(c.region_code, 2)
                          AND q.region_code IS DISTINCT FROM c.region_code
                      )
                  )
            """),
            {"cid": cluster_id},
        )
        return int(al_res.rowcount or 0), int(abl_res.rowcount or 0)

    @staticmethod
    def reconcile_facts_project_metadata(conn: Connection, fact_ids: Sequence[str]) -> tuple[int, int]:
        """Pull canonical project_id and project_stage from dom_proc_notices_current for explicit facts."""
        fids = sorted({str(fid) for fid in fact_ids if isinstance(fid, str) and fid})
        if not fids:
            return 0, 0
        al_res = conn.execute(
            text("""
                UPDATE dom_award_lines AS al
                SET project_id = c.project_id,
                    project_stage = COALESCE(c.project_stage, al.project_stage),
                    updated_at = now()
                FROM dom_proc_notices_current AS c
                WHERE al.fact_id = ANY(:fids)
                  AND c.fact_id = al.fact_id
                  AND (
                      al.project_id IS DISTINCT FROM c.project_id
                      OR (c.project_stage IS NOT NULL AND al.project_stage IS DISTINCT FROM c.project_stage)
                  )
            """),
            {"fids": fids},
        )
        abl_res = conn.execute(
            text("""
                UPDATE dom_award_brand_lines AS abl
                SET project_id = c.project_id,
                    updated_at = now()
                FROM dom_proc_notices_current AS c
                WHERE abl.fact_id = ANY(:fids)
                  AND c.fact_id = abl.fact_id
                  AND abl.project_id IS DISTINCT FROM c.project_id
            """),
            {"fids": fids},
        )
        conn.execute(
            text("""
                UPDATE dom_award_item_quotes AS q
                SET project_id = c.project_id,
                    updated_at = now()
                FROM dom_proc_notices_current AS c
                WHERE q.fact_id = ANY(:fids)
                  AND c.fact_id = q.fact_id
                  AND q.project_id IS DISTINCT FROM c.project_id
            """),
            {"fids": fids},
        )
        return int(al_res.rowcount or 0), int(abl_res.rowcount or 0)

    @classmethod
    def sync_all_drifted_project_metadata(
        cls,
        database,
        *,
        batch_size: int = 500,
        dry_run: bool = False,
        emit_outbox: bool = False,
    ) -> dict[str, Any]:
        """Repair any historical dom_award_lines/dom_award_brand_lines project drift in keyset batches."""
        take = max(1, min(int(batch_size), 500))
        cursor = ""
        distinct_facts_synced = 0
        award_lines_updated = 0
        brand_lines_updated = 0
        outbox_emitted = 0

        from .clusters import _emit_fact_upserted_outbox

        while True:
            with database.tx() as conn:
                rows = conn.execute(
                    text("""
                        SELECT fact_id
                        FROM (
                            SELECT al.fact_id
                            FROM dom_award_lines AS al
                            JOIN dom_proc_notices_current AS c ON c.fact_id = al.fact_id
                            WHERE al.fact_id > :after
                              AND (
                                  al.project_id IS DISTINCT FROM c.project_id
                                  OR (c.project_stage IS NOT NULL AND al.project_stage IS DISTINCT FROM c.project_stage)
                              )
                            UNION
                            SELECT abl.fact_id
                            FROM dom_award_brand_lines AS abl
                            JOIN dom_proc_notices_current AS c ON c.fact_id = abl.fact_id
                            WHERE abl.fact_id > :after
                              AND abl.project_id IS DISTINCT FROM c.project_id
                            UNION
                            SELECT q.fact_id
                            FROM dom_award_item_quotes AS q
                            JOIN dom_proc_notices_current AS c ON c.fact_id = q.fact_id
                            WHERE q.fact_id > :after
                              AND q.project_id IS DISTINCT FROM c.project_id
                        ) AS drifted
                        ORDER BY fact_id ASC
                        LIMIT :take
                    """),
                    {"after": cursor, "take": take},
                ).all()
                batch_fids = [str(r[0]) for r in rows if r[0]]
                if not batch_fids:
                    break
                cursor = batch_fids[-1]
                al_cnt, abl_cnt = cls.reconcile_facts_project_metadata(conn, batch_fids)
                distinct_facts_synced += len(batch_fids)
                award_lines_updated += al_cnt
                brand_lines_updated += abl_cnt
                if emit_outbox and not dry_run and (al_cnt > 0 or abl_cnt > 0):
                    outbox_emitted += _emit_fact_upserted_outbox(conn, batch_fids)
                if dry_run:
                    conn.rollback()

        return {
            "distinct_facts_synced": distinct_facts_synced,
            "award_lines_updated": award_lines_updated,
            "brand_lines_updated": brand_lines_updated,
            "outbox_emitted": outbox_emitted,
            "dry_run": dry_run,
            "error_count": 0,
        }
