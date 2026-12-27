"""Shared atomic daily token budget reservation ledger for async LLM cleaning & micro-arbitration.

Backed by PostgreSQL table ``evd_cleaning_budget_reservations`` under an advisory
transaction lock so concurrent workers and cron runs cannot stampede past the daily cap.
"""
from __future__ import annotations

import uuid

from sqlalchemy import Connection, text

DEFAULT_ESTIMATED_TOKENS_PER_CALL = 2500
DEFAULT_LEASE_TTL_SECONDS = 300


def daily_tokens_used(conn: Connection) -> int:
    val = conn.execute(
        text("""
            SELECT coalesce(sum(prompt_tokens + GREATEST(completion_tokens, reasoning_tokens)), 0)
            FROM evd_cleaning_runs
            WHERE cleaned_at >= date_trunc('day', now())
        """)
    ).scalar_one()
    ovl_val = conn.execute(
        text("""
            SELECT coalesce(sum(input_tokens + GREATEST(output_tokens, reasoning_tokens)), 0)
            FROM evd_enrichment_overlays
            WHERE created_at >= date_trunc('day', now())
        """)
    ).scalar_one()
    return int(val) + int(ovl_val)


def reserve_daily_budget(
    conn: Connection,
    *,
    daily_token_budget: int,
    snapshot_id: str,
    cleaner_version: str,
    owner_id: str = "overlay-v3",
    estimated_tokens: int = DEFAULT_ESTIMATED_TOKENS_PER_CALL,
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    allow_partial: bool = False,
) -> tuple[str | None, int]:
    """Atomically reserve tokens for today's daily_token_budget under PG advisory xact lock."""
    conn.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "  hashtext('evd:daily-budget'),"
            "  (CURRENT_DATE - DATE '2000-01-01')::integer"
            ")"
        )
    )
    conn.execute(
        text("""
            UPDATE evd_cleaning_budget_reservations
            SET status = 'released', settled_at = now()
            WHERE budget_day = CURRENT_DATE
              AND status = 'reserved'
              AND expires_at <= now()
        """)
    )
    used = daily_tokens_used(conn)
    inflight = int(
        conn.execute(
            text("""
                SELECT coalesce(sum(reserved_tokens), 0)
                FROM evd_cleaning_budget_reservations
                WHERE budget_day = CURRENT_DATE
                  AND status = 'reserved'
                  AND expires_at > now()
            """)
        ).scalar_one()
    )
    need = max(1, int(estimated_tokens))
    remaining = int(daily_token_budget) - (used + inflight)
    if remaining <= 0:
        return None, 0
    if remaining < need:
        settled_today = int(
            conn.execute(
                text("""
                    SELECT count(*)
                    FROM evd_cleaning_budget_reservations
                    WHERE budget_day = CURRENT_DATE
                      AND status = 'settled'
                """)
            ).scalar_one()
        )
        if not (allow_partial and inflight == 0 and settled_today == 0):
            return None, 0
        reserve_amt = remaining
    else:
        reserve_amt = need
    reservation_id = f"bdg_{uuid.uuid4().hex[:26]}"
    conn.execute(
        text("""
            INSERT INTO evd_cleaning_budget_reservations (
                reservation_id, budget_day, snapshot_id, cleaner_version, owner_id,
                reserved_tokens, status, expires_at
            )
            VALUES (
                :rid, CURRENT_DATE, :sid, :ver, :owner,
                :amt, 'reserved', now() + make_interval(secs => :ttl)
            )
        """),
        {
            "rid": reservation_id,
            "sid": snapshot_id,
            "ver": cleaner_version,
            "owner": owner_id,
            "amt": reserve_amt,
            "ttl": max(30, int(ttl_seconds)),
        },
    )
    return reservation_id, reserve_amt


def settle_daily_budget(conn: Connection, reservation_id: str | None, *, actual_tokens: int) -> None:
    if not reservation_id:
        return
    conn.execute(
        text("""
            UPDATE evd_cleaning_budget_reservations
            SET status = 'settled',
                actual_tokens = :actual,
                settled_at = now()
            WHERE reservation_id = :rid
              AND status = 'reserved'
        """),
        {"rid": reservation_id, "actual": max(0, int(actual_tokens))},
    )


def release_daily_budget(conn: Connection, reservation_id: str | None) -> None:
    if not reservation_id:
        return
    conn.execute(
        text("""
            UPDATE evd_cleaning_budget_reservations
            SET status = 'released',
                settled_at = now()
            WHERE reservation_id = :rid
              AND status = 'reserved'
        """),
        {"rid": reservation_id},
    )


# Underscore aliases for internal compatibility with cleaning.py callers/tests.
_daily_tokens_used = daily_tokens_used
_reserve_daily_budget = reserve_daily_budget
_settle_daily_budget = settle_daily_budget
_release_daily_budget = release_daily_budget
