"""Streaming CLI to populate ent_public_org_mentions & ent_public_org_profiles (`mq-org-profile-backfill`)."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

from sqlalchemy import text

from miaoqia.domain_intelligence.api import NAME as DOM_NAME
from miaoqia.entity_graph.api import NAME as ENT_NAME
from miaoqia.entity_graph.api.procurement_mentions import harvest_procurement_notice
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.runtime import env_key

from .quality_common import is_junk_procurement_org


def purge_junk_org_data(ent_database: db.Database, *, dry_run: bool = False) -> dict[str, object]:
    """Delete historical junk org mentions/profiles matching is_junk_procurement_org."""
    purged_mentions = 0
    purged_profiles = 0
    with ent_database.tx() as ent_conn:
        prof_rows = ent_conn.execute(
            text("SELECT profile_key, display_name FROM ent_public_org_profiles")
        ).all()
        junk_pkeys = [pk for pk, dn in prof_rows if is_junk_procurement_org(dn)]
        mention_names = ent_conn.execute(
            text("SELECT DISTINCT name_raw FROM ent_public_org_mentions")
        ).scalars().all()
        junk_names = [nr for nr in mention_names if is_junk_procurement_org(nr)]
        if junk_names:
            purged_mentions = int(
                ent_conn.execute(
                    text("DELETE FROM ent_public_org_mentions WHERE name_raw = ANY(:names)"),
                    {"names": junk_names},
                ).rowcount or 0
            )
        if junk_pkeys:
            purged_profiles = int(
                ent_conn.execute(
                    text("DELETE FROM ent_public_org_profiles WHERE profile_key = ANY(:pkeys)"),
                    {"pkeys": junk_pkeys},
                ).rowcount or 0
            )
        if dry_run:
            ent_conn.rollback()
    return {
        "purged_mentions": purged_mentions,
        "purged_profiles": purged_profiles,
        "dry_run": dry_run,
    }


_NT_ID_RE = re.compile(r"^ntc_[0-9A-HJKMNP-TV-Z]{26}$")


def backfill_org_profiles(
    dom_database: db.Database,
    ent_database: db.Database,
    *,
    batch_size: int = 200,
    limit: int = 0,
    after: str = "",
    dry_run: bool = False,
    only_missing: bool = False,
    rebuild: bool = False,
    fact_ids: list[str] | None = None,
) -> dict[str, object]:
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if limit < 0:
        raise ValueError("limit must be >= 0")

    target_fids: list[str] | None = None
    if fact_ids is not None:
        cleaned_fids: list[str] = []
        seen_fids: set[str] = set()
        for raw_fid in fact_ids:
            fid = raw_fid.strip()
            if not fid:
                continue
            if not _NT_ID_RE.fullmatch(fid):
                raise ValueError(f"invalid ntc_ id in fact_ids: {fid!r}")
            if fid not in seen_fids:
                seen_fids.add(fid)
                cleaned_fids.append(fid)
        if not cleaned_fids:
            raise ValueError("fact_ids must contain at least one valid ntc_ id")
        target_fids = cleaned_fids

    cursor = after
    scanned = 0
    mentions_written = 0
    pruned_stale_mentions = 0
    purged_orphans = 0
    errors = 0
    error_samples: list[dict[str, str]] = []
    target_idx = 0

    while True:
        take = batch_size if limit == 0 else min(batch_size, limit - scanned)
        if take <= 0:
            break
        if target_fids is not None:
            chunk = target_fids[target_idx : target_idx + take]
            if not chunk:
                break
            target_idx += len(chunk)
            with dom_database.tx() as dom_conn:
                dom_conn.execute(text("SET TRANSACTION READ ONLY"))
                rows = dom_conn.execute(
                    text("""
                        SELECT f.id, f.source_id, dv.content
                        FROM dom_facts f
                        JOIN dom_fact_versions dv
                          ON dv.fact_id = f.id AND dv.version = f.current_version
                        WHERE f.id = ANY(:fids)
                          AND f.info_domain = 'INF-PROC'
                          AND f.object_type = 'tendering.notice'
                          AND dv.content->>'classification' = 'public'
                          AND dv.rights_tags = jsonb_build_array('public:' || f.source_id)
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                          )
                        ORDER BY f.id ASC
                    """),
                    {"fids": chunk},
                ).all()
            scanned += len(rows)
            batch_items: list[tuple[str, str, dict]] = []
            for fid, source_id, content in rows:
                cursor = fid
                if isinstance(content, dict) and isinstance(source_id, str) and source_id:
                    batch_items.append((fid, source_id, content))
        elif only_missing:
            with dom_database.tx() as dom_conn:
                dom_conn.execute(text("SET TRANSACTION READ ONLY"))
                id_rows = dom_conn.execute(
                    text("""
                        SELECT f.id, f.current_version
                        FROM dom_facts f
                        WHERE f.info_domain = 'INF-PROC'
                          AND f.object_type = 'tendering.notice'
                          AND f.id > :after
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                          )
                        ORDER BY f.id ASC
                        LIMIT :limit
                    """),
                    {"after": cursor, "limit": take},
                ).all()
            if not id_rows:
                break
            cursor = id_rows[-1][0]
            scanned += len(id_rows)
            all_fids = [fid for fid, _ver in id_rows]
            with ent_database.tx() as ent_conn:
                ent_conn.execute(text("SET TRANSACTION READ ONLY"))
                present_pairs = {
                    (r[0], int(r[1]))
                    for r in ent_conn.execute(
                        text("""
                            SELECT DISTINCT fact_id, fact_version
                            FROM ent_public_org_mentions
                            WHERE fact_id = ANY(:fids)
                        """),
                        {"fids": all_fids},
                    ).all()
                }
            missing_fids = [fid for fid, ver in id_rows if (fid, int(ver)) not in present_pairs]
            batch_items: list[tuple[str, str, dict]] = []
            if missing_fids:
                with dom_database.tx() as dom_conn:
                    dom_conn.execute(text("SET TRANSACTION READ ONLY"))
                    crows = dom_conn.execute(
                        text("""
                            SELECT f.id, f.source_id, dv.content
                            FROM dom_facts f
                            JOIN dom_fact_versions dv
                              ON dv.fact_id = f.id AND dv.version = f.current_version
                            WHERE f.id = ANY(:fids)
                              AND dv.content->>'classification' = 'public'
                              AND dv.rights_tags = jsonb_build_array('public:' || f.source_id)
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_fact_retractions fr
                                  WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                              )
                            ORDER BY f.id ASC
                        """),
                        {"fids": missing_fids},
                    ).all()
                for fid, source_id, content in crows:
                    if isinstance(content, dict) and isinstance(source_id, str) and source_id:
                        batch_items.append((fid, source_id, content))
        else:
            with dom_database.tx() as dom_conn:
                dom_conn.execute(text("SET TRANSACTION READ ONLY"))
                rows = dom_conn.execute(
                    text("""
                        SELECT f.id, f.source_id, dv.content
                        FROM dom_facts f
                        JOIN dom_fact_versions dv
                          ON dv.fact_id = f.id AND dv.version = f.current_version
                        WHERE f.info_domain = 'INF-PROC'
                          AND f.object_type = 'tendering.notice'
                          AND f.id > :after
                          AND dv.content->>'classification' = 'public'
                          AND dv.rights_tags = jsonb_build_array('public:' || f.source_id)
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                          )
                        ORDER BY f.id ASC
                        LIMIT :limit
                    """),
                    {"after": cursor, "limit": take},
                ).all()

            if not rows:
                break

            batch_items = []
            for fid, source_id, content in rows:
                cursor = fid
                scanned += 1
                if isinstance(content, dict) and isinstance(source_id, str) and source_id:
                    batch_items.append((fid, source_id, content))

        if not batch_items:
            continue

        try:
            batch_written = 0
            with ent_database.tx() as ent_conn:
                for _fid, source_id, content in batch_items:
                    harvested = harvest_procurement_notice(
                        ent_conn,
                        content,
                        source_id=source_id,
                        replace_version=rebuild,
                    )
                    batch_written += len(harvested)
                if dry_run:
                    ent_conn.rollback()
            mentions_written += batch_written
        except Exception:
            for fid, source_id, content in batch_items:
                last_exc: Exception | None = None
                for _attempt in range(2):
                    try:
                        with ent_database.tx() as ent_conn:
                            harvested = harvest_procurement_notice(
                                ent_conn,
                                content,
                                source_id=source_id,
                                replace_version=rebuild,
                            )
                            if dry_run:
                                ent_conn.rollback()
                        mentions_written += len(harvested)
                        last_exc = None
                        break
                    except Exception as exc:  # noqa: BLE001
                        last_exc = exc
                if last_exc is not None:
                    errors += 1
                    if len(error_samples) < 20:
                        error_samples.append({
                            "fact_id": fid,
                            "error": f"{type(last_exc).__name__}: {str(last_exc)[:200]}",
                        })

    if rebuild and not dry_run and (target_fids is not None or (limit == 0 and not after)):
        with ent_database.tx() as ent_conn:
            pruned_stale_mentions = int(
                ent_conn.execute(
                    text("""
                        DELETE FROM ent_public_org_mentions m
                        USING (
                            SELECT fact_id, max(fact_version) AS max_ver
                            FROM ent_public_org_mentions
                            GROUP BY fact_id
                        ) lv
                        WHERE m.fact_id = lv.fact_id
                          AND m.fact_version < lv.max_ver
                    """)
                ).rowcount
                or 0
            )
            purged_orphans = int(
                ent_conn.execute(
                    text("""
                        DELETE FROM ent_public_org_profiles p
                        WHERE NOT EXISTS (
                            SELECT 1 FROM ent_public_org_mentions m
                            WHERE (p.uscc IS NOT NULL AND m.uscc = p.uscc)
                               OR (p.uscc IS NULL AND m.uscc IS NULL AND m.name_norm = p.name_norm)
                        )
                    """)
                ).rowcount
                or 0
            )

    with ent_database.tx() as ent_conn:
        ent_conn.execute(text("SET TRANSACTION READ ONLY"))
        total_profiles = int(ent_conn.execute(text("SELECT count(*) FROM ent_public_org_profiles")).scalar_one() or 0)
        total_mentions = int(ent_conn.execute(text("SELECT count(*) FROM ent_public_org_mentions")).scalar_one() or 0)

    return {
        "scanned": scanned,
        "mentions_written": mentions_written,
        "pruned_stale_mentions": pruned_stale_mentions,
        "purged_orphans": purged_orphans,
        "errors": errors,
        "error_samples": error_samples,
        "last_id": cursor,
        "total_profiles": total_profiles,
        "total_mentions": total_mentions,
        "dry_run": dry_run,
        "rebuild": rebuild,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="mq-org-profile-backfill")
    parser.add_argument("--batch-size", type=int, default=200, help="Keyset batch size (1..500)")
    parser.add_argument("--limit", type=int, default=0, help="Max notices to scan (0 = all)")
    parser.add_argument("--after", default="", help="Resume keyset after ntc_ id")
    parser.add_argument("--dry-run", action="store_true", help="Roll back ent writes and emit summary")
    parser.add_argument("--purge-junk", action="store_true", help="Purge historical junk org mentions/profiles and exit")
    parser.add_argument("--only-missing", action="store_true", help="Only harvest notices missing current version in ent")
    parser.add_argument("--rebuild", action="store_true", help="Replace existing mentions per fact_version and sweep orphaned profiles")
    parser.add_argument("--fact-ids", default="", help="Comma-separated ntc_ IDs for targeted backfill/rebuild")
    args = parser.parse_args(argv)

    ent_dsn = os.environ.get(env_key(ENT_NAME, "DB_DSN"))
    if args.purge_junk:
        if not ent_dsn:
            print("未配置 MIAOQIA_ENTITY_GRAPH_DB_DSN", file=sys.stderr)
            return 2
        ent_db = db.Database(ent_dsn)
        try:
            with reqctx.use(reqctx.service("org-profile-backfill")):
                summary = purge_junk_org_data(ent_db, dry_run=args.dry_run)
            print(json.dumps(summary, ensure_ascii=False))
            return 0
        finally:
            ent_db.close()

    dom_dsn = os.environ.get(env_key(DOM_NAME, "DB_DSN"))
    if not dom_dsn or not ent_dsn:
        print("未配置 MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN 或 MIAOQIA_ENTITY_GRAPH_DB_DSN", file=sys.stderr)
        return 2

    parsed_fact_ids = [s.strip() for s in args.fact_ids.split(",") if s.strip()] if args.fact_ids.strip() else None

    dom_db = db.Database(dom_dsn)
    ent_db = db.Database(ent_dsn)
    try:
        with reqctx.use(reqctx.service("org-profile-backfill")):
            summary = backfill_org_profiles(
                dom_db,
                ent_db,
                batch_size=args.batch_size,
                limit=args.limit,
                after=args.after,
                dry_run=args.dry_run,
                only_missing=args.only_missing,
                rebuild=args.rebuild,
                fact_ids=parsed_fact_ids,
            )
        print(json.dumps(summary, ensure_ascii=False))
        return 1 if int(summary.get("errors") or 0) > 0 else 0
    finally:
        dom_db.close()
        ent_db.close()


if __name__ == "__main__":
    raise SystemExit(main())
