"""Streaming CLI to populate and audit normalized dom_award_lines (`mq-award-lines-backfill`)."""
from __future__ import annotations

import argparse
import json
import os
import sys

from miaoqia.domain_intelligence.api import NAME
from miaoqia.domain_intelligence.application.award_lines import backfill_award_lines
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.runtime import env_key


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="mq-award-lines-backfill")
    parser.add_argument("--batch-size", type=int, default=500, help="Keyset batch size (1..500)")
    parser.add_argument("--limit", type=int, default=0, help="Max notices to scan (0 = all)")
    parser.add_argument("--fact-ids", default="", help="Comma-separated ntc_ IDs for incremental update")
    parser.add_argument("--cluster-ids", default="", help="Comma-separated pcl_ IDs for targeted cluster recompute")
    parser.add_argument("--only-missing", action="store_true", help="Only materialize notices missing from dom_award_lines")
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
            summary = backfill_award_lines(
                database,
                batch_size=args.batch_size,
                limit=args.limit,
                fact_ids=fids,
                cluster_ids=cids,
                only_missing=args.only_missing,
                dry_run=args.dry_run,
            )
        print(json.dumps(summary, ensure_ascii=False))
        return 1 if summary.get("error_count", 0) > 0 else 0
    finally:
        database.close()


if __name__ == "__main__":
    raise SystemExit(main())
