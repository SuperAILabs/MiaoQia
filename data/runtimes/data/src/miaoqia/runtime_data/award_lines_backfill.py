"""Streaming CLI to populate and audit normalized dom_award_lines (`mq-award-lines-backfill`)."""
from __future__ import annotations

import argparse
from collections.abc import Set as AbstractSet
import json
import os
from pathlib import Path
import sys

from sqlalchemy import text

from miaoqia.domain_intelligence.api import NAME
from miaoqia.domain_intelligence.application.award_line_sync import AwardLineProjectSyncService
from miaoqia.domain_intelligence.application.award_lines import (
    _load_default_excluded_sources,
    backfill_award_lines,
    recompute_b23_clusters,
    recompute_excluded_clusters,
    repair_b2_award_lines,
)
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.runtime import env_key

from .quality_common import load_source_catalog_sets


def _resolve_excluded_sources(packs_dir: str, acq_dsn: str, *, allow_default_packs: bool = False) -> AbstractSet[str] | None:
    excluded: set[str] = set()
    explicit = False

    eff_packs = packs_dir.strip() if packs_dir else ""
    if eff_packs:
        sources_yaml = Path(eff_packs) / "information_domains/procurement/sources.yaml"
        if not sources_yaml.is_file():
            raise FileNotFoundError(f"invalid --packs directory (missing sources.yaml): {eff_packs}")
        _active, staged = load_source_catalog_sets(eff_packs)
        excluded.update(staged)
        explicit = True

    if acq_dsn and acq_dsn.strip():
        acq_db = db.Database(acq_dsn.strip())
        try:
            with acq_db.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                rows = conn.execute(
                    text("SELECT source_id FROM acq_rights.public_source_state WHERE revoked = true")
                ).all()
                excluded.update(str(r[0]) for r in rows if r[0])
            explicit = True
        finally:
            acq_db.close()

    if not explicit and not allow_default_packs:
        return None

    if not eff_packs:
        excluded.update(_load_default_excluded_sources())
    return frozenset(excluded)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="mq-award-lines-backfill")
    parser.add_argument("--batch-size", type=int, default=500, help="Keyset batch size (1..500)")
    parser.add_argument("--limit", type=int, default=0, help="Max notices to scan (0 = all)")
    parser.add_argument("--fact-ids", default="", help="Comma-separated ntc_ IDs for incremental update")
    parser.add_argument("--cluster-ids", default="", help="Comma-separated pcl_ IDs for targeted cluster recompute")
    parser.add_argument("--only-missing", action="store_true", help="Only materialize notices missing from dom_award_lines")
    parser.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", ""), help="Path to packs directory")
    parser.add_argument("--acq-dsn", default=os.environ.get("MIAOQIA_ACQUISITION_DB_DSN", ""), help="Optional acquisition DB DSN for revoked sources")
    parser.add_argument(
        "--recompute-excluded-clusters",
        action="store_true",
        help="Surgically recompute only clusters touching staged/revoked or source_excluded rows",
    )
    parser.add_argument(
        "--repair-b2-fields",
        action="store_true",
        help="Fast targeted Milestone B2 repair (buyer_names/org_ids, multi-winner brands, hyphenated section lots)",
    )
    parser.add_argument(
        "--recompute-b23-clusters",
        action="store_true",
        help="Recompute clusters with source_excluded, content_dup failover, or lot_key='1' multi-fact disambiguation",
    )
    parser.add_argument(
        "--sync-project-metadata",
        action="store_true",
        help="Sync drifted project_id and project_stage onto dom_award_lines and dom_award_brand_lines from dom_proc_notices_current",
    )
    parser.add_argument(
        "--emit-outbox",
        action="store_true",
        help="Emit domain.fact.upserted.v1 outbox events for touched notices so downstream OpenSearch re-syncs incrementally",
    )
    parser.add_argument("--dry-run", action="store_true", help="Roll back writes and emit summary")
    args = parser.parse_args(argv)

    dom_dsn = os.environ.get(env_key(NAME, "DB_DSN"))
    if not dom_dsn:
        print("未配置MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN", file=sys.stderr)
        return 2

    fids = [x.strip() for x in args.fact_ids.split(",") if x.strip()] if args.fact_ids else []
    cids = [x.strip() for x in args.cluster_ids.split(",") if x.strip()] if args.cluster_ids else []

    database = db.Database(dom_dsn)
    try:
        with reqctx.use(reqctx.service(NAME)):
            excluded_sources = _resolve_excluded_sources(
                args.packs,
                args.acq_dsn,
                allow_default_packs=args.recompute_excluded_clusters or args.repair_b2_fields or args.recompute_b23_clusters,
            )
            if args.sync_project_metadata:
                summary = AwardLineProjectSyncService.sync_all_drifted_project_metadata(
                    database,
                    batch_size=args.batch_size,
                    dry_run=args.dry_run,
                    emit_outbox=args.emit_outbox,
                )
            elif args.recompute_excluded_clusters:
                summary = recompute_excluded_clusters(
                    database,
                    excluded_sources=excluded_sources,
                    batch_size=args.batch_size,
                    dry_run=args.dry_run,
                )
            elif args.repair_b2_fields:
                summary = repair_b2_award_lines(
                    database,
                    excluded_sources=excluded_sources,
                    batch_size=args.batch_size,
                    dry_run=args.dry_run,
                )
            elif args.recompute_b23_clusters:
                summary = recompute_b23_clusters(
                    database,
                    excluded_sources=excluded_sources,
                    batch_size=args.batch_size,
                    dry_run=args.dry_run,
                )
            else:
                summary = backfill_award_lines(
                    database,
                    batch_size=args.batch_size,
                    limit=args.limit,
                    fact_ids=fids,
                    cluster_ids=cids,
                    only_missing=args.only_missing,
                    dry_run=args.dry_run,
                    emit_outbox=args.emit_outbox,
                    excluded_sources=excluded_sources,
                )
        print(json.dumps(summary, ensure_ascii=False))
        return 1 if summary.get("error_count", 0) > 0 else 0
    finally:
        database.close()


if __name__ == "__main__":
    raise SystemExit(main())
