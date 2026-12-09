"""Streaming low-RAM cross-DB backfill for portal list published_on, first_observed_at, and live source_url."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import sys

import psycopg
from psycopg.rows import dict_row

from miaoqia.domain_intelligence.domain.notice_projection import _MIN_VALID_PUBLISHED_AT, sanitize_published_at
from miaoqia.kernel.runtime import env_key

_CHINA_TZ = timezone(timedelta(hours=8))


def _portal_instant(published_on, observed_at: datetime) -> datetime | None:
    if published_on is None:
        return None
    dt = datetime(published_on.year, published_on.month, published_on.day, tzinfo=_CHINA_TZ).astimezone(timezone.utc)
    if dt < _MIN_VALID_PUBLISHED_AT:
        return None
    return sanitize_published_at(dt, observed_at)


def backfill_temporal_and_urls(
    acq_dsn: str,
    evd_dsn: str,
    dom_dsn: str,
    *,
    batch_size: int = 500,
    limit: int = 0,
    dry_run: bool = False,
) -> dict[str, int]:
    """Stream acq_source_observations via a server-side cursor and backfill evd + dom with bounded RAM."""
    if not 1 <= batch_size <= 2000:
        raise ValueError("batch_size must be in 1..2000")
    if limit < 0:
        raise ValueError("limit must be >= 0")

    scanned = 0
    evd_updated = 0
    dom_upgraded_portal = 0
    dom_first_obs_updated = 0

    with (
        psycopg.connect(acq_dsn, row_factory=dict_row) as acq_conn,
        psycopg.connect(evd_dsn, row_factory=dict_row) as evd_conn,
        psycopg.connect(dom_dsn, row_factory=dict_row) as dom_conn,
    ):
        with acq_conn.cursor(name="mq_temporal_backfill_cur") as cur:
            cur.itersize = batch_size
            cur.execute("""
                SELECT
                    source_id,
                    notice_key,
                    MIN(observed_at) AS first_observed_at,
                    (ARRAY_AGG(published_on ORDER BY version DESC) FILTER (WHERE published_on IS NOT NULL))[1] AS published_on,
                    (ARRAY_AGG(source_url ORDER BY version DESC) FILTER (WHERE source_url IS NOT NULL))[1] AS source_url
                FROM acq_source_observations
                GROUP BY source_id, notice_key
                ORDER BY source_id, notice_key
            """)

            while True:
                to_fetch = batch_size if limit == 0 else min(batch_size, max(0, limit - scanned))
                if to_fetch == 0:
                    break
                rows = cur.fetchmany(to_fetch)
                if not rows:
                    break
                scanned += len(rows)

                # 1. Backfill evd_live_observations (published_on, source_url)
                evd_params = [
                    {
                        "source_id": r["source_id"],
                        "notice_key": r["notice_key"],
                        "published_on": r["published_on"],
                        "source_url": r["source_url"],
                    }
                    for r in rows
                    if r["published_on"] is not None or r["source_url"] is not None
                ]
                if evd_params and not dry_run:
                    with evd_conn.cursor() as ec:
                        for p in evd_params:
                            ec.execute(
                                """
                                UPDATE evd_live_observations
                                SET
                                    published_on = COALESCE(published_on, %(published_on)s),
                                    source_url   = COALESCE(source_url, %(source_url)s)
                                WHERE source_id = %(source_id)s
                                  AND notice_key = %(notice_key)s
                                  AND (published_on IS NULL OR source_url IS NULL)
                                """,
                                p,
                            )
                            evd_updated += ec.rowcount
                    evd_conn.commit()
                elif evd_params:
                    evd_updated += len(evd_params)

                # 2. Upgrade dom_proc_notices_current rows for matching (source_id, notice:<key> | legacy source_url)
                by_key: dict[tuple[str, str], dict] = {}
                source_keys: set[str] = set()
                for r in rows:
                    nk = f"notice:{r['notice_key']}"
                    by_key[(r["source_id"], nk)] = r
                    source_keys.add(nk)
                    if r["source_url"]:
                        by_key[(r["source_id"], r["source_url"])] = r
                        source_keys.add(r["source_url"])

                if not source_keys:
                    continue

                with dom_conn.cursor() as dc:
                    dc.execute(
                        """
                        SELECT f.source_id, f.source_key, c.fact_id, c.published_at, c.published_at_source,
                               c.published_at_estimated, c.first_observed_at, c.observed_at
                        FROM dom_facts f
                        JOIN dom_proc_notices_current c ON c.fact_id = f.id
                        WHERE f.info_domain = 'INF-PROC'
                          AND f.object_type = 'tendering.notice'
                          AND f.source_key = ANY(%(keys)s)
                        """,
                        {"keys": list(source_keys)},
                    )
                    dom_rows = dc.fetchall()

                    for drow in dom_rows:
                        meta = by_key.get((drow["source_id"], drow["source_key"]))
                        if meta is None:
                            continue
                        acq_first_obs = meta["first_observed_at"]
                        new_first_obs = drow["first_observed_at"]
                        if acq_first_obs is not None and (new_first_obs is None or acq_first_obs < new_first_obs):
                            new_first_obs = acq_first_obs
                            dom_first_obs_updated += 1

                        obs_upper = drow["observed_at"] or new_first_obs
                        obs_fallback = (
                            min(new_first_obs, drow["observed_at"])
                            if (new_first_obs is not None and drow["observed_at"] is not None)
                            else (new_first_obs or drow["observed_at"])
                        )
                        portal_dt = _portal_instant(meta["published_on"], obs_upper)
                        existing_pub = drow["published_at"]
                        existing_pub_invalid = (
                            existing_pub is None
                            or existing_pub < _MIN_VALID_PUBLISHED_AT
                            or (obs_upper is not None and existing_pub > obs_upper + timedelta(hours=24))
                        )
                        should_upgrade_portal = (
                            portal_dt is not None
                            and (drow["published_at_source"] == "observed_fallback" or existing_pub_invalid)
                        )
                        if should_upgrade_portal:
                            dom_upgraded_portal += 1

                        if dry_run:
                            continue

                        if should_upgrade_portal:
                            dc.execute(
                                """
                                UPDATE dom_proc_notices_current
                                SET
                                    first_observed_at = %(first_obs)s,
                                    published_at = %(pub_at)s,
                                    published_at_source = 'portal_list',
                                    published_at_estimated = false
                                WHERE fact_id = %(fact_id)s
                                """,
                                {"fact_id": drow["fact_id"], "first_obs": new_first_obs, "pub_at": portal_dt},
                            )
                        elif existing_pub_invalid and obs_fallback is not None:
                            dc.execute(
                                """
                                UPDATE dom_proc_notices_current
                                SET
                                    first_observed_at = %(first_obs)s,
                                    published_at = %(obs_ceil)s,
                                    published_at_source = 'observed_fallback',
                                    published_at_estimated = true
                                WHERE fact_id = %(fact_id)s
                                """,
                                {"fact_id": drow["fact_id"], "first_obs": new_first_obs, "obs_ceil": obs_fallback},
                            )
                        elif new_first_obs != drow["first_observed_at"]:
                            dc.execute(
                                """
                                UPDATE dom_proc_notices_current
                                SET
                                    first_observed_at = %(first_obs)s,
                                    published_at = CASE
                                        WHEN published_at_source = 'observed_fallback' THEN %(obs_fallback)s
                                        ELSE published_at
                                    END
                                WHERE fact_id = %(fact_id)s
                                """,
                                {"fact_id": drow["fact_id"], "first_obs": new_first_obs, "obs_fallback": obs_fallback},
                            )
                    if not dry_run:
                        dom_conn.commit()

    return {
        "scanned": scanned,
        "evd_updated": evd_updated,
        "dom_upgraded_portal_list": dom_upgraded_portal,
        "dom_first_obs_tightened": dom_first_obs_updated,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mq-backfill-temporal-urls")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    acq_dsn = os.environ.get(env_key("acquisition", "DB_DSN"))
    evd_dsn = os.environ.get(env_key("evidence", "DB_DSN"))
    dom_dsn = os.environ.get(env_key("domain-intelligence", "DB_DSN"))
    if not acq_dsn or not evd_dsn or not dom_dsn:
        print("缺少 acquisition / evidence / domain-intelligence DB_DSN 环境变量", file=sys.stderr)
        return 2

    report = backfill_temporal_and_urls(
        acq_dsn,
        evd_dsn,
        dom_dsn,
        batch_size=args.batch_size,
        limit=args.limit,
        dry_run=args.dry_run,
    )
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
