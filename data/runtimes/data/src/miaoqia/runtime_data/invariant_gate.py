"""Automated Corpus-Wide Business Invariant Gate CLI (`mq-invariant-gate`).

Evaluates INV-01 through INV-07 in low-RAM streaming mode (< 100 MiB RSS) against
PostgreSQL (dom + evd + ent + optional acq/search) and optional live OpenSearch/Gateway
endpoints, emitting deterministic JSON and Markdown scorecards.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import ssl
import sys
import time
from typing import Any

import yaml
from sqlalchemy import text

from miaoqia.domain_intelligence.domain.clustering import elect_cluster_representatives
from miaoqia.kernel import reqctx
from miaoqia.sdk.canon import clean_org_name, normalize_procurement_category, split_consortium_orgs, strip_cjk_inner_spaces

from .quality_common import (
    build_ssl_context,
    check_brand_list_hygiene,
    check_org_list_hygiene,
    collect_ev_refs,
    http_json,
    is_junk_procurement_org,
    load_source_catalog_sets,
    open_pg_database,
    peak_rss_mb,
    resolve_bearer,
)

BATCH_SIZE = 500
_CHINA_TZ_OFFSET_HOURS = 8
_WATCH_SMOKE_NAME = "[INV-GATE-SMOKE]"


def _safe_table_exists(conn, table_name: str) -> bool:
    return bool(conn.execute(text("SELECT to_regclass(:tbl) IS NOT NULL"), {"tbl": table_name}).scalar_one())


def _active_source_filter(excluded_sources: set[str], alias: str = "c") -> tuple[str, dict[str, Any]]:
    if not excluded_sources:
        return "TRUE", {}
    return f"NOT ({alias}.source_id = ANY(:excluded_sources))", {"excluded_sources": sorted(excluded_sources)}


def check_inv01_evidence_integrity(dom_db, evd_db, *, batch_size: int = BATCH_SIZE) -> dict[str, Any]:
    """INV-01 (P0): Streaming 0-orphan ev_*, snp_*, exr_* integrity across dom and evd."""
    notices_scanned = 0
    ev_refs_checked = 0
    orphan_ev_refs: list[str] = []
    orphan_snapshots: list[str] = []
    orphan_revisions: list[str] = []
    cursor = ""

    while True:
        with dom_db.tx() as dom_conn:
            dom_conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = dom_conn.execute(
                text("""
                    SELECT f.id, dv.snapshot_ref, dv.revision_ref, dv.content
                    FROM dom_facts f
                    JOIN dom_fact_versions dv
                      ON dv.fact_id = f.id AND dv.version = f.current_version
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND f.id > :after
                    ORDER BY f.id ASC
                    LIMIT :limit
                """),
                {"after": cursor, "limit": batch_size},
            ).all()
        if not rows:
            break

        batch_evs: set[str] = set()
        batch_snps: set[str] = set()
        batch_revs: set[str] = set()
        for fid, snp_ref, rev_ref, content in rows:
            cursor = fid
            notices_scanned += 1
            if isinstance(snp_ref, str) and snp_ref:
                batch_snps.add(snp_ref)
            if isinstance(rev_ref, str) and rev_ref:
                batch_revs.add(rev_ref)
            if isinstance(content, (dict, list)):
                batch_evs.update(collect_ev_refs(content))

        ev_refs_checked += len(batch_evs)
        with evd_db.tx() as evd_conn:
            evd_conn.execute(text("SET TRANSACTION READ ONLY"))
            if batch_evs:
                ev_list = sorted(batch_evs)
                found_evs = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                        {"ids": ev_list},
                    ).all()
                }
                for missing in sorted(batch_evs - found_evs):
                    if len(orphan_ev_refs) < 20:
                        orphan_ev_refs.append(missing)
            if batch_snps:
                snp_list = sorted(batch_snps)
                found_snps = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_snapshots WHERE id = ANY(:ids)"),
                        {"ids": snp_list},
                    ).all()
                }
                for missing in sorted(batch_snps - found_snps):
                    if len(orphan_snapshots) < 20:
                        orphan_snapshots.append(missing)
            if batch_revs:
                rev_list = sorted(batch_revs)
                found_revs = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_extraction_revisions WHERE id = ANY(:ids)"),
                        {"ids": rev_list},
                    ).all()
                }
                for missing in sorted(batch_revs - found_revs):
                    if len(orphan_revisions) < 20:
                        orphan_revisions.append(missing)

    # Check evd_extraction_revisions internal consistency in batches of 500
    rev_scanned = 0
    orphan_rev_evs: list[str] = []
    rev_cursor = ""
    while True:
        with evd_db.tx() as evd_conn:
            evd_conn.execute(text("SET TRANSACTION READ ONLY"))
            rev_rows = evd_conn.execute(
                text("""
                    SELECT id, facts
                    FROM evd_extraction_revisions
                    WHERE id > :after
                      AND jsonb_array_length(facts) > 0
                    ORDER BY id ASC
                    LIMIT :limit
                """),
                {"after": rev_cursor, "limit": batch_size},
            ).all()
            if not rev_rows:
                break
            rev_evs: set[str] = set()
            for rid, facts_json in rev_rows:
                rev_cursor = rid
                rev_scanned += 1
                rev_evs.update(collect_ev_refs(facts_json))
            if rev_evs:
                found_rev_evs = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                        {"ids": sorted(rev_evs)},
                    ).all()
                }
                for missing in sorted(rev_evs - found_rev_evs):
                    if len(orphan_rev_evs) < 20:
                        orphan_rev_evs.append(missing)

    orphan_award_line_evs: list[str] = []
    award_lines_scanned = 0
    award_brand_lines_scanned = 0
    with dom_db.tx() as dom_conn:
        dom_conn.execute(text("SET TRANSACTION READ ONLY"))
        has_al = _safe_table_exists(dom_conn, "public.dom_award_lines")
        has_abl = _safe_table_exists(dom_conn, "public.dom_award_brand_lines")
    if has_al:
        al_cursor = ""
        while True:
            with dom_db.tx() as dom_conn:
                dom_conn.execute(text("SET TRANSACTION READ ONLY"))
                al_rows = dom_conn.execute(
                    text("""
                        SELECT line_id, winner_evidence_ref, amount_evidence_ref, brand_evidence_ref
                        FROM dom_award_lines
                        WHERE line_id > :after
                        ORDER BY line_id ASC
                        LIMIT :limit
                    """),
                    {"after": al_cursor, "limit": batch_size},
                ).all()
            if not al_rows:
                break
            al_evs: set[str] = set()
            for lid, w_ev, a_ev, b_ev in al_rows:
                al_cursor = str(lid)
                award_lines_scanned += 1
                for ev in (w_ev, a_ev, b_ev):
                    if isinstance(ev, str) and ev:
                        al_evs.add(ev)
            if al_evs:
                ev_refs_checked += len(al_evs)
                with evd_db.tx() as evd_conn:
                    evd_conn.execute(text("SET TRANSACTION READ ONLY"))
                    found_al = {
                        r[0]
                        for r in evd_conn.execute(
                            text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                            {"ids": sorted(al_evs)},
                        ).all()
                    }
                    for missing in sorted(al_evs - found_al):
                        if len(orphan_award_line_evs) < 20:
                            orphan_award_line_evs.append(missing)
    if has_abl:
        abl_cursor = ""
        while True:
            with dom_db.tx() as dom_conn:
                dom_conn.execute(text("SET TRANSACTION READ ONLY"))
                abl_rows = dom_conn.execute(
                    text("""
                        SELECT line_id, brand_evidence_ref
                        FROM dom_award_brand_lines
                        WHERE line_id > :after
                        ORDER BY line_id ASC
                        LIMIT :limit
                    """),
                    {"after": abl_cursor, "limit": batch_size},
                ).all()
            if not abl_rows:
                break
            abl_evs: set[str] = set()
            for lid, b_ev in abl_rows:
                abl_cursor = str(lid)
                award_brand_lines_scanned += 1
                if isinstance(b_ev, str) and b_ev:
                    abl_evs.add(b_ev)
            if abl_evs:
                ev_refs_checked += len(abl_evs)
                with evd_db.tx() as evd_conn:
                    evd_conn.execute(text("SET TRANSACTION READ ONLY"))
                    found_abl = {
                        r[0]
                        for r in evd_conn.execute(
                            text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                            {"ids": sorted(abl_evs)},
                        ).all()
                    }
                    for missing in sorted(abl_evs - found_abl):
                        if len(orphan_award_line_evs) < 20:
                            orphan_award_line_evs.append(missing)

    with evd_db.tx() as evd_conn:
        evd_conn.execute(text("SET TRANSACTION READ ONLY"))
        total_live, with_url = evd_conn.execute(
            text("SELECT count(*), count(NULLIF(source_url, '')) FROM evd_live_observations")
        ).one()
    source_url_ratio = round((with_url / total_live), 4) if total_live else 1.0

    passed = (
        not orphan_ev_refs
        and not orphan_snapshots
        and not orphan_revisions
        and not orphan_rev_evs
        and not orphan_award_line_evs
    )
    return {
        "id": "INV-01",
        "severity": "P0",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "dom_notices_scanned": notices_scanned,
            "award_lines_scanned": award_lines_scanned,
            "award_brand_lines_scanned": award_brand_lines_scanned,
            "evd_revisions_scanned": rev_scanned,
            "ev_refs_checked": ev_refs_checked,
            "orphan_dom_ev_count": len(orphan_ev_refs),
            "orphan_award_line_ev_count": len(orphan_award_line_evs),
            "orphan_snapshot_count": len(orphan_snapshots),
            "orphan_revision_count": len(orphan_revisions),
            "orphan_evd_revision_ev_count": len(orphan_rev_evs),
            "live_observations": int(total_live),
            "live_source_url_ratio": source_url_ratio,
        },
        "samples": {
            "orphan_ev_refs": orphan_ev_refs,
            "orphan_award_line_evs": orphan_award_line_evs,
            "orphan_snapshots": orphan_snapshots,
            "orphan_revisions": orphan_revisions,
            "orphan_evd_rev_evs": orphan_rev_evs,
        },
    }


def check_inv02_clustering_hygiene(
    dom_db,
    *,
    excluded_sources: set[str],
    require_clusters: bool = False,
) -> dict[str, Any]:
    """INV-02 (P1): Project cluster completeness, 0 cross-scope merges, 0 high-entropy splits."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        has_clusters_tbl = _safe_table_exists(conn, "public.dom_project_clusters")
        active_notices = int(
            conn.execute(
                text(f"SELECT count(*) FROM dom_proc_notices_current c WHERE {filt_sql}"),
                filt_params,
            ).scalar_one()
        )
        if not has_clusters_tbl:
            status = "FAIL" if require_clusters and active_notices > 0 else "SKIP"
            return {
                "id": "INV-02",
                "severity": "P1",
                "status": status,
                "reason": "dom_project_clusters table not migrated",
                "metrics": {"active_notices": active_notices},
            }

        total_clusters = int(conn.execute(text("SELECT count(*) FROM dom_project_clusters")).scalar_one())
        total_members = int(conn.execute(text("SELECT count(*) FROM dom_project_cluster_members")).scalar_one())
        if total_members == 0 and active_notices > 0 and not require_clusters:
            return {
                "id": "INV-02",
                "severity": "P1",
                "status": "SKIP",
                "reason": "cluster_tables_empty_before_backfill",
                "metrics": {"active_notices": active_notices, "total_clusters": 0, "total_members": 0},
            }

        unclustered = int(
            conn.execute(
                text(f"""
                    SELECT count(*)
                    FROM dom_proc_notices_current c
                    LEFT JOIN dom_project_cluster_members m ON m.fact_id = c.fact_id
                    WHERE {filt_sql} AND m.fact_id IS NULL
                """),
                filt_params,
            ).scalar_one()
        )
        cross_scope_merges = [
            {"cluster_id": r[0], "scopes": list(r[1])}
            for r in conn.execute(
                text("""
                    SELECT m.cluster_id, array_agg(DISTINCT ck.scope ORDER BY ck.scope) AS scopes
                    FROM dom_project_cluster_members m
                    JOIN dom_notice_canonical_keys ck ON ck.fact_id = m.fact_id
                    GROUP BY m.cluster_id
                    HAVING count(DISTINCT ck.scope) > 1
                    LIMIT 20
                """)
            ).all()
        ]
        high_entropy_splits = [
            {"code_norm": r[0], "scope": r[1], "cluster_ids": list(r[2])}
            for r in conn.execute(
                text("""
                    SELECT ck.code_norm, ck.scope, array_agg(DISTINCT m.cluster_id ORDER BY m.cluster_id)
                    FROM dom_notice_canonical_keys ck
                    JOIN dom_project_cluster_members m ON m.fact_id = ck.fact_id
                    WHERE ck.code_high_entropy = true
                      AND ck.code_norm IS NOT NULL
                      AND ck.buyer_equiv_key IS NOT NULL
                      AND ck.is_content_dup = false
                    GROUP BY ck.code_norm, ck.scope, ck.buyer_equiv_key, COALESCE(ck.subproject_token, '')
                    HAVING count(DISTINCT m.cluster_id) > 1
                    LIMIT 20
                """)
            ).all()
        ]
        content_dups = int(
            conn.execute(text("SELECT count(*) FROM dom_project_cluster_members WHERE is_content_dup = true")).scalar_one()
        )
        multi_stage_clusters = int(
            conn.execute(text("SELECT count(*) FROM dom_project_clusters WHERE member_count >= 2")).scalar_one()
        )

    passed = unclustered == 0 and not cross_scope_merges and not high_entropy_splits
    return {
        "id": "INV-02",
        "severity": "P1",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "active_notices": active_notices,
            "total_clusters": total_clusters,
            "total_members": total_members,
            "unclustered_active_notices": unclustered,
            "cross_scope_merges": len(cross_scope_merges),
            "high_entropy_code_splits": len(high_entropy_splits),
            "content_dup_count": content_dups,
            "multi_member_clusters": multi_stage_clusters,
        },
        "samples": {
            "cross_scope_merges": cross_scope_merges,
            "high_entropy_code_splits": high_entropy_splits,
        },
    }


