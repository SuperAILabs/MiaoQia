"""Atomic current-state upsert and typed queries on dom_proc_notices_current."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import Connection, text

from ..domain.lifecycle import stage_from_notice_type
from ..domain.notice_projection import extract_notice_current
from ..domain.project_ledger_reducer import PROJECTION_RULE_VER


def upsert_proc_notice_current(
    conn: Connection,
    fact: dict,
    *,
    source_id: str,
    source_key: str | None = None,
    portal_published_on: object = None,
    first_observed_at: datetime | None = None,
    force: bool = False,
) -> None:
    """Atomically upsert the typed current-state projection for an INF-PROC tendering.notice."""
    fact_in = {**fact, "source_key": source_key} if (source_key and "source_key" not in fact) else fact
    projected = extract_notice_current(
        fact_in,
        source_id=source_id,
        portal_published_on=portal_published_on,
        first_observed_at=first_observed_at,
    )
    projected["notice_stage"] = stage_from_notice_type(
        projected.get("notice_type"),
        title=projected.get("title") or "",
    )
    projected["projection_rule_ver"] = PROJECTION_RULE_VER
    op = "<=" if force else "<"
    conn.execute(
        text(f"""
            INSERT INTO dom_proc_notices_current (
                fact_id, current_version, source_id, notice_type, notice_stage, projection_rule_ver, trading_system, method,
                procurement_category, title, project_code, project_id, project_stage, buyer_name, buyer_uscc,
                winner_names, winner_usccs, categories, brands, region_code, budget_cny, award_amount_cny,
                candidate_rank1_amount_cny, published_at, published_at_source, published_at_estimated,
                first_observed_at, bid_submission_at, observed_at, recorded_at
            ) VALUES (
                :fact_id, :current_version, :source_id, :notice_type, :notice_stage, :projection_rule_ver, :trading_system, :method,
                :procurement_category, :title, :project_code, :project_id, :project_stage, :buyer_name, :buyer_uscc,
                :winner_names, :winner_usccs, :categories, :brands, :region_code, :budget_cny, :award_amount_cny,
                :candidate_rank1_amount_cny, :published_at, :published_at_source, :published_at_estimated,
                :first_observed_at, :bid_submission_at, :observed_at, :recorded_at
            )
            ON CONFLICT (fact_id) DO UPDATE SET
                current_version      = EXCLUDED.current_version,
                source_id            = EXCLUDED.source_id,
                notice_type          = EXCLUDED.notice_type,
                notice_stage         = EXCLUDED.notice_stage,
                projection_rule_ver  = EXCLUDED.projection_rule_ver,
                trading_system       = EXCLUDED.trading_system,
                method               = EXCLUDED.method,
                procurement_category = EXCLUDED.procurement_category,
                title                = EXCLUDED.title,
                project_code         = EXCLUDED.project_code,
                project_id           = COALESCE(EXCLUDED.project_id, dom_proc_notices_current.project_id),
                project_stage        = CASE
                    WHEN COALESCE(EXCLUDED.project_id, dom_proc_notices_current.project_id) IS NULL
                    THEN EXCLUDED.project_stage
                    ELSE COALESCE(dom_proc_notices_current.project_stage, EXCLUDED.project_stage)
                END,
                buyer_name           = EXCLUDED.buyer_name,
                buyer_uscc           = EXCLUDED.buyer_uscc,
                winner_names         = EXCLUDED.winner_names,
                winner_usccs         = EXCLUDED.winner_usccs,
                categories           = CASE
                    WHEN cardinality(EXCLUDED.categories) > 0 OR :clear_empty_categories THEN EXCLUDED.categories
                    ELSE dom_proc_notices_current.categories
                END,
                brands               = EXCLUDED.brands,
                region_code          = CASE
                    WHEN COALESCE(EXCLUDED.project_id, dom_proc_notices_current.project_id) IS NOT NULL
                         AND dom_proc_notices_current.region_code IS NOT NULL
                         AND char_length(dom_proc_notices_current.region_code) = 6
                         AND right(dom_proc_notices_current.region_code, 4) <> '0000'
                         AND EXCLUDED.region_code IS NOT NULL
                         AND char_length(EXCLUDED.region_code) = 6
                         AND right(EXCLUDED.region_code, 4) = '0000'
                         AND EXCLUDED.region_code NOT IN ('000000', '100000')
                         AND left(EXCLUDED.region_code, 2) = left(dom_proc_notices_current.region_code, 2)
                    THEN dom_proc_notices_current.region_code
                    ELSE EXCLUDED.region_code
                END,
                budget_cny           = EXCLUDED.budget_cny,
                award_amount_cny     = EXCLUDED.award_amount_cny,
                candidate_rank1_amount_cny = EXCLUDED.candidate_rank1_amount_cny,
                first_observed_at    = LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at),
                published_at_source  = CASE
                    WHEN EXCLUDED.published_at_source IN ('notice_body', 'portal_list')
                         AND EXCLUDED.published_at >= '2010-01-01T00:00:00Z'::timestamptz
                         AND EXCLUDED.published_at <= COALESCE(EXCLUDED.observed_at, LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)) + interval '24 hours'
                         AND (
                             EXCLUDED.published_at_source <> 'notice_body'
                             OR (EXCLUDED.published_at AT TIME ZONE 'Asia/Shanghai')::date <= (COALESCE(EXCLUDED.observed_at, LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)) AT TIME ZONE 'Asia/Shanghai')::date
                         )
                    THEN EXCLUDED.published_at_source
                    WHEN dom_proc_notices_current.published_at_source = 'portal_list'
                         AND dom_proc_notices_current.published_at IS NOT NULL
                         AND dom_proc_notices_current.published_at >= '2010-01-01T00:00:00Z'::timestamptz
                         AND dom_proc_notices_current.published_at <= COALESCE(EXCLUDED.observed_at, LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)) + interval '24 hours'
                    THEN 'portal_list'
                    ELSE 'observed_fallback'
                END,
                published_at_estimated = CASE
                    WHEN EXCLUDED.published_at_source IN ('notice_body', 'portal_list')
                         AND EXCLUDED.published_at >= '2010-01-01T00:00:00Z'::timestamptz
                         AND EXCLUDED.published_at <= COALESCE(EXCLUDED.observed_at, LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)) + interval '24 hours'
                         AND (
                             EXCLUDED.published_at_source <> 'notice_body'
                             OR (EXCLUDED.published_at AT TIME ZONE 'Asia/Shanghai')::date <= (COALESCE(EXCLUDED.observed_at, LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)) AT TIME ZONE 'Asia/Shanghai')::date
                         )
                    THEN false
                    WHEN dom_proc_notices_current.published_at_source = 'portal_list'
                         AND dom_proc_notices_current.published_at IS NOT NULL
                         AND dom_proc_notices_current.published_at >= '2010-01-01T00:00:00Z'::timestamptz
                         AND dom_proc_notices_current.published_at <= COALESCE(EXCLUDED.observed_at, LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)) + interval '24 hours'
                    THEN false
                    ELSE true
                END,
                published_at         = CASE
                    WHEN EXCLUDED.published_at_source IN ('notice_body', 'portal_list')
                         AND EXCLUDED.published_at >= '2010-01-01T00:00:00Z'::timestamptz
                         AND EXCLUDED.published_at <= COALESCE(EXCLUDED.observed_at, LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)) + interval '24 hours'
                         AND (
                             EXCLUDED.published_at_source <> 'notice_body'
                             OR (EXCLUDED.published_at AT TIME ZONE 'Asia/Shanghai')::date <= (COALESCE(EXCLUDED.observed_at, LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)) AT TIME ZONE 'Asia/Shanghai')::date
                         )
                    THEN EXCLUDED.published_at
                    WHEN dom_proc_notices_current.published_at_source = 'portal_list'
                         AND dom_proc_notices_current.published_at IS NOT NULL
                         AND dom_proc_notices_current.published_at >= '2010-01-01T00:00:00Z'::timestamptz
                         AND dom_proc_notices_current.published_at <= COALESCE(EXCLUDED.observed_at, LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)) + interval '24 hours'
                    THEN dom_proc_notices_current.published_at
                    ELSE LEAST(dom_proc_notices_current.first_observed_at, EXCLUDED.first_observed_at)
                END,
                bid_submission_at    = EXCLUDED.bid_submission_at,
                observed_at          = EXCLUDED.observed_at,
                recorded_at          = EXCLUDED.recorded_at
            WHERE dom_proc_notices_current.current_version {op} EXCLUDED.current_version
        """),
        {**projected, "clear_empty_categories": bool(force)},
    )


def list_current_notices(
    conn: Connection,
    *,
    notice_type: str | None = None,
    region_code: str | None = None,
    winner_name: str | None = None,
    winner_uscc: str | None = None,
    buyer_name: str | None = None,
    category: str | None = None,
    since: datetime | None = None,
    limit: int = 50,
) -> list[dict]:
    """Query structured current procurement notices via indexed columns."""
    if limit < 1 or limit > 500:
        raise ValueError("limit must be in 1..500")
    clauses = ["1 = 1"]
    params: dict[str, object] = {"lim": limit}
    if notice_type:
        clauses.append("notice_type = :notice_type")
        params["notice_type"] = notice_type
    if region_code:
        clauses.append("region_code = :region_code")
        params["region_code"] = region_code
    if winner_name:
        clauses.append("winner_names @> ARRAY[CAST(:winner_name AS text)]")
        params["winner_name"] = winner_name
    if winner_uscc:
        clauses.append("winner_usccs @> ARRAY[CAST(:winner_uscc AS text)]")
        params["winner_uscc"] = winner_uscc
    if buyer_name:
        clauses.append("buyer_name = :buyer_name AND octet_length(buyer_name) <= 1024")
        params["buyer_name"] = buyer_name
    if category:
        clauses.append("categories @> ARRAY[CAST(:category AS text)]")
        params["category"] = category
    if since is not None:
        clauses.append("observed_at >= :since")
        params["since"] = since

    sql = f"""
        SELECT fact_id, current_version, source_id, notice_type, title, project_code,
               buyer_name, buyer_uscc, winner_names, winner_usccs, categories,
               region_code, budget_cny, award_amount_cny, published_at, bid_submission_at,
               observed_at, recorded_at
        FROM dom_proc_notices_current
        WHERE {' AND '.join(clauses)}
        ORDER BY observed_at DESC, fact_id DESC
        LIMIT :lim
    """
    return [dict(row._mapping) for row in conn.execute(text(sql), params).all()]


def winner_award_summary(
    conn: Connection,
    *,
    winner_name: str | None = None,
    winner_uscc: str | None = None,
    since: datetime | None = None,
) -> dict:
    """Aggregate public award history for a winner from typed current-state rows.

    Separates known CNY totals from awards lacking a CNY amount so missing values
    are never silently treated as zero.
    """
    if not winner_name and not winner_uscc:
        raise ValueError("winner_name or winner_uscc is required")
    clauses = ["notice_type = 'award'"]
    params: dict[str, object] = {}
    if winner_uscc:
        clauses.append("winner_usccs @> ARRAY[CAST(:winner_uscc AS text)]")
        params["winner_uscc"] = winner_uscc
    else:
        clauses.append("winner_names @> ARRAY[CAST(:winner_name AS text)]")
        params["winner_name"] = winner_name
    if since is not None:
        clauses.append("observed_at >= :since")
        params["since"] = since

    row = conn.execute(
        text(f"""
            SELECT
                count(*)::int AS award_count,
                count(DISTINCT buyer_name)::int AS distinct_buyer_count,
                count(award_amount_cny)::int AS known_cny_amount_count,
                (count(*) - count(award_amount_cny))::int AS unknown_amount_count,
                COALESCE(SUM(award_amount_cny), 0) AS known_cny_amount_sum,
                MIN(observed_at) AS first_observed_at,
                MAX(observed_at) AS last_observed_at
            FROM dom_proc_notices_current
            WHERE {' AND '.join(clauses)}
        """),
        params,
    ).one()
    return {
        "award_count": row.award_count,
        "distinct_buyer_count": row.distinct_buyer_count,
        "known_cny_amount_count": row.known_cny_amount_count,
        "unknown_amount_count": row.unknown_amount_count,
        "known_cny_amount_sum": Decimal(row.known_cny_amount_sum),
        "first_observed_at": row.first_observed_at,
        "last_observed_at": row.last_observed_at,
    }
