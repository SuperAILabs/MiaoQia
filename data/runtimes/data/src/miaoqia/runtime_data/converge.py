"""Topological cascade convergence orchestrator and CLI (`mq-domain-converge`)."""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from sqlalchemy import text

from miaoqia import evidence
from miaoqia.domain_intelligence.api import NAME
from miaoqia.domain_intelligence.application.award_line_sync import AwardLineProjectSyncService
from miaoqia.domain_intelligence.application.award_lines import backfill_award_lines
from miaoqia.domain_intelligence.application.backfill import (
    consolidate_split_projects,
    refresh_current_notices,
    refresh_projects,
    relink_pending_notices,
    retract_orphan_projects,
    split_multi_cluster_projects,
)
from miaoqia.domain_intelligence.application.clusters import (
    backfill_clusters,
    bridge_approval_code_clusters,
    split_conflicting_clusters,
    split_multi_project_clusters,
    unify_project_clusters,
)
from miaoqia.evidence.application.cleaning import reextract_rule_upgrades
from miaoqia.evidence.application.pipeline import Pipeline
from miaoqia.evidence.extensions import packs as evd_packs
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.objectstore import open_object_store
from miaoqia.kernel.runtime import env_key

from .quality_common import find_candidate_dup_award_fact_ids, find_stuck_award_announced_projects

_NTC_RE = re.compile(r"^ntc_[0-9A-HJKMNP-TV-Z]{26}$")
_PP_RE = re.compile(r"^pp_[0-9A-HJKMNP-TV-Z]{26}$")
_SNP_RE = re.compile(r"^snp_[0-9A-HJKMNP-TV-Z]{26}$")


