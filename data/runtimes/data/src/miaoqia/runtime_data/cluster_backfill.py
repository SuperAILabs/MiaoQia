"""Streaming CLI to populate and audit L1-L3 canonical keys & project clusters (`mq-cluster-backfill`)."""
from __future__ import annotations

import argparse
import json
import os
import sys

from miaoqia.domain_intelligence.api import NAME
from miaoqia.domain_intelligence.application.clusters import (
    backfill_clusters,
    bridge_approval_code_clusters,
    split_conflicting_clusters,
)
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.runtime import env_key


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="mq-cluster-backfill")
    parser.add_argument("--batch-size", type=int, default=200, help="Keyset batch size (1..500)")
    parser.add_argument("--limit", type=int, default=0, help="Max notices to scan (0 = all)")
    parser.add_argument("--after", default="", help="Resume keyset after ntc_ id")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate in a single rolled-back transaction that holds row locks (MUST ONLY be run while data-consumer is paused) and emit Top-20 clusters",
    )
    parser.add_argument(
        "--split-conflicts",
        action="store_true",
        help="Detect and re-cluster multi-member clusters with sequence/subproject/scope/USCC conflicts",
    )
    parser.add_argument(
        "--bridge-approvals",
        action="store_true",
        help="Bridge split clusters sharing an INVESTMENT_APPROVAL_CODE (keyset-chunked)",
    )
    args = parser.parse_args(argv)

    dom_dsn = os.environ.get(env_key(NAME, "DB_DSN"))
    if not dom_dsn:
        print("未配置MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN", file=sys.stderr)
        return 2

    database = db.Database(dom_dsn)
    try:
        with reqctx.use(reqctx.service(NAME)):
            if args.split_conflicts:
                summary = split_conflicting_clusters(database, dry_run=args.dry_run, batch_size=args.batch_size)
            elif args.bridge_approvals:
                summary = bridge_approval_code_clusters(database, batch_size=args.batch_size, dry_run=args.dry_run)
            else:
                summary = backfill_clusters(
                    database,
                    batch_size=args.batch_size,
                    limit=args.limit,
                    after=args.after,
                    dry_run=args.dry_run,
                )
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    finally:
        database.close()


if __name__ == "__main__":
    raise SystemExit(main())