def check_inv03_temporal_and_regions(
    dom_db,
    *,
    excluded_sources: set[str],
    # Unlocalized national-public-resources aggregator notices remain NULL under Wave 4A anti-fabrication rules (~4% live),
    # while all 39 non-aggregator regional & central-SOE portals strictly enforce 0 null regions.
    max_null_region_ratio: float = 0.05,
    gateway_url: str | None = None,
    bearer: str | None = None,
    gateway_ssl: ssl.SSLContext | None = None,
) -> dict[str, Any]:
    """INV-03 (P0/P1): 0 null published_at, 0 future dates, 0 non-aggregator & <5% overall null region, published_desc sort & 100000 coverage."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        row = conn.execute(
            text(f"""
                SELECT
                    count(*) AS total,
                    count(*) FILTER (WHERE c.published_at IS NULL) AS null_pub,
                    count(*) FILTER (
                        WHERE c.published_at > COALESCE(c.observed_at, c.first_observed_at) + interval '24 hours'
                           OR c.published_at < '2010-01-01T00:00:00Z'::timestamptz
                    ) AS bad_pub,
                    count(*) FILTER (WHERE c.region_code IS NULL OR c.region_code = '') AS null_region,
                    count(*) FILTER (
                        WHERE (c.region_code IS NULL OR c.region_code = '')
                          AND c.source_id <> 'national-public-resources'
                    ) AS non_agg_null_region
                FROM dom_proc_notices_current c
                WHERE {filt_sql}
            """),
            filt_params,
        ).one()
        total, null_pub, bad_pub, null_region, non_agg_null_region = (
            int(row[0]),
            int(row[1]),
            int(row[2]),
            int(row[3]),
            int(row[4]),
        )

    null_region_ratio = round(null_region / total, 4) if total else 0.0
    gw_metrics: dict[str, Any] = {}
    gw_failures: list[str] = []

    if gateway_url and bearer:
        headers = {"Authorization": f"Bearer {bearer}"}
        st_sort, sort_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"kind": "notice"}, "sort": "published_desc", "page_size": 50},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_sort != 200 or not isinstance(sort_body, dict):
            gw_failures.append(f"published_desc HTTP {st_sort}")
        else:
            hits = sort_body.get("hits") or []
            gw_null_pub = 0
            saw_body_by_day: set[str] = set()
            sort_inversions = 0
            # Under valid same-day tie-break (non-estimated notice_body beats estimated fallback),
            # once an estimated hit appears on day D, NO non-estimated notice_body hit may appear later on the same day D.
            est_seen_by_day: set[str] = set()
            for hit in hits:
                s = hit.get("summary") or {}
                pub = s.get("published_at")
                if not isinstance(pub, str) or not pub:
                    gw_null_pub += 1
                    continue
                try:
                    dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
                    day_cst = (dt + timedelta(hours=_CHINA_TZ_OFFSET_HOURS)).date().isoformat()
                except ValueError:
                    gw_null_pub += 1
                    continue
                est = bool(s.get("published_at_estimated"))
                if est:
                    est_seen_by_day.add(day_cst)
                else:
                    saw_body_by_day.add(day_cst)
                    if day_cst in est_seen_by_day:
                        sort_inversions += 1
            gw_metrics["published_desc_checked"] = len(hits)
            gw_metrics["published_desc_null_pub"] = gw_null_pub
            gw_metrics["published_desc_same_day_inversions"] = sort_inversions
            if gw_null_pub > 0:
                gw_failures.append(f"published_desc returned {gw_null_pub} null published_at")
            if sort_inversions > 0:
                gw_failures.append(f"published_desc had {sort_inversions} same-day estimated inversions")

        st_reg, reg_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"region": "100000"}, "page_size": 1},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_reg != 200 or not isinstance(reg_body, dict):
            gw_failures.append(f"region=100000 HTTP {st_reg}")
        else:
            reg_hits = reg_body.get("total_hits")
            gw_metrics["region_100000_total_hits"] = reg_hits
            if not isinstance(reg_hits, int) or reg_hits <= 0:
                gw_failures.append(f"region=100000 total_hits={reg_hits}")

    passed = (
        null_pub == 0
        and bad_pub == 0
        and non_agg_null_region == 0
        and null_region_ratio < max_null_region_ratio
        and not gw_failures
    )
    return {
        "id": "INV-03",
        "severity": "P0" if (null_pub or bad_pub) else "P1",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "active_notices": total,
            "null_published_at_count": null_pub,
            "invalid_or_future_published_at_count": bad_pub,
            "null_region_code_count": null_region,
            "non_aggregator_null_region_count": non_agg_null_region,
            "null_region_code_ratio": null_region_ratio,
            **gw_metrics,
        },
        "failures": gw_failures,
    }


def check_inv04_canon_and_org_dossiers(
    dom_db,
    ent_db=None,
    *,
    excluded_sources: set[str],
    top_n: int = 500,
    gateway_url: str | None = None,
    bearer: str | None = None,
    opensearch_url: str | None = None,
    opensearch_index: str = "mq-public-procurement-current",
    opensearch_ssl: ssl.SSLContext | None = None,
    gateway_ssl: ssl.SSLContext | None = None,
    max_org_lookup_ms: float = 500.0,
    max_ent_lookup_ms: float = 200.0,
) -> dict[str, Any]:
    """INV-04 (P0/P1): Top-500 & 5-slice Top-30 buyer/winner/candidate/brand hygiene + org_* lookup latency/dedup & s03 health."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    params = {**filt_params, "top_n": top_n}
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        top_buyers = [
            r[0]
            for r in conn.execute(
                text(f"""
                    SELECT c.buyer_name, count(*) AS cnt
                    FROM dom_proc_notices_current c
                    WHERE {filt_sql} AND c.buyer_name IS NOT NULL AND c.buyer_name <> ''
                    GROUP BY c.buyer_name
                    ORDER BY cnt DESC, c.buyer_name ASC
                    LIMIT :top_n
                """),
                params,
            ).all()
        ]
        top_winners = [
            r[0]
            for r in conn.execute(
                text(f"""
                    SELECT w, count(*) AS cnt
                    FROM dom_proc_notices_current c
                    CROSS JOIN LATERAL unnest(c.winner_names) AS w
                    WHERE {filt_sql} AND w IS NOT NULL AND w <> ''
                    GROUP BY w
                    ORDER BY cnt DESC, w ASC
                    LIMIT :top_n
                """),
                params,
            ).all()
        ]

    top_candidates: list[str] = []
    null_public_org_id = 0
    consortium_org_profiles = 0
    ent_profiles_checked = 0
    stale_mentions_count = 0
    bad_org_profiles: list[str] = []
    max_ent_lookup_ms_seen = 0.0
    ent_errors: list[str] = []
    if ent_db is not None:
        ent_filt_sql, ent_filt_params = _active_source_filter(excluded_sources, alias="m")
        with ent_db.tx() as ent_conn:
            ent_conn.execute(text("SET TRANSACTION READ ONLY"))
            if _safe_table_exists(ent_conn, "public.ent_public_org_mentions"):
                stale_mentions_count = int(
                    ent_conn.execute(
                        text("""
                            WITH lv AS (
                                SELECT fact_id, max(fact_version) AS mv
                                FROM ent_public_org_mentions
                                GROUP BY fact_id
                            )
                            SELECT count(*)
                            FROM ent_public_org_mentions m
                            JOIN lv
                              ON lv.fact_id = m.fact_id AND m.fact_version < lv.mv
                        """)
                    ).scalar_one()
                )
            top_candidates = [
                r[0]
                for r in ent_conn.execute(
                    text(f"""
                        WITH latest_versions AS (
                            SELECT fact_id, max(fact_version) AS fv
                            FROM ent_public_org_mentions
                            GROUP BY fact_id
                        )
                        SELECT m.name_raw, count(*) AS cnt
                        FROM ent_public_org_mentions m
                        JOIN latest_versions lv
                          ON lv.fact_id = m.fact_id AND lv.fv = m.fact_version
                        WHERE {ent_filt_sql} AND m.role = 'candidate' AND m.name_raw <> ''
                        GROUP BY m.name_raw
                        ORDER BY cnt DESC, m.name_raw ASC
                        LIMIT :top_n
                    """),
                    {**ent_filt_params, "top_n": top_n},
                ).all()
            ]
            if _safe_table_exists(ent_conn, "public.ent_public_org_profiles"):
                null_public_org_id = int(
                    ent_conn.execute(
                        text("SELECT count(*) FROM ent_public_org_profiles WHERE public_org_id IS NULL")
                    ).scalar_one()
                )
                consortium_org_profiles = int(
                    ent_conn.execute(
                        text("""
                            SELECT count(*) FROM ent_public_org_profiles
                            WHERE (
                                display_name ~ '(联合体|牵头人|成员单位)'
                                AND (
                                    display_name ~ '(牵头人|成员单位|[；;])'
                                    OR display_name !~ '(项目经理部|工程总承包部|总承包部|项目部|指挥部|分部|经理部)$'
                                )
                            )
                               OR position(E'\n' in display_name) > 0
                        """)
                    ).scalar_one()
                )
                p_after = ""
                while True:
                    p_rows = ent_conn.execute(
                        text("""
                            SELECT profile_key, display_name
                            FROM ent_public_org_profiles
                            WHERE profile_key > :after
                            ORDER BY profile_key ASC
                            LIMIT 2000
                        """),
                        {"after": p_after},
                    ).all()
                    if not p_rows:
                        break
                    for pk, disp in p_rows:
                        p_after = pk
                        ent_profiles_checked += 1
                        if not isinstance(disp, str) or is_junk_procurement_org(disp):
                            bad_org_profiles.append(str(disp))
                        else:
                            cn = clean_org_name(disp)
                            parts = split_consortium_orgs(disp)
                            if not cn or cn != disp or len(parts) != 1 or parts[0] != disp:
                                bad_org_profiles.append(disp)
                ent_probe_terms = ["华为"]
                if top_winners:
                    ent_probe_terms.append(top_winners[0][:12])
                for eterm in ent_probe_terms:
                    t_ent0 = time.monotonic()
                    ent_conn.execute(
                        text("""
                            SELECT profile_key, public_org_id, display_name
                            FROM ent_public_org_profiles
                            WHERE name_norm LIKE :pat ESCAPE '\\'
                            ORDER BY mention_count DESC
                            LIMIT 5
                        """),
                        {"pat": f"%{eterm}%"},
                    ).all()
                    ent_ms = (time.monotonic() - t_ent0) * 1000.0
                    if ent_ms > max_ent_lookup_ms_seen:
                        max_ent_lookup_ms_seen = ent_ms
                    if ent_ms > max_ent_lookup_ms:
                        ent_errors.append(f"ent lookup '{eterm}' latency {ent_ms:.1f}ms > {max_ent_lookup_ms:.1f}ms")

    gw_errors: list[str] = []
    brand_counter: Counter[str] = Counter()
    # Stream explicit item brands from active notices if no OpenSearch agg; merge OpenSearch brands.raw when available
    if opensearch_url:
        st_agg, agg_body = http_json(
            "POST",
            f"{opensearch_url.rstrip('/')}/{opensearch_index}/_search",
            payload={
                "size": 0,
                "query": {"bool": {"filter": [{"term": {"ref.kind": "notice"}}, {"term": {"withdrawn": False}}]}},
                "aggs": {"top_brands": {"terms": {"field": "brands.raw", "size": top_n}}},
            },
            ssl_context=opensearch_ssl,
        )
        if st_agg != 200 or not isinstance(agg_body, dict):
            gw_errors.append(f"OpenSearch top_brands agg HTTP {st_agg}")
        else:
            for bucket in ((agg_body.get("aggregations") or {}).get("top_brands") or {}).get("buckets") or ():
                if bucket.get("key"):
                    brand_counter[str(bucket["key"])] += int(bucket.get("doc_count") or 1)
    if not brand_counter:
        bcursor = ""
        while True:
            with dom_db.tx() as dom_conn:
                dom_conn.execute(text("SET TRANSACTION READ ONLY"))
                brows = dom_conn.execute(
                    text(f"""
                        SELECT c.fact_id, dv.content
                        FROM dom_proc_notices_current c
                        JOIN dom_fact_versions dv
                          ON dv.fact_id = c.fact_id AND dv.version = c.current_version
                        WHERE {filt_sql} AND c.fact_id > :after
                        ORDER BY c.fact_id ASC
                        LIMIT :limit
                    """),
                    {**filt_params, "after": bcursor, "limit": BATCH_SIZE},
                ).all()
            if not brows:
                break
            for fid, content in brows:
                bcursor = fid
                if not isinstance(content, dict):
                    continue
                for lot in content.get("lots") or ():
                    for item in lot.get("items") or ():
                        b = item.get("brand") if isinstance(item, dict) else None
                        if isinstance(b, dict) and isinstance(b.get("value"), str) and b["value"].strip():
                            brand_counter[b["value"].strip()] += 1
        brand_list = [b for b, _ in brand_counter.most_common(top_n)]
    else:
        brand_list = [b for b, _ in brand_counter.most_common(top_n)]

    bad_buyers = check_org_list_hygiene(top_buyers)
    bad_winners = check_org_list_hygiene(top_winners)
    bad_candidates = check_org_list_hygiene(top_candidates)
    brand_hygiene = check_brand_list_hygiene(brand_list)

    gw_org_checks = 0
    max_lookup_ms = 0.0
    if gateway_url and bearer:
        headers = {"Authorization": f"Bearer {bearer}"}
        analytics_slices = (
            ("global", {}),
            ("slice_candidate", {"notice_type": "candidate"}),
            ("slice_award", {"notice_type": "award"}),
            ("slice_security_weak_current", {"category": "security_weak_current"}),
            ("slice_medical_equipment", {"category": "medical_equipment"}),
            ("slice_works", {"procurement_category": "works"}),
            ("slice_it_software", {"category": "it_software"}),
            ("slice_office_supplies", {"category": "office_supplies"}),
            ("slice_electrical_power", {"category": "electrical_power"}),
        )
        for slice_name, extra_q in analytics_slices:
            st_an, an_body = http_json(
                "POST",
                f"{gateway_url.rstrip('/')}/v1/search/analytics",
                payload={"query": {"kind": "notice", **extra_q}, "top_n": 30},
                headers=headers,
                ssl_context=gateway_ssl,
            )
            if st_an != 200 or not isinstance(an_body, dict):
                gw_errors.append(f"/v1/search/analytics[{slice_name}] HTTP {st_an}")
                continue
            tn_val = an_body.get("total_notices")
            tp_val = an_body.get("total_projects")
            if isinstance(tn_val, int) and isinstance(tp_val, int) and tp_val > tn_val:
                gw_errors.append(f"analytics[{slice_name}] total_projects ({tp_val}) > total_notices ({tn_val})")
            for key_name, checker in (
                ("top_buyers", check_org_list_hygiene),
                ("top_winners", check_org_list_hygiene),
                ("top_candidates", check_org_list_hygiene),
            ):
                vals = [b.get("value", "") for b in (an_body.get(key_name) or ()) if isinstance(b, dict)]
                bad = checker(vals)
                if bad:
                    gw_errors.append(f"analytics[{slice_name}].{key_name} junk: {bad[:5]}")
            brand_vals = [b.get("value", "") for b in (an_body.get("top_brands") or ()) if isinstance(b, dict)]
            bh = check_brand_list_hygiene(brand_vals)
            if bh["junk_brands"] or bh["alias_splits"] or bh["unnormalized_aliases"]:
                gw_errors.append(f"analytics[{slice_name}].top_brands hygiene violation: {bh}")

        st_s03, s03_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={
                "group_by": "project",
                "query": {"kind": "notice", "text": "运维", "procurement_category": "services"},
                "page_size": 5,
            },
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_s03 != 200 or not isinstance(s03_body, dict) or s03_body.get("total_hits") is None or s03_body.get("facets") is None:
            gw_errors.append(f"s03_it_om_services search failed or returned null total_hits/facets: status={st_s03}")

        # Verify org_* lookup & dossier endpoints (0 x 503, 200/404 only, zero duplicate norm names, < max_org_lookup_ms)
        from urllib.parse import quote
        http_json(
            "GET",
            f"{gateway_url.rstrip('/')}/v1/organizations/lookup?q={quote('华为')}&limit=1",
            headers=headers,
            ssl_context=gateway_ssl,
        )
        probe_terms = ["华为"]
        if top_winners:
            probe_terms.append(top_winners[0][:12])
        org_ids: list[str] = []
        for term in probe_terms:
            t0 = time.monotonic()
            st_lk, lk_body = http_json(
                "GET",
                f"{gateway_url.rstrip('/')}/v1/organizations/lookup?q={quote(term)}&limit=5",
                headers=headers,
                ssl_context=gateway_ssl,
            )
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            gw_org_checks += 1
            if st_lk != 200 or not isinstance(lk_body, dict):
                gw_errors.append(f"organizations/lookup?q={term} HTTP {st_lk}")
                continue
            if elapsed_ms > max_org_lookup_ms:
                t1 = time.monotonic()
                st_lk2, lk_body2 = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/organizations/lookup?q={quote(term)}&limit=5",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                elapsed2_ms = (time.monotonic() - t1) * 1000.0
                gw_org_checks += 1
                if st_lk2 != 200 or not isinstance(lk_body2, dict):
                    gw_errors.append(f"organizations/lookup?q={term} retry HTTP {st_lk2}")
                    continue
                elapsed_ms = min(elapsed_ms, elapsed2_ms)
                lk_body = lk_body2
            if elapsed_ms > max_lookup_ms:
                max_lookup_ms = elapsed_ms
            if elapsed_ms > max_org_lookup_ms:
                gw_errors.append(f"organizations/lookup?q={term} latency {elapsed_ms:.1f}ms > {max_org_lookup_ms:.1f}ms")
            seen_norm_names: set[str] = set()
            for item in lk_body.get("items") or ():
                oid = item.get("org_id")
                if isinstance(oid, str) and oid.startswith("org_") and oid not in org_ids:
                    org_ids.append(oid)
                nm = item.get("name")
                if isinstance(nm, str) and nm.strip():
                    norm_nm = (clean_org_name(nm) or nm.strip()).lower()
                    if norm_nm in seen_norm_names:
                        gw_errors.append(f"organizations/lookup?q={term} duplicate normalized profile: {norm_nm}")
                    seen_norm_names.add(norm_nm)
        for oid in org_ids[:5]:
            st_obj, obj_body = http_json(
                "GET",
                f"{gateway_url.rstrip('/')}/v1/objects/{oid}",
                headers=headers,
                ssl_context=gateway_ssl,
            )
            gw_org_checks += 1
            if st_obj != 200 or not isinstance(obj_body, dict):
                gw_errors.append(f"GET /v1/objects/{oid} HTTP {st_obj}")
            for sec_name in ("summary", "registration", "won_history"):
                st_sec, _ = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/objects/{oid}/sections/{sec_name}",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                gw_org_checks += 1
                if st_sec != 200:
                    gw_errors.append(f"GET /v1/objects/{oid}/sections/{sec_name} HTTP {st_sec}")
        st_404, _ = http_json(
            "GET",
            f"{gateway_url.rstrip('/')}/v1/objects/org_00000000000000000000000000",
            headers=headers,
            ssl_context=gateway_ssl,
        )
        gw_org_checks += 1
        if st_404 != 404:
            gw_errors.append(f"GET unknown org_* expected 404, got {st_404}")

    all_errors = [*ent_errors, *gw_errors]
    passed = (
        not bad_buyers
        and not bad_winners
        and not bad_candidates
        and not bad_org_profiles
        and null_public_org_id == 0
        and consortium_org_profiles == 0
        and stale_mentions_count == 0
        and not brand_hygiene["junk_brands"]
        and not brand_hygiene["alias_splits"]
        and not brand_hygiene["unnormalized_aliases"]
        and not all_errors
    )
    return {
        "id": "INV-04",
        "severity": "P0" if all_errors else "P1",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "top_buyers_checked": len(top_buyers),
            "top_winners_checked": len(top_winners),
            "top_candidates_checked": len(top_candidates),
            "ent_profiles_checked": ent_profiles_checked,
            "stale_mentions_count": stale_mentions_count,
            "top_brands_checked": brand_hygiene["checked"],
            "bad_buyers_count": len(bad_buyers),
            "bad_winners_count": len(bad_winners),
            "bad_candidates_count": len(bad_candidates),
            "bad_org_profiles_count": len(bad_org_profiles),
            "consortium_org_profiles_count": consortium_org_profiles,
            "null_public_org_id_count": null_public_org_id,
            "max_ent_lookup_ms": round(max_ent_lookup_ms_seen, 2),
            "max_lookup_ms": round(max_lookup_ms, 2),
            "junk_brands_count": len(brand_hygiene["junk_brands"]),
            "brand_alias_splits_count": len(brand_hygiene["alias_splits"]),
            "unnormalized_brand_aliases_count": len(brand_hygiene["unnormalized_aliases"]),
            "gateway_org_checks": gw_org_checks,
        },
        "samples": {
            "bad_buyers": bad_buyers[:10],
            "bad_winners": bad_winners[:10],
            "bad_candidates": bad_candidates[:10],
            "bad_org_profiles": bad_org_profiles[:10],
            "brand_hygiene": brand_hygiene,
            "gateway_errors": all_errors,
        },
    }