class CascadeReconciler:
    """Executes deterministic domain convergence in strict dependency order without blind full-table scans."""

    def __init__(
        self,
        dom_db: db.Database,
        *,
        evd_db: db.Database | None = None,
        evd_reader: Any = None,
        object_store: Any = None,
        packs_dir: str | Path = "packs",
    ) -> None:
        self._dom_db = dom_db
        self._evd_db = evd_db
        self._evd_reader = evd_reader
        self._object_store = object_store
        self._packs_dir = str(packs_dir)

    def _resolve_reextract_targets(
        self,
        reextract_ids: Sequence[str],
    ) -> tuple[list[str], list[str], list[str]]:
        """Split mixed snp_/ntc_ IDs into resolved snapshot_ids, notice_ids, and project_ids."""
        snap_ids: set[str] = set()
        notice_ids: set[str] = set()
        project_ids: set[str] = set()
        for raw in reextract_ids:
            tok = str(raw).strip()
            if not tok:
                continue
            if _SNP_RE.fullmatch(tok):
                snap_ids.add(tok)
            elif _NTC_RE.fullmatch(tok):
                notice_ids.add(tok)
            else:
                raise ValueError(f"unsupported reextract id (expected snp_ or ntc_): {tok}")

        if notice_ids:
            with self._dom_db.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                rows = conn.execute(
                    text("""
                        SELECT f.id,
                               v.snapshot_ref,
                               cur.project_id
                        FROM dom_facts f
                        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = f.id
                        WHERE f.id = ANY(:fids)
                    """),
                    {"fids": sorted(notice_ids)},
                ).all()
                for row in rows:
                    if row.snapshot_ref and _SNP_RE.fullmatch(str(row.snapshot_ref)):
                        snap_ids.add(str(row.snapshot_ref))
                    if row.project_id and _PP_RE.fullmatch(str(row.project_id)):
                        project_ids.add(str(row.project_id))

        if snap_ids:
            with self._dom_db.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                rows = conn.execute(
                    text("""
                        SELECT f.id, cur.project_id
                        FROM dom_facts f
                        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = f.id
                        WHERE f.info_domain = 'INF-PROC'
                          AND f.object_type = 'tendering.notice'
                          AND v.snapshot_ref = ANY(:sids)
                    """),
                    {"sids": sorted(snap_ids)},
                ).all()
                for row in rows:
                    notice_ids.add(str(row.id))
                    if row.project_id and _PP_RE.fullmatch(str(row.project_id)):
                        project_ids.add(str(row.project_id))

        return sorted(snap_ids), sorted(notice_ids), sorted(project_ids)

    def _expand_project_members(self, project_ids: Sequence[str]) -> list[str]:
        if not project_ids:
            return []
        with self._dom_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text("SELECT DISTINCT fact_id FROM dom_proc_notices_current WHERE project_id = ANY(:pids) ORDER BY fact_id"),
                {"pids": sorted(set(project_ids))},
            ).scalars().all()
        return [str(r) for r in rows if r]

    def _expand_notice_projects(self, notice_ids: Sequence[str]) -> list[str]:
        if not notice_ids:
            return []
        with self._dom_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text("SELECT DISTINCT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids) AND project_id IS NOT NULL ORDER BY project_id"),
                {"fids": sorted(set(notice_ids))},
            ).scalars().all()
        return [str(r) for r in rows if r]

    def _wait_for_reextract_ingestion(
        self,
        snapshot_ids: Sequence[str],
        *,
        notice_ids: Sequence[str] = (),
        timeout_sec: float,
    ) -> dict[str, Any]:
        if not snapshot_ids or self._evd_db is None or timeout_sec <= 0:
            return {"waited": False, "lagging": 0}
        with self._evd_db.tx() as econn:
            econn.execute(text("SET TRANSACTION READ ONLY"))
            latest_revs = {
                str(r.snapshot_id): str(r.id)
                for r in econn.execute(
                    text("""
                        SELECT DISTINCT ON (snapshot_id) snapshot_id, id
                        FROM evd_extraction_revisions
                        WHERE snapshot_id = ANY(:sids)
                        ORDER BY snapshot_id, id DESC
                    """),
                    {"sids": sorted(snapshot_ids)},
                ).all()
            }
        if not latest_revs:
            return {"waited": False, "lagging": 0}

        fids = sorted({str(n).strip() for n in notice_ids if str(n).strip()})
        deadline = time.monotonic() + timeout_sec
        lagging = len(latest_revs)
        while time.monotonic() < deadline:
            with self._dom_db.tx() as dconn:
                dconn.execute(text("SET TRANSACTION READ ONLY"))
                if fids:
                    rows = dconn.execute(
                        text("""
                            SELECT v.snapshot_ref AS snap_id,
                                   v.revision_ref AS rev_id
                            FROM dom_facts f
                            JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                            WHERE f.id = ANY(:fids)
                        """),
                        {"fids": fids},
                    ).all()
                else:
                    rows = dconn.execute(
                        text("""
                            SELECT v.snapshot_ref AS snap_id,
                                   v.revision_ref AS rev_id
                            FROM dom_facts f
                            JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                            WHERE f.info_domain = 'INF-PROC'
                              AND f.object_type = 'tendering.notice'
                              AND v.snapshot_ref = ANY(:sids)
                        """),
                        {"sids": sorted(latest_revs)},
                    ).all()
            cur_map = {str(r.snap_id): str(r.rev_id) for r in rows if r.snap_id}
            lagging = sum(1 for sid, rev in latest_revs.items() if cur_map.get(sid) != rev)
            if lagging == 0:
                return {"waited": True, "lagging": 0}
            time.sleep(0.5)
        return {"waited": True, "lagging": lagging}

    def _detect_stuck_projects(self) -> list[str]:
        with self._dom_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = find_stuck_award_announced_projects(conn)
        return [str(r["project_id"]) for r in rows]

    def _detect_cand_dup_facts(self) -> list[str]:
        with self._dom_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            return find_candidate_dup_award_fact_ids(conn)

    def _count_outbox_pending(self) -> int:
        with self._dom_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            return int(conn.execute(text("SELECT count(*)::bigint FROM kernel_outbox WHERE published_at IS NULL")).scalar_one())

    def run(
        self,
        *,
        full: bool = False,
        reextract_ids: Sequence[str] = (),
        notice_ids: Sequence[str] = (),
        project_ids: Sequence[str] = (),
        categories: Sequence[str] = (),
        batch_size: int = 200,
        limit: int = 0,
        auto_stuck: bool = True,
        consolidate_splits: bool = False,
        relink_pending: bool = False,
        retract_orphans: bool = False,
        force_recheck: bool = False,
        mint_singleton_optional_buyer: bool = True,
        force_reextract: bool = False,
        wait_reextract_sec: float = 10.0,
        recompute_award_lines: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Execute topological convergence and return stage summaries."""
        report: dict[str, Any] = {
            "mode": "full" if full else "targeted",
            "dry_run": dry_run,
            "stages": {},
        }

        explicit_snaps: list[str] = []
        reextract_notices: list[str] = []
        reextract_projects: list[str] = []
        if reextract_ids:
            explicit_snaps, reextract_notices, reextract_projects = self._resolve_reextract_targets(reextract_ids)

        if explicit_snaps and not dry_run:
            if self._evd_db is None or self._object_store is None:
                raise RuntimeError("reextract_ids requires MIAOQIA_EVIDENCE_DB_DSN and MIAOQIA_EVIDENCE_OBJECT_STORE_DIR")
            pipeline = Pipeline(self._object_store, evd_packs.load(self._packs_dir))
            re_summary = reextract_rule_upgrades(
                self._evd_db,
                self._object_store,
                pipeline,
                limit=max(len(explicit_snaps), limit or 500),
                only_if_changed=not force_reextract,
                snapshot_ids=explicit_snaps,
                packs_dir=self._packs_dir,
            )
            stage_re = re_summary.to_dict()
            if re_summary.new_revisions > 0 and wait_reextract_sec > 0:
                stage_re["ingestion_sync"] = self._wait_for_reextract_ingestion(
                    explicit_snaps, notice_ids=reextract_notices, timeout_sec=wait_reextract_sec,
                )
            report["stages"]["reextract_rule_upgrades"] = stage_re
        elif explicit_snaps and dry_run:
            report["stages"]["reextract_rule_upgrades"] = {"dry_run": True, "target_snapshots": len(explicit_snaps)}

        target_projects: set[str] = {str(p).strip() for p in project_ids if str(p).strip()}
        for pid in target_projects:
            if not _PP_RE.fullmatch(pid):
                raise ValueError(f"invalid pp_ id: {pid}")
        target_projects.update(reextract_projects)

        stuck_projects: list[str] = []
        if auto_stuck and not full:
            stuck_projects = self._detect_stuck_projects()
            target_projects.update(stuck_projects)

        scope_notices: set[str] = {str(n).strip() for n in notice_ids if str(n).strip()}
        for nid in scope_notices:
            if not _NTC_RE.fullmatch(nid):
                raise ValueError(f"invalid ntc_ id: {nid}")
        scope_notices.update(reextract_notices)
        if scope_notices:
            target_projects.update(self._expand_notice_projects(sorted(scope_notices)))
        if target_projects:
            scope_notices.update(self._expand_project_members(sorted(target_projects)))

        # 2. Refresh dom_proc_notices_current
        if full:
            report["stages"]["refresh_current_notices"] = (
                {"dry_run": True, "mode": "full"}
                if dry_run
                else refresh_current_notices(
                    self._dom_db,
                    batch_size=max(batch_size, 250),
                    limit=limit,
                    categories=list(categories) or None,
                    emit_search_refresh=True,
                )
            )
        elif scope_notices:
            report["stages"]["refresh_current_notices"] = (
                {"dry_run": True, "target_notices": len(scope_notices)}
                if dry_run
                else refresh_current_notices(
                    self._dom_db,
                    batch_size=min(max(batch_size, 1), 2000),
                    fact_ids=sorted(scope_notices),
                    emit_search_refresh=True,
                )
            )

        # 3. Backfill clusters
        if full or scope_notices:
            report["stages"]["backfill_clusters"] = backfill_clusters(
                self._dom_db,
                batch_size=min(max(batch_size, 1), 500),
                limit=limit,
                fact_ids=None if full else sorted(scope_notices),
                dry_run=dry_run,
            )

        # 4. Split conflicting clusters -> consolidate splits -> split remaining multi-project clusters
        if full or consolidate_splits:
            if self._evd_reader is None:
                raise RuntimeError("consolidate_split_projects requires evidence extractions reader")
            report["stages"]["split_conflicting_clusters"] = split_conflicting_clusters(
                self._dom_db,
                dry_run=dry_run,
                batch_size=min(max(batch_size, 1), 500),
            )
            report["stages"]["split_multi_cluster_projects"] = split_multi_cluster_projects(
                self._dom_db,
                self._evd_reader,
                batch_size=min(max(batch_size, 1), 500),
                limit=limit,
                dry_run=dry_run,
            )
            report["stages"]["bridge_approval_code_clusters"] = bridge_approval_code_clusters(
                self._dom_db,
                batch_size=min(max(batch_size, 1), 500),
                dry_run=dry_run,
            )
            report["stages"]["consolidate_split_projects"] = consolidate_split_projects(
                self._dom_db,
                self._evd_reader,
                batch_size=min(max(batch_size, 1), 500),
                limit=limit,
                dry_run=dry_run,
            )
            report["stages"]["split_multi_project_clusters"] = split_multi_project_clusters(
                self._dom_db,
                dry_run=dry_run,
            )
            if not dry_run:
                with self._dom_db.tx() as uconn:
                    report["stages"]["unify_project_clusters"] = unify_project_clusters(
                        uconn,
                        emit_outbox=True,
                        acquire_locks=True,
                    )
        if (full or relink_pending) and not dry_run:
            if self._evd_reader is None:
                raise RuntimeError("relink_pending_notices requires evidence extractions reader")
            report["stages"]["relink_pending_notices"] = relink_pending_notices(
                self._dom_db,
                self._evd_reader,
                batch_size=min(max(batch_size, 1), 500),
                limit=limit,
                force_recheck=force_recheck,
                mint_singleton_optional_buyer=mint_singleton_optional_buyer,
            )

        # 5. Refresh projects & retract orphan projects
        if full and not dry_run:
            if self._evd_reader is None:
                raise RuntimeError("refresh_projects requires evidence extractions reader")
            report["stages"]["refresh_projects"] = refresh_projects(
                self._dom_db,
                self._evd_reader,
                batch_size=min(max(batch_size, 1), 500),
                limit=limit,
            )
        elif target_projects and not dry_run:
            if self._evd_reader is None:
                raise RuntimeError("refresh_projects requires evidence extractions reader")
            proj_res = refresh_projects(
                self._dom_db,
                self._evd_reader,
                batch_size=min(max(batch_size, 1), 500),
                project_ids=sorted(target_projects),
            )
            proj_res["auto_stuck_detected"] = len(stuck_projects)
            report["stages"]["refresh_projects"] = proj_res
        elif target_projects and dry_run:
            report["stages"]["refresh_projects"] = {
                "dry_run": True,
                "target_projects": len(target_projects),
                "auto_stuck_detected": len(stuck_projects),
            }

        if full or retract_orphans:
            report["stages"]["retract_orphan_projects"] = retract_orphan_projects(
                self._dom_db,
                batch_size=min(max(batch_size, 1), 500),
                limit=limit,
                dry_run=dry_run,
            )

        # 6. Award-line metadata sync & candidate dedup repair
        report["stages"]["sync_award_line_project_metadata"] = AwardLineProjectSyncService.sync_all_drifted_project_metadata(
            self._dom_db,
            batch_size=min(max(batch_size, 1), 500),
            dry_run=dry_run,
            emit_outbox=True,
        )
        cand_dup_fids = self._detect_cand_dup_facts()
        award_fids = set(cand_dup_fids)
        if recompute_award_lines or reextract_notices:
            award_fids.update(scope_notices)
        if award_fids:
            al_res = backfill_award_lines(
                self._dom_db,
                fact_ids=sorted(award_fids),
                batch_size=min(max(batch_size, 1), 500),
                dry_run=dry_run,
                emit_outbox=True,
            )
            al_res["candidate_dup_facts_detected"] = len(cand_dup_fids)
            report["stages"]["backfill_award_lines"] = al_res

        report["outbox_pending_after"] = self._count_outbox_pending()
        return report


def _split_csv(raw: str) -> list[str]:
    return [tok.strip() for tok in (raw or "").split(",") if tok.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-domain-converge")
    ap.add_argument("--full", action="store_true", help="Run full-corpus topological convergence")
    ap.add_argument("--reextract-ids", default="", help="Comma-separated snp_ or ntc_ IDs to re-extract under current rules")
    ap.add_argument("--notice-ids", default="", help="Comma-separated ntc_ IDs to converge")
    ap.add_argument("--project-ids", default="", help="Comma-separated pp_ IDs to converge")
    ap.add_argument("--categories", default="", help="Optional comma-separated categories filter for full notice refresh")
    ap.add_argument("--batch-size", type=int, default=200, help="Bounded batch size (default 200)")
    ap.add_argument("--limit", type=int, default=0, help="Max items per scan stage (0 = unlimited)")
    ap.add_argument("--no-auto-stuck", action="store_true", help="Disable automatic detection of stuck award/contract announced projects")
    ap.add_argument("--consolidate-splits", action="store_true", help="Include split-project consolidation in targeted mode")
    ap.add_argument("--relink-pending", action="store_true", help="Include pending notice relinking in targeted mode")
    ap.add_argument("--force-recheck", action="store_true", help="Re-evaluate already checked pending notices during relinking")
    ap.add_argument(
        "--mint-singleton-optional-buyer",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Allow singleton public notices lacking buyer to mint optional-buyer projects (default true)",
    )
    ap.add_argument("--retract-orphans", action="store_true", help="Include orphan project retraction in targeted mode")
    ap.add_argument("--force-reextract", action="store_true", help="Force revision bump even when semantic values match")
    ap.add_argument("--wait-reextract-sec", type=float, default=10.0, help="Max seconds to wait for consumer ingestion after reextract")
    ap.add_argument("--recompute-award-lines", action="store_true", help="Force recompute award lines for scoped notices")
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", "packs"), help="Path to packs directory")
    ap.add_argument("--dry-run", action="store_true", help="Preview convergence without mutating cluster/award/sync tables")
    args = ap.parse_args(argv)

    dom_dsn = os.environ.get(env_key(NAME, "DB_DSN"))
    evd_dsn = os.environ.get(env_key("evidence", "DB_DSN"))
    if not dom_dsn or not evd_dsn:
        print("未配置MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN或MIAOQIA_EVIDENCE_DB_DSN", file=sys.stderr)
        return 2

    reextract_ids = _split_csv(args.reextract_ids)
    objects_dir = os.environ.get("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR", "")
    dom_db = db.Database(dom_dsn)
    evd_db = db.Database(evd_dsn) if reextract_ids else None
    reader = evidence.extractions(evd_dsn)
    store = open_object_store(objects_dir, read_only=True) if (reextract_ids and objects_dir) else None
    try:
        with reqctx.use(reqctx.service(NAME)):
            reconciler = CascadeReconciler(
                dom_db,
                evd_db=evd_db,
                evd_reader=reader,
                object_store=store,
                packs_dir=args.packs,
            )
            report = reconciler.run(
                full=args.full,
                reextract_ids=reextract_ids,
                notice_ids=_split_csv(args.notice_ids),
                project_ids=_split_csv(args.project_ids),
                categories=_split_csv(args.categories),
                batch_size=args.batch_size,
                limit=args.limit,
                auto_stuck=not args.no_auto_stuck,
                consolidate_splits=args.consolidate_splits,
                relink_pending=args.relink_pending,
                retract_orphans=args.retract_orphans,
                force_recheck=args.force_recheck,
                mint_singleton_optional_buyer=args.mint_singleton_optional_buyer,
                force_reextract=args.force_reextract,
                wait_reextract_sec=args.wait_reextract_sec,
                recompute_award_lines=args.recompute_award_lines,
                dry_run=args.dry_run,
            )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    finally:
        reader.close()
        dom_db.close()
        if evd_db is not None:
            evd_db.close()


if __name__ == "__main__":
    raise SystemExit(main())
