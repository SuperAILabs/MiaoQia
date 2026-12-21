"""Operator collection, catalog reporting, and public source engineering validation.

  mq-acquisition-fetch --source SOURCE_ID [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--max-pages N]
                       [--channel CH1,CH2] [--title-category CAT1,CAT2] [--max-new-notices N]
                       [--window-days N] [--budget-seconds N] [--refetch] [--unblock] [--packs packs]
  mq-acquisition-fetch --list-sources [--require-runtime] [--since YYYY-MM-DD --until YYYY-MM-DD] [--packs packs]
  mq-acquisition-fetch --validate-source SOURCE_ID --channel CHANNEL
                       [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--max-pages N] [--max-details N]

Collection accepts active HTTP sources and requires MIAOQIA_ACQUISITION_DB_DSN and
MIAOQIA_ACQUISITION_OBJECT_STORE_DIR.
Validation uses anonymous HTTP and reports observations as JSON without collection storage.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import date

from miaoqia.acquisition.api.handlers import Window
from miaoqia.acquisition.application import coverage, source_validation, sources
from miaoqia.acquisition.application.fetch import Fetcher, SourceStopped, SystemClock, china_today, recompute_source_health
from miaoqia.acquisition.infrastructure.archive_spool import ArchiveSpool
from miaoqia.acquisition.infrastructure.transport import UrllibTransport
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.objectstore import open_object_store
from miaoqia.sdk.canon import load_bundle

_VALIDATION_EXIT = {"validated": 0, "failed": 1, "blocked": 2, "limited": 3}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="mq-acquisition-fetch",
        epilog="Validation runs one channel with anonymous HTTP. Use an authorized environment and coordinate "
        "with collection operators before sending requests to shared sites. Validation exits 0 for validated samples, "
        "1 for technical failures, 2 for access blocks or invalid arguments, and 3 for access or sample limits. "
        "Collection exits 3 when deferred.",
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", help="collect one active HTTP source")
    mode.add_argument("--list-sources", action="store_true", help="report source admission and current acquisition coverage")
    mode.add_argument("--validate-source", metavar="SOURCE_ID", help="validate one declared public HTTP source")
    mode.add_argument("--recompute-health", action="store_true", help="recompute acq_source_health from last_run summaries")
    ap.add_argument("--source-ids", help="optional comma-separated source_ids for --recompute-health")
    ap.add_argument("--require-runtime", action="store_true", help="require the dedicated coverage reader for --list-sources")
    ap.add_argument("--channel", help="declared channel for --validate-source or comma-separated channels for --source")
    ap.add_argument("--since", type=date.fromisoformat)
    ap.add_argument("--until", type=date.fromisoformat)
    ap.add_argument("--max-pages", type=int, help="page limit (collection default 1, validation default 2)")
    ap.add_argument("--max-details", type=int, help="body or group response sample limit for --validate-source (default 1)")
    ap.add_argument("--title-category", help="comma-separated subject categories to pre-filter list titles (for --source)")
    ap.add_argument("--max-new-notices", type=int, help="stop cleanly after archiving N new notices (for --source)")
    ap.add_argument("--window-days", type=int, default=1, help="days per chunk for windowed --source (1..31, default 1)")
    ap.add_argument("--budget-seconds", type=int, default=900, help="run wall-clock budget in seconds (60..7200, default 900)")
    ap.add_argument("--refetch", action="store_true", help="fetch details already archived again")
    ap.add_argument("--unblock", action="store_true", help="resume a source an operator has reviewed")
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", "packs"))
    a = ap.parse_args(argv)
    if a.source_ids is not None and not a.recompute_health:
        ap.error("--source-ids requires --recompute-health")
    if a.recompute_health:
        dsn_h = os.environ.get("MIAOQIA_ACQUISITION_DB_DSN")
        if not dsn_h:
            ap.error("MIAOQIA_ACQUISITION_DB_DSN is required for --recompute-health")
        sids = [s.strip() for s in (a.source_ids or "").split(",") if s.strip()] or None
        database = db.Database(dsn_h, pool_size=1)
        try:
            with reqctx.use(reqctx.service("source-health-recompute")):
                res = recompute_source_health(database, source_ids=sids)
        finally:
            database.close()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if a.require_runtime and not a.list_sources:
        ap.error("--require-runtime requires --list-sources")
    if a.validate_source is not None:
        if a.title_category is not None or a.max_new_notices is not None or a.window_days != 1 or a.budget_seconds != 900:
            ap.error("--title-category, --max-new-notices, --window-days and --budget-seconds require --source")
        return _validate(ap, a)
    if a.max_details is not None:
        ap.error("--max-details requires --validate-source")
    if a.list_sources and (a.channel is not None or a.title_category is not None or a.max_new_notices is not None or a.window_days != 1 or a.budget_seconds != 900):
        ap.error("--channel, --title-category, --max-new-notices, --window-days and --budget-seconds require --source")
    if not 1 <= a.window_days <= 31:
        ap.error("--window-days must be between 1 and 31")
    if not 60 <= a.budget_seconds <= 7200:
        ap.error("--budget-seconds must be between 60 and 7200")
    if a.max_new_notices is not None and a.max_new_notices < 1:
        ap.error("--max-new-notices must be positive")
    channels = None
    if a.channel is not None:
        channels = tuple(ch.strip() for ch in a.channel.split(",") if ch.strip())
        if not channels:
            ap.error("--channel requires at least one non-empty channel")
    title_categories = None
    if a.title_category is not None:
        cats = tuple(cat.strip() for cat in a.title_category.split(",") if cat.strip())
        if not cats:
            ap.error("--title-category requires at least one non-empty category")
        valid_cats = {item["code"] for item in load_bundle()["taxonomy"]["subject_categories"]["specs"]}
        unknown_cats = [cat for cat in cats if cat not in valid_cats]
        if unknown_cats:
            ap.error(f"unknown --title-category {unknown_cats[0]!r}; expected one of {sorted(valid_cats)}")
        title_categories = frozenset(cats)
    dsn, objects = os.environ.get("MIAOQIA_ACQUISITION_DB_DSN"), os.environ.get("MIAOQIA_ACQUISITION_OBJECT_STORE_DIR")
    if a.list_sources:
        if a.refetch or a.unblock or a.max_pages not in (None, 1):
            ap.error("fetch options require --source")
        window = None
        if a.since or a.until:
            if not a.since or not a.until or not 0 <= (a.until - a.since).days < coverage.HISTORY_DAYS:
                ap.error(f"coverage requires --since and --until within {coverage.HISTORY_DAYS} inclusive days")
            window = Window(a.since, a.until)
        if (a.require_runtime or window is not None) and not dsn:
            ap.error("MIAOQIA_ACQUISITION_DB_DSN is required for the runtime coverage report")
        database = None
        try:
            if dsn:
                database = db.Database(dsn, pool_size=1)
            report = coverage.report(sources.catalog(a.packs), database, window=window, operator=a.require_runtime)
            result = json.dumps(report, ensure_ascii=False, indent=2)
        except Exception:
            if not a.require_runtime:
                raise
            print("runtime coverage report unavailable", file=sys.stderr)
            return 1
        finally:
            if database is not None:
                database.close()
        print(result)
        return 0
    declared = sources.load(a.packs, transport="http")
    if a.source not in declared:
        ap.error(f"source {a.source!r} has no active HTTP declaration; use --list-sources")
    if not dsn or not objects:
        ap.error("MIAOQIA_ACQUISITION_DB_DSN and MIAOQIA_ACQUISITION_OBJECT_STORE_DIR are required")
    until = a.until or china_today()
    window = Window(a.since or until, until)
    database = db.Database(dsn, pool_size=1)
    try:
        spool = ArchiveSpool.configured(lambda key: os.environ.get("MIAOQIA_ACQUISITION_" + key))
        fetcher = Fetcher(database, open_object_store(objects), UrllibTransport(), spool=spool)
        try:
            report = fetcher.run(declared[a.source], window, max_pages=1 if a.max_pages is None else a.max_pages,
                                 refetch=a.refetch, unblock=a.unblock,
                                 deadline=fetcher.clock.monotonic() + a.budget_seconds,
                                 channels=channels, title_categories=title_categories,
                                 max_new_notices=a.max_new_notices, window_days=a.window_days)
        except SourceStopped:
            print(f"source {a.source} is blocked; review it and rerun with --unblock", file=sys.stderr)
            return 2
    finally:
        database.close()
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    if report.blocked:
        return 2
    return 3 if report.deferred else 0


def _validate(ap: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if not args.channel:
        ap.error("--validate-source requires --channel; use --list-sources")
    if args.refetch or args.unblock:
        ap.error("--refetch and --unblock require --source")
    max_pages = 2 if args.max_pages is None else args.max_pages
    max_details = 1 if args.max_details is None else args.max_details
    until = args.until or args.since or china_today()
    try:
        entry, source = sources.for_validation(args.packs, args.validate_source)
        report = source_validation.validate(
            entry, source, args.channel, Window(args.since or until, until), max_pages=max_pages,
            max_details=max_details, transport_factory=UrllibTransport, clock=SystemClock(),
        )
    except ValueError as exc:
        ap.error(str(exc))
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    return _VALIDATION_EXIT[report.outcome]


if __name__ == "__main__":
    raise SystemExit(main())
