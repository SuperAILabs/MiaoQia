"""CLI entrypoint for backfilling body & contract SKU quotes into dom_award_item_quotes."""
from __future__ import annotations

import argparse
import json
import os
import sys

from miaoqia.domain_intelligence.application.award_item_quotes import backfill_body_item_quotes
from miaoqia.kernel.pg import open_pg_database
from miaoqia.kernel import reqctx


def _env_dsn() -> str:
    return (
        os.environ.get("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN")
        or os.environ.get("MIAOQIA_DOM_OWNER_DB_DSN")
        or os.environ.get("MIAOQIA_DOM_DB_DSN")
        or ""
    ).strip()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-award-item-quotes-backfill", description=__doc__)
    ap.add_argument("--dom-dsn", default=_env_dsn(), help="Domain-intelligence PostgreSQL DSN")
    ap.add_argument("--batch-size", type=int, default=200)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if not args.dom_dsn:
        print("missing --dom-dsn or MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN", file=sys.stderr)
        return 2

    db = open_pg_database(args.dom_dsn)
    try:
        with reqctx.use(reqctx.service("mq-award-item-quotes-backfill")):
            out = backfill_body_item_quotes(
                db,
                batch_size=args.batch_size,
                dry_run=bool(args.dry_run),
            )
        print(json.dumps(out, ensure_ascii=False))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
