"""CLI entrypoint for backfilling body & contract SKU quotes into dom_award_item_quotes."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from miaoqia.domain_intelligence.application.award_item_quotes import backfill_body_item_quotes
from miaoqia.domain_intelligence.application.source_catalog import load_default_excluded_sources
from miaoqia.kernel import db, reqctx

from .quality_common import load_source_catalog_sets, open_pg_database


def _env_dsn() -> str:
    return (
        os.environ.get("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN")
        or os.environ.get("MIAOQIA_DOM_OWNER_DB_DSN")
        or os.environ.get("MIAOQIA_DOM_DB_DSN")
        or ""
    ).strip()


def _resolve_excluded_sources(packs_dir: str, acq_dsn: str) -> frozenset[str]:
    from sqlalchemy import text

    excluded = set(load_default_excluded_sources(packs_dir or None))
    if packs_dir.strip():
        sources_yaml = Path(packs_dir.strip()) / "information_domains/procurement/sources.yaml"
        if not sources_yaml.is_file():
            raise FileNotFoundError(f"invalid --packs directory (missing sources.yaml): {packs_dir}")
        _active, staged = load_source_catalog_sets(packs_dir.strip())
        excluded.update(staged)
    if acq_dsn.strip():
        acq_db = db.Database(acq_dsn.strip())
        try:
            with acq_db.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                rows = conn.execute(
                    text("SELECT source_id FROM acq_rights.public_source_state WHERE revoked = true")
                ).all()
                excluded.update(str(r[0]) for r in rows if r[0])
        finally:
            acq_db.close()
    return frozenset(excluded)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-award-item-quotes-backfill", description=__doc__)
    ap.add_argument("--dom-dsn", default=_env_dsn(), help="Domain-intelligence PostgreSQL DSN")
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", ""), help="Path to packs directory")
    ap.add_argument("--acq-dsn", default=os.environ.get("MIAOQIA_ACQUISITION_DB_DSN", ""), help="Optional acquisition DB DSN for revoked sources")
    ap.add_argument("--batch-size", type=int, default=200)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if not args.dom_dsn:
        print("missing --dom-dsn or MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN", file=sys.stderr)
        return 2

    with reqctx.use(reqctx.service("mq-award-item-quotes-backfill")):
        excluded_sources = _resolve_excluded_sources(args.packs, args.acq_dsn)
        db_dom = open_pg_database(args.dom_dsn)
        try:
            out = backfill_body_item_quotes(
                db_dom,
                batch_size=args.batch_size,
                dry_run=bool(args.dry_run),
                excluded_sources=excluded_sources,
            )
            print(json.dumps(out, ensure_ascii=False))
            return 0
        finally:
            db_dom.close()


if __name__ == "__main__":
    raise SystemExit(main())
