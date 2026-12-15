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
    ) -> tuple[int, int]:
        """Synchronize project_id and project_stage onto all award/brand lines for notice_ids."""
        fids = sorted({str(fid) for fid in notice_ids if isinstance(fid, str) and fid})
        if not fids:
            return 0, 0
        eff_stage = str(project_stage).strip() if isinstance(project_stage, str) and project_stage.strip() else None

        al_res = conn.execute(
            text("""
                UPDATE dom_award_lines
                SET project_id = :pid,
                    project_stage = COALESCE(:stage, project_stage),
                    updated_at = now()
                WHERE fact_id = ANY(:fids)
                  AND (
                      project_id IS DISTINCT FROM :pid
                      OR (CAST(:stage AS text) IS NOT NULL AND project_stage IS DISTINCT FROM CAST(:stage AS text))
                  )
            """),
            {"pid": project_id, "stage": eff_stage, "fids": fids},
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
        return int(al_res.rowcount or 0), int(abl_res.rowcount or 0)

    @staticmethod
    def reconcile_cluster_project_metadata(conn: Connection, cluster_id: str) -> tuple[int, int]:
        """Pull canonical project_id and project_stage from dom_proc_notices_current for one cluster."""
        if not cluster_id:
            return 0, 0
        al_res = conn.execute(
            text("""
                UPDATE dom_award_lines AS al
                SET project_id = c.project_id,
                    project_stage = COALESCE(c.project_stage, al.project_stage),
                    updated_at = now()
                FROM dom_proc_notices_current AS c
                WHERE al.cluster_id = :cid
                  AND c.fact_id = al.fact_id
                  AND (
                      al.project_id IS DISTINCT FROM c.project_id
                      OR (c.project_stage IS NOT NULL AND al.project_stage IS DISTINCT FROM c.project_stage)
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