def check_inv05_yield_and_classification(
    dom_db,
    *,
    excluded_sources: set[str],
    min_buyer_yield: float = 0.75,
    min_pcat_yield: float = 0.70,
    min_award_priced_yield: float = 0.60,
) -> dict[str, Any]:
    """INV-05 (P1): Structured yields, works/goods classification precision, and amount sanity."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        agg = conn.execute(
            text(f"""
                SELECT
                    count(*) AS total,
                    count(*) FILTER (WHERE c.buyer_name IS NOT NULL AND c.buyer_name <> '') AS with_buyer,
                    count(*) FILTER (WHERE c.procurement_category IS NOT NULL AND c.procurement_category <> '') AS with_pcat,
                    count(*) FILTER (WHERE c.notice_type = 'award') AS awards,
                    count(*) FILTER (
                        WHERE c.notice_type = 'award'
                          AND c.award_amount_cny IS NOT NULL
                          AND c.award_amount_cny > 0
                    ) AS priced_awards,
                    count(*) FILTER (
                        WHERE c.budget_cny < 0 OR c.award_amount_cny < 0
                           OR c.budget_cny > 1000000000000 OR c.award_amount_cny > 1000000000000
                    ) AS amount_outliers
                FROM dom_proc_notices_current c
                WHERE {filt_sql}
            """),
            filt_params,
        ).one()
        total, with_buyer, with_pcat, awards, priced_awards, amount_outliers = [int(x) for x in agg]

    works_leak_samples: list[dict[str, str]] = []
    sw_services_leak_samples: list[dict[str, str]] = []
    cursor = ""
    while True:
        with dom_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text(f"""
                    SELECT c.fact_id, c.procurement_category, c.title, c.categories
                    FROM dom_proc_notices_current c
                    WHERE {filt_sql}
                      AND c.procurement_category IN ('works', 'services')
                      AND c.fact_id > :after
                    ORDER BY c.fact_id ASC
                    LIMIT :limit
                """),
                {**filt_params, "after": cursor, "limit": BATCH_SIZE},
            ).all()
        if not rows:
            break
        for fid, pcat, title, cats in rows:
            cursor = fid
            recomputed = normalize_procurement_category(pcat, title or "", list(cats or ()))
            if pcat == "works" and recomputed != "works":
                if len(works_leak_samples) < 20:
                    works_leak_samples.append({"fact_id": fid, "title": title, "expected": str(recomputed)})
            elif pcat == "services" and recomputed == "goods":
                if len(sw_services_leak_samples) < 20:
                    sw_services_leak_samples.append({"fact_id": fid, "title": title, "expected": str(recomputed)})

    buyer_yield = round(with_buyer / total, 4) if total else 1.0
    pcat_yield = round(with_pcat / total, 4) if total else 1.0
    award_priced_yield = round(priced_awards / awards, 4) if awards else 1.0

    passed = (
        amount_outliers == 0
        and not works_leak_samples
        and not sw_services_leak_samples
        and buyer_yield >= min_buyer_yield
        and pcat_yield >= min_pcat_yield
        and award_priced_yield >= min_award_priced_yield
    )
    return {
        "id": "INV-05",
        "severity": "P1",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "active_notices": total,
            "buyer_yield": buyer_yield,
            "procurement_category_yield": pcat_yield,
            "award_count": awards,
            "award_priced_yield": award_priced_yield,
            "amount_outliers": amount_outliers,
            "works_leakage_count": len(works_leak_samples),
            "packaged_software_services_leak_count": len(sw_services_leak_samples),
        },
        "samples": {
            "works_leakage": works_leak_samples,
            "packaged_software_services_leak": sw_services_leak_samples,
        },
    }


def check_inv06_rights_access_and_watches(
    *,
    packs_dir: str | Path,
    acq_db=None,
    search_db=None,
    opensearch_url: str | None = None,
    opensearch_index: str = "mq-public-procurement-current",
    opensearch_ssl: ssl.SSLContext | None = None,
) -> dict[str, Any]:
    """INV-06 (P0): Zero revoked/staged source leaks, clean deferred_access_review discovery, zero stale watches."""
    _active_sources, staged_sources = load_source_catalog_sets(packs_dir)
    revoked_sources: set[str] = set()
    if acq_db is not None:
        with acq_db.tx() as acq_conn:
            acq_conn.execute(text("SET TRANSACTION READ ONLY"))
            if _safe_table_exists(acq_conn, "acq_rights.public_source_state"):
                revoked_sources = {
                    r[0]
                    for r in acq_conn.execute(
                        text("SELECT source_id FROM acq_rights.public_source_state WHERE revoked = true")
                    ).all()
                }
    forbidden_sources = sorted(staged_sources | revoked_sources)

    leaked_os_sources: dict[str, int] = {}
    if opensearch_url and forbidden_sources:
        st_os, os_body = http_json(
            "POST",
            f"{opensearch_url.rstrip('/')}/{opensearch_index}/_search",
            payload={
                "size": 0,
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"withdrawn": False}},
                            {"terms": {"source_ids": forbidden_sources}},
                        ]
                    }
                },
                "aggs": {"by_source": {"terms": {"field": "source_ids", "size": len(forbidden_sources)}}},
            },
            ssl_context=opensearch_ssl,
        )
        if st_os != 200 or not isinstance(os_body, dict):
            leaked_os_sources["__opensearch_error__"] = st_os
        else:
            for b in ((os_body.get("aggregations") or {}).get("by_source") or {}).get("buckets") or ():
                if int(b.get("doc_count") or 0) > 0 and b.get("key") in forbidden_sources:
                    leaked_os_sources[str(b["key"])] = int(b["doc_count"])

    stale_watches: list[dict[str, str]] = []
    if search_db is not None:
        with reqctx.use(reqctx.service("detection")), search_db.tx() as sconn:
            sconn.execute(text("SET TRANSACTION READ ONLY"))
            if _safe_table_exists(sconn, "public.sea_saved_watches"):
                for wid, wname in sconn.execute(
                    text("""
                        SELECT id, name FROM sea_saved_watches
                        WHERE name LIKE '[R%' OR name LIKE '[INV-GATE%'
                        LIMIT 20
                    """)
                ).all():
                    stale_watches.append({"id": wid, "name": wname})

    discovery_violations: list[dict[str, str]] = []
    discovery_dir = Path(packs_dir) / "information_domains/procurement/discovery"
    deferred_count = 0
    if discovery_dir.is_dir():
        for yml in sorted(discovery_dir.glob("*.yaml")):
            loaded = yaml.safe_load(yml.read_text(encoding="utf-8")) or {}
            portals = loaded.get("portals") or loaded.get("entries") or ()
            for p in portals:
                if not isinstance(p, dict) or p.get("status") != "deferred_access_review":
                    continue
                deferred_count += 1
                pid = str(p.get("portal_id") or yml.name)
                tech = p.get("tech") or {}
                probes = p.get("probes") or {}
                if tech.get("access_mode") != "auth_or_challenge_gated":
                    discovery_violations.append({"portal_id": pid, "issue": "access_mode != auth_or_challenge_gated"})
                if not probes.get("blocker_reason"):
                    discovery_violations.append({"portal_id": pid, "issue": "missing blocker_reason"})
                if not probes.get("recheck_after"):
                    discovery_violations.append({"portal_id": pid, "issue": "missing recheck_after"})

    passed = not leaked_os_sources and not stale_watches and not discovery_violations
    return {
        "id": "INV-06",
        "severity": "P0",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "revoked_sources": len(revoked_sources),
            "staged_sources": len(staged_sources),
            "opensearch_leaked_sources": len(leaked_os_sources),
            "stale_test_watches": len(stale_watches),
            "deferred_access_review_portals": deferred_count,
            "discovery_violations": len(discovery_violations),
        },
        "samples": {
            "leaked_os_sources": leaked_os_sources,
            "stale_watches": stale_watches,
            "discovery_violations": discovery_violations[:20],
        },
    }


def check_inv07_parity_replay_and_smoke(
    dom_db,
    *,
    excluded_sources: set[str],
    max_parity_drift: int = 0,
    cross_surface_samples: int = 100,
    replay_status_json: str | Path | None = None,
    search_db=None,
    opensearch_url: str | None = None,
    opensearch_index: str = "mq-public-procurement-current",
    gateway_url: str | None = None,
    bearer: str | None = None,
    opensearch_ssl: ssl.SSLContext | None = None,
    gateway_ssl: ssl.SSLContext | None = None,
) -> dict[str, Any]:
    """INV-07 (P0/P1): PG <-> OS <-> Gateway parity, replay conflict=0/gaps=[], 100 cross-surface checks & cold-start smoke."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    failures: list[str] = []
    award_lines_active_notices: int | None = None
    award_lines_orphan_clusters: int | None = None
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        has_clusters = _safe_table_exists(conn, "public.dom_project_cluster_members")
        has_al = _safe_table_exists(conn, "public.dom_award_lines")
        if has_clusters:
            # Mirror Commit 3B + Wave 18A.2 + dom_award_lines parity in ONE single-statement CTE
            # (guaranteed identical MVCC snapshot even under READ COMMITTED inside dom_db.tx()).
            if has_al:
                al_filt, al_params = _active_source_filter(excluded_sources, alias="al")
                filt_params = {**filt_params, **al_params}
                al_cte = f""",
                    active_al AS (
                        SELECT fact_id, cluster_id, is_content_dup, is_stage_active, is_project_active
                        FROM dom_award_lines al
                        WHERE {al_filt}
                    ),
                    orphan_cl AS (
                        SELECT cluster_id
                        FROM active_al
                        GROUP BY cluster_id
                        HAVING bool_or(NOT is_content_dup) AND count(*) FILTER (WHERE is_project_active) = 0
                    ),
                    al_summary AS (
                        SELECT
                            (SELECT count(*) FROM dom_award_lines)::bigint AS al_total,
                            (SELECT count(DISTINCT fact_id) FROM active_al)::bigint AS al_active_ntc,
                            (SELECT count(*) FROM orphan_cl)::bigint AS al_orphan_cl,
                            (SELECT count(DISTINCT fact_id) FROM active_al WHERE is_stage_active)::bigint AS al_stage_active_ntc
                    )"""
                al_cols_summary = """
                        (SELECT al_total FROM al_summary)::bigint AS al_total,
                        (SELECT al_active_ntc FROM al_summary)::bigint AS al_active_ntc,
                        (SELECT al_orphan_cl FROM al_summary)::bigint AS al_orphan_cl,
                        (SELECT al_stage_active_ntc FROM al_summary)::bigint AS al_stage_active_ntc,"""
            else:
                al_cte = ""
                al_cols_summary = """
                        0::bigint AS al_total,
                        NULL::bigint AS al_active_ntc,
                        NULL::bigint AS al_orphan_cl,
                        NULL::bigint AS al_stage_active_ntc,"""
            snap_rows = conn.execute(
                text(f"""
                    WITH active AS (
                        SELECT
                            c.fact_id,
                            c.source_id,
                            m.cluster_id,
                            COALESCE(m.is_content_dup, false) AS is_content_dup,
                            COALESCE(NULLIF(c.notice_type, ''), 'tender') AS norm_notice_type,
                            c.notice_type,
                            c.award_amount_cny,
                            c.budget_cny
                        FROM dom_proc_notices_current c
                        LEFT JOIN dom_project_cluster_members m ON m.fact_id = c.fact_id
                        WHERE {filt_sql}
                    ),
                    dups AS (
                        SELECT COALESCE(SUM(
                            CASE WHEN has_non_dup THEN dup_cnt ELSE GREATEST(dup_cnt - 1, 0) END
                        ), 0) AS effective_content_dups
                        FROM (
                            SELECT cluster_id, norm_notice_type,
                                   bool_or(NOT is_content_dup) AS has_non_dup,
                                   count(*) FILTER (WHERE is_content_dup) AS dup_cnt
                            FROM active
                            WHERE cluster_id IS NOT NULL
                            GROUP BY cluster_id, norm_notice_type
                        ) g
                    ),
                    cluster_counts AS (
                        SELECT cluster_id, count(*) AS cnt
                        FROM active
                        WHERE cluster_id IS NOT NULL
                        GROUP BY cluster_id
                    ),
                    singleton_stage AS (
                        SELECT count(*) AS cnt
                        FROM active a
                        LEFT JOIN cluster_counts cc ON cc.cluster_id = a.cluster_id
                        WHERE a.cluster_id IS NULL OR COALESCE(cc.cnt, 1) = 1
                    ),
                    multi_clusters AS (
                        SELECT cluster_id
                        FROM cluster_counts
                        WHERE cnt >= 2
                    ){al_cte}
                    SELECT
                        'summary' AS row_kind,
                        (SELECT count(*) FROM active)::bigint AS pg_active,
                        (SELECT effective_content_dups FROM dups)::bigint AS effective_content_dups,
                        (SELECT cnt FROM singleton_stage)::bigint AS singleton_stage_cnt,
                        {al_cols_summary}
                        NULL::text AS cluster_id,
                        NULL::text AS fact_id,
                        NULL::text AS source_id,
                        NULL::boolean AS is_content_dup,
                        NULL::text AS notice_type,
                        NULL::integer AS completeness_score,
                        NULL::integer AS source_tier,
                        NULL::timestamptz AS effective_pub_at,
                        NULL::boolean AS has_amount,
                        NULL::boolean AS has_budget,
                        NULL::boolean AS has_award,
                        NULL::text AS subproject_token,
                        NULL::text AS code_norm,
                        NULL::text AS member_title,
                        NULL::integer AS lot_count,
                        NULL::text AS lot0_key,
                        NULL::text AS lot0_name,
                        NULL::numeric AS effective_amount_cny
                    UNION ALL
                    SELECT
                        'member' AS row_kind,
                        NULL::bigint AS pg_active,
                        NULL::bigint AS effective_content_dups,
                        NULL::bigint AS singleton_stage_cnt,
                        NULL::bigint AS al_total,
                        NULL::bigint AS al_active_ntc,
                        NULL::bigint AS al_orphan_cl,
                        NULL::bigint AS al_stage_active_ntc,
                        a.cluster_id,
                        a.fact_id,
                        a.source_id,
                        a.is_content_dup,
                        COALESCE(k.notice_type, a.notice_type) AS notice_type,
                        COALESCE(k.completeness_score, 0) AS completeness_score,
                        COALESCE(k.source_tier, 3) AS source_tier,
                        COALESCE(k.effective_pub_at, dv.observed_at) AS effective_pub_at,
                        COALESCE(k.has_amount, a.award_amount_cny IS NOT NULL OR a.budget_cny IS NOT NULL) AS has_amount,
                        COALESCE(k.has_budget, a.budget_cny IS NOT NULL) AS has_budget,
                        COALESCE(k.has_award, a.award_amount_cny IS NOT NULL) AS has_award,
                        k.subproject_token,
                        k.code_norm,
                        COALESCE(dv.content->'title'->>'value', c_title.title) AS member_title,
                        CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' THEN jsonb_array_length(dv.content->'lots') ELSE 0 END AS lot_count,
                        CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->>'lot_key' ELSE NULL END AS lot0_key,
                        CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->'name'->>'value' ELSE NULL END AS lot0_name,
                        COALESCE(a.award_amount_cny, a.budget_cny) AS effective_amount_cny
                    FROM active a
                    JOIN multi_clusters mc ON mc.cluster_id = a.cluster_id
                    LEFT JOIN dom_notice_canonical_keys k ON k.fact_id = a.fact_id
                    LEFT JOIN dom_proc_notices_current c_title ON c_title.fact_id = a.fact_id
                    LEFT JOIN dom_facts df ON df.id = a.fact_id
                    LEFT JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                """),
                filt_params,
            ).mappings().all()
            pg_active_count = 0
            pg_effective_content_dups = 0
            singleton_stage_cnt = 0
            total_al = 0
            al_stage_active_ntc: int | None = None
            multi_by_cluster: dict[str, list[dict]] = {}
            for sr in snap_rows:
                if sr["row_kind"] == "summary":
                    pg_active_count = int(sr["pg_active"] or 0)
                    pg_effective_content_dups = int(sr["effective_content_dups"] or 0)
                    singleton_stage_cnt = int(sr["singleton_stage_cnt"] or 0)
                    total_al = int(sr["al_total"] or 0)
                    if has_al and total_al > 0:
                        award_lines_active_notices = int(sr["al_active_ntc"] or 0)
                        award_lines_orphan_clusters = int(sr["al_orphan_cl"] or 0)
                        al_stage_active_ntc = int(sr["al_stage_active_ntc"] or 0)
                else:
                    multi_by_cluster.setdefault(sr["cluster_id"], []).append(dict(sr))
            if al_stage_active_ntc is not None:
                pg_stage_deduped_count = al_stage_active_ntc
            else:
                multi_stage_rep_cnt = 0
                for c_members in multi_by_cluster.values():
                    approved_src = frozenset(str(m["source_id"]) for m in c_members if m.get("source_id"))
                    elected = elect_cluster_representatives(c_members, approved_src)
                    multi_stage_rep_cnt += sum(
                        1 for info in (elected.get("by_fact") or {}).values() if "stage_rep" in (info.get("dedup_roles") or ())
                    )
                pg_stage_deduped_count = singleton_stage_cnt + multi_stage_rep_cnt
        else:
            if has_al:
                al_filt, al_params = _active_source_filter(excluded_sources, alias="al")
                merged_params = {**filt_params, **al_params}
                no_cl_row = conn.execute(
                    text(f"""
                        WITH active_al AS (
                            SELECT fact_id, cluster_id, is_content_dup, is_stage_active, is_project_active
                            FROM dom_award_lines al
                            WHERE {al_filt}
                        ),
                        orphan_cl AS (
                            SELECT cluster_id
                            FROM active_al
                            GROUP BY cluster_id
                            HAVING bool_or(NOT is_content_dup) AND count(*) FILTER (WHERE is_project_active) = 0
                        )
                        SELECT
                            (SELECT count(*) FROM dom_proc_notices_current c WHERE {filt_sql})::bigint AS pg_active,
                            (SELECT count(*) FROM dom_award_lines)::bigint AS al_total,
                            (SELECT count(DISTINCT fact_id) FROM active_al)::bigint AS al_active_ntc,
                            (SELECT count(*) FROM orphan_cl)::bigint AS al_orphan_cl,
                            (SELECT count(DISTINCT fact_id) FROM active_al WHERE is_stage_active)::bigint AS al_stage_active_ntc
                    """),
                    merged_params,
                ).one()
                pg_active_count = int(no_cl_row[0] or 0)
                if int(no_cl_row[1] or 0) > 0:
                    award_lines_active_notices = int(no_cl_row[2] or 0)
                    award_lines_orphan_clusters = int(no_cl_row[3] or 0)
                    pg_stage_deduped_count = int(no_cl_row[4] or 0)
                else:
                    pg_stage_deduped_count = pg_active_count
            else:
                pg_active_count = int(
                    conn.execute(
                        text(f"SELECT count(*) FROM dom_proc_notices_current c WHERE {filt_sql}"),
                        filt_params,
                    ).scalar_one()
                )
            pg_effective_content_dups = 0
            if not has_al or int(no_cl_row[1] or 0) == 0:
                pg_stage_deduped_count = pg_active_count

        if award_lines_active_notices is not None and award_lines_active_notices != pg_active_count:
            failures.append(
                f"dom_award_lines active notices ({award_lines_active_notices}) != pg_active ({pg_active_count})"
            )
        if award_lines_orphan_clusters is not None and award_lines_orphan_clusters > 0:
            failures.append(f"dom_award_lines orphan_clusters={award_lines_orphan_clusters}")
    pg_deduped_count = pg_active_count - pg_effective_content_dups

    os_active_count: int | None = None
    os_stage_rep_count: int | None = None
    gw_active_count: int | None = None
    gw_stage_deduped_count: int | None = None
    replay_conflicts: int | None = None
    historical_replay_conflicts: int | None = None
    replay_gaps: int | None = None
    replay_start: dict[str, dict[str, int]] = {}

    if replay_status_json:
        rstat = json.loads(Path(replay_status_json).read_text(encoding="utf-8"))
        gaps = rstat.get("gaps") or []
        replay_gaps = len(gaps)
        replay_conflicts = sum(1 for g in gaps if isinstance(g, dict) and g.get("outcome") == "conflict")
        raw_rs = rstat.get("replay_start")
        if isinstance(raw_rs, dict):
            replay_start = {
                str(topic): {str(p): int(off) for p, off in parts.items()}
                for topic, parts in raw_rs.items()
                if isinstance(parts, dict)
            }
        if gaps:
            failures.append(f"replay-status reported {len(gaps)} gap(s): {gaps[:3]}")

    if search_db is not None:
        with search_db.tx() as sconn:
            sconn.execute(text("SET TRANSACTION READ ONLY"))
            if not replay_start and _safe_table_exists(sconn, "public.sea_public_generation"):
                basis = sconn.execute(
                    text("""
                        SELECT basis
                        FROM sea_public_generation
                        ORDER BY (COALESCE(final_batch_digest, '') <> '') DESC,
                                 COALESCE(basis->>'as_of', '') DESC,
                                 applied_seq DESC
                        LIMIT 1
                    """)
                ).scalar_one_or_none()
                if isinstance(basis, dict) and isinstance(basis.get("replay_start"), dict):
                    replay_start = {
                        str(topic): {str(p): int(off) for p, off in parts.items()}
                        for topic, parts in basis["replay_start"].items()
                        if isinstance(parts, dict)
                    }
            if _safe_table_exists(sconn, "public.sea_public_delivery"):
                conflict_rows = sconn.execute(
                    text("SELECT topic, kafka_partition, kafka_offset FROM sea_public_delivery WHERE outcome = 'conflict'")
                ).all()
                total_conflicts = len(conflict_rows)
                if replay_start:
                    active_conflicts = sum(
                        1
                        for topic, part, offset in conflict_rows
                        if int(offset) >= int((replay_start.get(str(topic)) or {}).get(str(part), 0))
                    )
                else:
                    active_conflicts = total_conflicts
                historical_replay_conflicts = total_conflicts - active_conflicts
                replay_conflicts = max(replay_conflicts or 0, active_conflicts)
                if active_conflicts > 0:
                    failures.append(f"sea_public_delivery has {active_conflicts} conflict rows in active generation")

    if opensearch_url:
        st_os, os_body = http_json(
            "POST",
            f"{opensearch_url.rstrip('/')}/{opensearch_index}/_count",
            payload={"query": {"bool": {"filter": [{"term": {"ref.kind": "notice"}}, {"term": {"withdrawn": False}}]}}},
            ssl_context=opensearch_ssl,
        )
        if st_os != 200 or not isinstance(os_body, dict) or "count" not in os_body:
            failures.append(f"OpenSearch _count HTTP {st_os}")
        else:
            os_active_count = int(os_body["count"])
            if abs(os_active_count - pg_active_count) > max_parity_drift:
                failures.append(f"PG ({pg_active_count}) != OpenSearch ({os_active_count})")

        st_os_stage, os_stage_body = http_json(
            "POST",
            f"{opensearch_url.rstrip('/')}/{opensearch_index}/_count",
            payload={
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"ref.kind": "notice"}},
                            {"term": {"withdrawn": False}},
                            {"term": {"dedup_roles": "stage_rep"}},
                        ]
                    }
                }
            },
            ssl_context=opensearch_ssl,
        )
        if st_os_stage != 200 or not isinstance(os_stage_body, dict) or "count" not in os_stage_body:
            failures.append(f"OpenSearch stage_rep _count HTTP {st_os_stage}")
        else:
            os_stage_rep_count = int(os_stage_body["count"])
            if abs(os_stage_rep_count - pg_stage_deduped_count) > max_parity_drift:
                failures.append(f"PG stage_deduped ({pg_stage_deduped_count}) != OpenSearch stage_rep ({os_stage_rep_count})")

    cross_checked = 0
    null_total_hits = 0
    if gateway_url and bearer:
        headers = {"Authorization": f"Bearer {bearer}"}
        st_an, an_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search/analytics",
            payload={"query": {"kind": "notice"}, "top_n": 10},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_an != 200 or not isinstance(an_body, dict):
            failures.append(f"/v1/search/analytics HTTP {st_an}")
        else:
            gw_stage_deduped_count = int(an_body.get("total_notices") or 0)
            if abs(gw_stage_deduped_count - pg_stage_deduped_count) > max_parity_drift:
                failures.append(
                    f"PG stage_deduped ({pg_stage_deduped_count}) != Gateway analytics auto ({gw_stage_deduped_count})"
                )

        st_an_raw, an_raw_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search/analytics",
            payload={"query": {"kind": "notice"}, "dedup_mode": "raw", "top_n": 10},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_an_raw != 200 or not isinstance(an_raw_body, dict):
            failures.append(f"/v1/search/analytics dedup_mode=raw HTTP {st_an_raw}")
        else:
            gw_active_count = int(an_raw_body.get("total_notices") or 0)
            if abs(gw_active_count - pg_deduped_count) > max_parity_drift:
                failures.append(f"PG deduped ({pg_deduped_count}) != Gateway analytics raw ({gw_active_count})")

        # 1) Cross-surface consistency on up to cross_surface_samples hits (0 total_hits: null)
        cursor_tok: str | None = None
        sampled_hits: list[dict[str, Any]] = []
        while len(sampled_hits) < cross_surface_samples:
            req_body: dict[str, Any] = {"query": {"kind": "notice"}, "page_size": 50}
            if cursor_tok:
                req_body["cursor"] = cursor_tok
            st_s, s_body = http_json(
                "POST",
                f"{gateway_url.rstrip('/')}/v1/search",
                payload=req_body,
                headers=headers,
                ssl_context=gateway_ssl,
            )
            if st_s != 200 or not isinstance(s_body, dict):
                failures.append(f"POST /v1/search HTTP {st_s}")
                break
            # Page 2+ of collapsed project search intentionally omits uncollapsed total_hits; only require it on page 1.
            if cursor_tok is None and s_body.get("total_hits") is None:
                null_total_hits += 1
            batch_hits = s_body.get("hits") or []
            if not batch_hits:
                break
            sampled_hits.extend(batch_hits)
            cursor_tok = s_body.get("next_cursor")
            if not cursor_tok:
                break

        for hit in sampled_hits[:cross_surface_samples]:
            ref = hit.get("ref") or {}
            ntc_id = ref.get("id")
            summary = hit.get("summary") or {}
            pp_id = summary.get("project_id")
            ev_id = summary.get("primary_evidence_id") or hit.get("evidence_ref")
            cross_checked += 1
            if isinstance(pp_id, str) and pp_id.startswith("pp_"):
                st_sum, sum_body = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/objects/{pp_id}/sections/summary",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                if st_sum != 200 or not isinstance(sum_body, dict):
                    failures.append(f"GET /v1/objects/{pp_id}/sections/summary HTTP {st_sum}")
                    break
                st_lots, _ = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/objects/{pp_id}/sections/lots",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                if st_lots != 200:
                    failures.append(f"GET /v1/objects/{pp_id}/sections/lots HTTP {st_lots}")
                    break
            if isinstance(ntc_id, str) and ntc_id.startswith("ntc_"):
                st_n, n_body = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/notices/{ntc_id}",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                if st_n != 200 or not isinstance(n_body, dict) or n_body.get("notice_id") != ntc_id:
                    failures.append(f"GET /v1/notices/{ntc_id} HTTP {st_n}")
                    break
            if isinstance(ev_id, str) and ev_id.startswith("ev_"):
                st_e, e_body = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/evidence/{ev_id}",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                src = (e_body.get("source") or {}) if isinstance(e_body, dict) else {}
                if st_e != 200 or not isinstance(src.get("url"), str) or not src["url"].strip():
                    failures.append(f"GET /v1/evidence/{ev_id} HTTP {st_e} source.url={src.get('url')!r}")
                    break
        if null_total_hits > 0:
            failures.append(f"observed {null_total_hits} responses with total_hits: null")

        # 2) Cold-start contract smoke suite
        st_oa, oa_body = http_json(
            "GET",
            f"{gateway_url.rstrip('/')}/openapi.json",
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_oa != 200 or not isinstance(oa_body, dict) or "/v1/search" not in (oa_body.get("paths") or {}):
            failures.append(f"GET /openapi.json failed ({st_oa})")

        st_bool, bool_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"text": "(公安部 OR 财政部) AND 服务器"}, "page_size": 5},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_bool != 200 or not isinstance(bool_body, dict) or bool_body.get("total_hits") is None:
            failures.append(f"boolean AST search failed ({st_bool})")

        st_kw1, kw1_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"keywords_any": ["CT OR 核磁"]}, "page_size": 5},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        st_kw2, kw2_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"keywords_any": ["CT", "核磁"]}, "page_size": 5},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_kw1 != 200 or st_kw2 != 200 or (kw1_body or {}).get("total_hits") != (kw2_body or {}).get("total_hits"):
            failures.append("keywords_any ['CT OR 核磁'] diverged from ['CT', '核磁']")

        st_sme, sme_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"sme_reserved": False}, "page_size": 20},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_sme != 200 or not isinstance(sme_body, dict):
            failures.append(f"sme_reserved:false HTTP {st_sme}")
        else:
            null_sme = sum(1 for h in (sme_body.get("hits") or ()) if (h.get("summary") or {}).get("sme_reserved") is not False)
            if null_sme > 0:
                failures.append(f"sme_reserved:false leaked {null_sme} null/true hits")

        # 3) SavedSearchWatch create -> PATCH merge -> DELETE cleanup
        watch_id: str | None = None
        try:
            st_wc, wc_body = http_json(
                "POST",
                f"{gateway_url.rstrip('/')}/v1/search/watches",
                payload={"name": _WATCH_SMOKE_NAME, "query": {"regions": ["330000"], "keywords_any": ["CT"]}},
                headers=headers,
                ssl_context=gateway_ssl,
            )
            if st_wc != 201 or not isinstance(wc_body, dict) or not wc_body.get("id"):
                failures.append(f"POST /v1/search/watches failed ({st_wc})")
            else:
                watch_id = str(wc_body["id"])
                st_wp, wp_body = http_json(
                    "PATCH",
                    f"{gateway_url.rstrip('/')}/v1/search/watches/{watch_id}",
                    payload={"query": {"min_amount_cny": 100000}},
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                pq = (wp_body or {}).get("query") or {} if isinstance(wp_body, dict) else {}
                if st_wp != 200 or pq.get("regions") != ["330000"] or pq.get("keywords_any") != ["CT"] or pq.get("min_amount_cny") != 100000:
                    failures.append(f"PATCH /v1/search/watches did not preserve omitted fields: status={st_wp} query={pq}")
        finally:
            if watch_id:
                http_json(
                    "DELETE",
                    f"{gateway_url.rstrip('/')}/v1/search/watches/{watch_id}",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )

    return {
        "id": "INV-07",
        "severity": "P0" if failures else "P1",
        "status": "PASS" if not failures else "FAIL",
        "metrics": {
            "pg_active_notices": pg_active_count,
            "pg_effective_content_dups": pg_effective_content_dups,
            "pg_deduped_notices": pg_deduped_count,
            "pg_stage_deduped_notices": pg_stage_deduped_count,
            "award_lines_active_notices": award_lines_active_notices,
            "award_lines_orphan_clusters": award_lines_orphan_clusters,
            "opensearch_active_notices": os_active_count,
            "opensearch_stage_rep_notices": os_stage_rep_count,
            "gateway_active_notices": gw_active_count,
            "gateway_stage_deduped_notices": gw_stage_deduped_count,
            "replay_conflicts": replay_conflicts,
            "historical_replay_conflicts": historical_replay_conflicts,
            "replay_gaps": replay_gaps,
            "cross_surface_checked": cross_checked,
            "null_total_hits": null_total_hits,
        },
        "failures": failures,
    }


def check_inv08_regional_balance(
    dom_db,
    *,
    excluded_sources: set[str],
    max_province_award_share: float = 0.18,
    min_awards_for_share_gate: int = 20,
) -> dict[str, Any]:
    """INV-08 (P1): Max single-province share of non-content-dup awards (raw & stage-deduped) must stay <= threshold."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        has_clusters = _safe_table_exists(conn, "public.dom_project_cluster_members")
        if has_clusters:
            rows = conn.execute(
                text(f"""
                    SELECT
                        COALESCE(NULLIF(LEFT(c.region_code, 2), ''), 'unknown') AS prov,
                        count(*) AS raw_cnt,
                        count(DISTINCT COALESCE(m.cluster_id, c.project_id, c.fact_id)) AS stage_dedup_cnt
                    FROM dom_proc_notices_current c
                    LEFT JOIN dom_project_cluster_members m ON m.fact_id = c.fact_id
                    WHERE {filt_sql}
                      AND c.notice_type = 'award'
                      AND NOT COALESCE(m.is_content_dup, false)
                    GROUP BY 1
                    ORDER BY raw_cnt DESC, prov ASC
                """),
                filt_params,
            ).all()
        else:
            rows = conn.execute(
                text(f"""
                    SELECT
                        COALESCE(NULLIF(LEFT(c.region_code, 2), ''), 'unknown') AS prov,
                        count(*) AS raw_cnt,
                        count(DISTINCT COALESCE(c.project_id, c.fact_id)) AS stage_dedup_cnt
                    FROM dom_proc_notices_current c
                    WHERE {filt_sql}
                      AND c.notice_type = 'award'
                    GROUP BY 1
                    ORDER BY raw_cnt DESC, prov ASC
                """),
                filt_params,
            ).all()

    raw_total = sum(int(r[1]) for r in rows)
    dedup_total = sum(int(r[2]) for r in rows)
    top_raw_prov = str(rows[0][0]) if rows else ""
    top_raw_cnt = int(rows[0][1]) if rows else 0
    max_raw_share = round(top_raw_cnt / raw_total, 4) if raw_total > 0 else 0.0

    dedup_sorted = sorted(rows, key=lambda r: (-int(r[2]), str(r[0])))
    top_dedup_prov = str(dedup_sorted[0][0]) if dedup_sorted else ""
    top_dedup_cnt = int(dedup_sorted[0][2]) if dedup_sorted else 0
    max_dedup_share = round(top_dedup_cnt / dedup_total, 4) if dedup_total > 0 else 0.0

    gated = raw_total >= min_awards_for_share_gate
    failures: list[str] = []
    if gated and max_raw_share > max_province_award_share:
        failures.append(f"raw province {top_raw_prov} award share {max_raw_share:.4f} > {max_province_award_share:.4f}")
    if gated and max_dedup_share > max_province_award_share:
        failures.append(f"stage-dedup province {top_dedup_prov} award share {max_dedup_share:.4f} > {max_province_award_share:.4f}")

    return {
        "id": "INV-08",
        "severity": "P1",
        "status": "FAIL" if failures else "PASS",
        "metrics": {
            "raw_awards": raw_total,
            "stage_dedup_awards": dedup_total,
            "top_raw_province": top_raw_prov,
            "max_raw_province_share": max_raw_share,
            "top_stage_dedup_province": top_dedup_prov,
            "max_stage_dedup_province_share": max_dedup_share,
            "gated": gated,
        },
        "samples": {
            "top_provinces": [
                {
                    "province": str(r[0]),
                    "raw_awards": int(r[1]),
                    "raw_share": round(int(r[1]) / raw_total, 4) if raw_total else 0.0,
                    "stage_dedup_awards": int(r[2]),
                    "stage_dedup_share": round(int(r[2]) / dedup_total, 4) if dedup_total else 0.0,
                }
                for r in rows[:10]
            ],
            "failures": failures,
        },
    }


def run_invariant_gate(
    *,
    dom_dsn: str,
    evd_dsn: str,
    ent_dsn: str | None = None,
    acq_dsn: str | None = None,
    search_dsn: str | None = None,
    public_search_dsn: str | None = None,
    opensearch_url: str | None = None,
    opensearch_index: str = "mq-public-procurement-current",
    opensearch_ca: str | None = None,
    opensearch_cert: str | None = None,
    opensearch_key: str | None = None,
    gateway_url: str | None = None,
    gateway_ca: str | None = None,
    bearer_token: str | None = None,
    replay_status_json: str | Path | None = None,
    packs_dir: str | Path = "packs",
    cross_surface_samples: int = 100,
    top_n_hygiene: int = 500,
    max_null_region_ratio: float = 0.05,
    max_parity_drift: int = 0,
    max_province_award_share: float = 0.18,
    max_org_lookup_ms: float = 500.0,
    max_ent_lookup_ms: float = 200.0,
    require_clusters: bool = False,
    strict_all: bool = False,
) -> dict[str, Any]:
    """Run INV-01..INV-08 and return a structured scorecard dict."""
    dom_db = open_pg_database(dom_dsn)
    evd_db = open_pg_database(evd_dsn)
    ent_db = open_pg_database(ent_dsn) if ent_dsn else None
    acq_db = open_pg_database(acq_dsn) if acq_dsn else None
    search_db = open_pg_database(search_dsn) if search_dsn else None
    public_search_db = open_pg_database(public_search_dsn) if public_search_dsn else None
    opensearch_ssl = build_ssl_context(opensearch_ca, opensearch_cert, opensearch_key)
    gateway_ssl = build_ssl_context(gateway_ca)

    try:
        with reqctx.use(reqctx.service("mq-invariant-gate")):
            _active, staged_sources = load_source_catalog_sets(packs_dir)
            revoked_sources: set[str] = set()
            if acq_db is not None:
                with acq_db.tx() as acq_conn:
                    acq_conn.execute(text("SET TRANSACTION READ ONLY"))
                    if _safe_table_exists(acq_conn, "acq_rights.public_source_state"):
                        revoked_sources = {
                            r[0]
                            for r in acq_conn.execute(
                                text("SELECT source_id FROM acq_rights.public_source_state WHERE revoked = true")
                            ).all()
                        }
            excluded = staged_sources | revoked_sources

            results = [
                check_inv01_evidence_integrity(dom_db, evd_db),
                check_inv02_clustering_hygiene(dom_db, excluded_sources=excluded, require_clusters=require_clusters),
                check_inv03_temporal_and_regions(
                    dom_db,
                    excluded_sources=excluded,
                    max_null_region_ratio=max_null_region_ratio,
                    gateway_url=gateway_url,
                    bearer=bearer_token,
                    gateway_ssl=gateway_ssl,
                ),
                check_inv04_canon_and_org_dossiers(
                    dom_db,
                    ent_db,
                    excluded_sources=excluded,
                    top_n=top_n_hygiene,
                    gateway_url=gateway_url,
                    bearer=bearer_token,
                    opensearch_url=opensearch_url,
                    opensearch_index=opensearch_index,
                    opensearch_ssl=opensearch_ssl,
                    gateway_ssl=gateway_ssl,
                    max_org_lookup_ms=max_org_lookup_ms,
                    max_ent_lookup_ms=max_ent_lookup_ms,
                ),
                check_inv05_yield_and_classification(dom_db, excluded_sources=excluded),
                check_inv06_rights_access_and_watches(
                    packs_dir=packs_dir,
                    acq_db=acq_db,
                    search_db=search_db,
                    opensearch_url=opensearch_url,
                    opensearch_index=opensearch_index,
                    opensearch_ssl=opensearch_ssl,
                ),
                check_inv07_parity_replay_and_smoke(
                    dom_db,
                    excluded_sources=excluded,
                    max_parity_drift=max_parity_drift,
                    cross_surface_samples=cross_surface_samples,
                    replay_status_json=replay_status_json,
                    search_db=public_search_db or search_db,
                    opensearch_url=opensearch_url,
                    opensearch_index=opensearch_index,
                    gateway_url=gateway_url,
                    bearer=bearer_token,
                    opensearch_ssl=opensearch_ssl,
                    gateway_ssl=gateway_ssl,
                ),
                check_inv08_regional_balance(
                    dom_db,
                    excluded_sources=excluded,
                    max_province_award_share=max_province_award_share,
                ),
            ]
    finally:
        for d in (dom_db, evd_db, ent_db, acq_db, search_db, public_search_db):
            if d is not None:
                d.close()

    failed = [r["id"] for r in results if r["status"] == "FAIL"]
    skipped = [r["id"] for r in results if r["status"] == "SKIP"]
    if strict_all and (not opensearch_url or not gateway_url or not bearer_token or skipped):
        verdict = "FAIL"
    elif failed:
        verdict = "FAIL"
    else:
        verdict = "PASS"

    return {
        "verdict": verdict,
        "peak_rss_mb": peak_rss_mb(),
        "failed_invariants": failed,
        "skipped_invariants": skipped,
        "invariants": results,
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# MiaoQia Corpus Invariant Gate Report — `{report['verdict']}`",
        "",
        f"- **Peak RSS**: `{report['peak_rss_mb']} MiB`",
        f"- **Failed Invariants**: `{report['failed_invariants'] or 'none'}`",
        f"- **Skipped Invariants**: `{report['skipped_invariants'] or 'none'}`",
        "",
        "| ID | Severity | Status | Key Metrics |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for inv in report["invariants"]:
        metrics_str = ", ".join(f"{k}={v}" for k, v in list((inv.get("metrics") or {}).items())[:6])
        lines.append(f"| `{inv['id']}` | {inv['severity']} | **{inv['status']}** | {metrics_str} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    import os

    ap = argparse.ArgumentParser(prog="mq-invariant-gate", description=__doc__)
    ap.add_argument("--dom-dsn", default=os.environ.get("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN"))
    ap.add_argument("--evd-dsn", default=os.environ.get("MIAOQIA_EVIDENCE_DB_DSN"))
    ap.add_argument("--ent-dsn", default=os.environ.get("MIAOQIA_ENTITY_GRAPH_DB_DSN"))
    ap.add_argument("--acq-dsn", default=os.environ.get("MIAOQIA_ACQUISITION_DB_DSN"))
    ap.add_argument("--search-dsn", default=os.environ.get("MIAOQIA_SEARCH_DB_DSN"))
    ap.add_argument("--public-search-dsn", default=os.environ.get("MIAOQIA_PUBLIC_SEARCH_DB_DSN"))
    ap.add_argument("--opensearch-url", default=os.environ.get("MIAOQIA_OPENSEARCH_URL"))
    ap.add_argument("--opensearch-index", default="mq-public-procurement-current")
    ap.add_argument("--opensearch-ca", default=os.environ.get("MIAOQIA_PUBLIC_SEARCH_OPENSEARCH_TLS_CA"))
    ap.add_argument("--opensearch-cert", default=os.environ.get("MIAOQIA_PUBLIC_SEARCH_OPENSEARCH_TLS_CERT"))
    ap.add_argument("--opensearch-key", default=os.environ.get("MIAOQIA_PUBLIC_SEARCH_OPENSEARCH_TLS_KEY"))
    ap.add_argument("--gateway-url", default=os.environ.get("MIAOQIA_GATEWAY_URL"))
    ap.add_argument("--gateway-ca")
    ap.add_argument("--bearer-token")
    ap.add_argument("--bearer-file")
    ap.add_argument("--replay-status-json", type=Path)
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", "packs"))
    ap.add_argument("--cross-surface-samples", type=int, default=100)
    ap.add_argument("--top-n-hygiene", type=int, default=500)
    ap.add_argument("--max-null-region-ratio", type=float, default=0.05)
    ap.add_argument("--max-parity-drift", type=int, default=0)
    ap.add_argument("--max-province-award-share", type=float, default=0.18)
    ap.add_argument("--max-org-lookup-ms", type=float, default=500.0)
    ap.add_argument("--max-ent-lookup-ms", type=float, default=200.0)
    ap.add_argument("--require-clusters", action="store_true")
    ap.add_argument("--strict-all", action="store_true")
    ap.add_argument("--json-out", type=Path)
    ap.add_argument("--markdown-out", type=Path)
    args = ap.parse_args(argv)

    if not args.dom_dsn or not args.evd_dsn:
        print("--dom-dsn and --evd-dsn (or env vars) are required", file=sys.stderr)
        return 2

    bearer = resolve_bearer(args.bearer_token, args.bearer_file)
    try:
        report = run_invariant_gate(
            dom_dsn=args.dom_dsn,
            evd_dsn=args.evd_dsn,
            ent_dsn=args.ent_dsn,
            acq_dsn=args.acq_dsn,
            search_dsn=args.search_dsn,
            public_search_dsn=args.public_search_dsn,
            opensearch_url=args.opensearch_url,
            opensearch_index=args.opensearch_index,
            opensearch_ca=args.opensearch_ca,
            opensearch_cert=args.opensearch_cert,
            opensearch_key=args.opensearch_key,
            gateway_url=args.gateway_url,
            gateway_ca=args.gateway_ca,
            bearer_token=bearer,
            replay_status_json=args.replay_status_json,
            packs_dir=args.packs,
            cross_surface_samples=args.cross_surface_samples,
            top_n_hygiene=args.top_n_hygiene,
            max_null_region_ratio=args.max_null_region_ratio,
            max_parity_drift=args.max_parity_drift,
            max_province_award_share=args.max_province_award_share,
            max_org_lookup_ms=args.max_org_lookup_ms,
            max_ent_lookup_ms=args.max_ent_lookup_ms,
            require_clusters=args.require_clusters,
            strict_all=args.strict_all,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"mq-invariant-gate failed: {exc}", file=sys.stderr)
        return 2

    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    if args.markdown_out:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(render_markdown(report), encoding="utf-8")
    print(rendered)
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
