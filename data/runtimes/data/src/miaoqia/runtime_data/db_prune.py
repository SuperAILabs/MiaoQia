"""Formal PostgreSQL bloat pruning & VACUUM ANALYZE CLI (`mq-db-prune`).

Safely prunes old processed `kernel_outbox`, `kernel_inbox`, `sea_public_delivery`,
`sea_public_event`, and `evd_cleaning_runs` rows across subsystem DBs in bounded
batches, enforcing fail-closed watermarks and tombstone/dedup preservation before
optional VACUUM (ANALYZE).
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import os
import sys
from typing import Any

import psycopg
from psycopg import sql

from miaoqia.kernel.objectstore import ObjectStore, S3ObjectStore, open_object_store

from .heavy_disk_lock import acquire_heavy_disk_lock, is_heavy_disk_lock_held


_DEFAULT_RETENTION_HOURS = 168
_DEFAULT_PUBLIC_INBOX_RETENTION_HOURS = 1080
_DEFAULT_TENANT_INBOX_RETENTION_HOURS = 336
_DEFAULT_BATCH_ATTEMPTS_RETENTION_HOURS = 336
_DEFAULT_RETAIN_GENERATIONS = 2
_DEFAULT_BATCH_SIZE = 10_000
_DEFAULT_MAX_BATCHES = 500
_SEA_PUBLIC_PROJECTION_LOCK_ID = 714423091892431

_PUBLIC_DOMAIN_DBS = frozenset({"acq", "evd", "dom", "ent", "sea_public"})
_TENANT_PLATFORM_DBS = frozenset({"sea", "det", "gwy"})

_DB_DSN_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "acq": ("MIAOQIA_ACQ_OWNER_DB_DSN", "MIAOQIA_ACQUISITION_DB_DSN"),
    "evd": ("MIAOQIA_EVD_OWNER_DB_DSN", "MIAOQIA_EVIDENCE_DB_DSN"),
    "dom": ("MIAOQIA_DOM_OWNER_DB_DSN", "MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN"),
    "ent": ("MIAOQIA_ENT_OWNER_DB_DSN", "MIAOQIA_ENTITY_GRAPH_DB_DSN"),
    "sea_public": ("MIAOQIA_SEA_PUBLIC_OWNER_DB_DSN", "MIAOQIA_PUBLIC_SEARCH_DB_DSN", "MIAOQIA_SEARCH_PUBLIC_DB_DSN"),
    "sea": ("MIAOQIA_SEA_OWNER_DB_DSN", "MIAOQIA_SEARCH_DB_DSN"),
    "det": ("MIAOQIA_DET_OWNER_DB_DSN", "MIAOQIA_DETECTION_DB_DSN"),
    "gwy": ("MIAOQIA_GWY_OWNER_DB_DSN", "MIAOQIA_GATEWAY_DB_DSN"),
}


@dataclass(frozen=True)
class SeaPublicWatermarks:
    ok: bool
    skipped_reason: str | None
    retained_generations: tuple[str, ...]
    in_progress_generations: tuple[str, ...]
    safe_applied_seq: int
    min_replay_start: dict[tuple[str, int], int]


def _advisory_lock_key(label: str) -> int:
    if label == "sea_public":
        return _SEA_PUBLIC_PROJECTION_LOCK_ID
    digest = hashlib.sha256(f"mq-db-prune:{label}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _vacuum_analyze(dsn: str, table_name: str) -> str:
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("VACUUM (ANALYZE) public.{}").format(sql.Identifier(table_name)))
    return "ok"


def _prune_kernel_outbox(
    conn: psycopg.Connection,
    *,
    retention_hours: int,
    batch_size: int,
    max_batches: int,
    execute: bool,
) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*)::bigint
            FROM public.kernel_outbox
            WHERE published_at IS NOT NULL
              AND published_at < now() - make_interval(hours => %s)
            """,
            (retention_hours,),
        )
        eligible = int(cur.fetchone()[0] or 0)
    conn.rollback()
    if not execute or eligible == 0:
        return {"present": True, "eligible": eligible, "deleted": 0}

    deleted = 0
    for _ in range(max_batches):
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM public.kernel_outbox
                WHERE seq IN (
                    SELECT seq
                    FROM public.kernel_outbox
                    WHERE published_at IS NOT NULL
                      AND published_at < now() - make_interval(hours => %s)
                    ORDER BY seq
                    LIMIT %s
                )
                """,
                (retention_hours, batch_size),
            )
            n = int(cur.rowcount or 0)
        conn.commit()
        deleted += n
        if n < batch_size:
            break
    return {"present": True, "eligible": eligible, "deleted": deleted}


def _prune_kernel_inbox(
    conn: psycopg.Connection,
    *,
    inbox_retention_hours: int,
    batch_size: int,
    max_batches: int,
    execute: bool,
) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*)::bigint
            FROM public.kernel_inbox
            WHERE processed_at < now() - make_interval(hours => %s)
            """,
            (inbox_retention_hours,),
        )
        eligible = int(cur.fetchone()[0] or 0)
    conn.rollback()
    if not execute or eligible == 0:
        return {"present": True, "eligible": eligible, "deleted": 0}

    deleted = 0
    for _ in range(max_batches):
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM public.kernel_inbox
                WHERE ctid IN (
                    SELECT ctid
                    FROM public.kernel_inbox
                    WHERE processed_at < now() - make_interval(hours => %s)
                    LIMIT %s
                )
                """,
                (inbox_retention_hours, batch_size),
            )
            n = int(cur.rowcount or 0)
        conn.commit()
        deleted += n
        if n < batch_size:
            break
    return {"present": True, "eligible": eligible, "deleted": deleted}


def _compute_sea_public_watermarks(
    cur: psycopg.Cursor,
    *,
    retain_generations: int,
) -> SeaPublicWatermarks:
    """Fail-closed computation of sea_public_generation watermarks for delivery/event pruning."""
    cur.execute(
        """
        SELECT name, basis, COALESCE(final_batch_digest, '') AS digest,
               applied_seq, COALESCE(basis->>'as_of', '') AS as_of
        FROM public.sea_public_generation
        ORDER BY (COALESCE(final_batch_digest, '') <> '') DESC,
                 COALESCE(basis->>'as_of', '') DESC,
                 applied_seq DESC,
                 name DESC
        """
    )
    rows = cur.fetchall()
    sealed = [r for r in rows if str(r[2])]
    if not sealed:
        return SeaPublicWatermarks(
            ok=False,
            skipped_reason="no_sealed_generation",
            retained_generations=(),
            in_progress_generations=(),
            safe_applied_seq=0,
            min_replay_start={},
        )

    retained = sealed[: max(retain_generations, 1)]
    # Protect all unsealed in_progress generations unconditionally regardless of as_of ordering.
    in_progress = [r for r in rows if not str(r[2])]
    protected = retained + in_progress

    min_replay_start: dict[tuple[str, int], int] = {}
    safe_seq: int | None = None
    for name, basis, _digest, app_seq, _as_of in protected:
        app_seq_i = int(app_seq or 0)
        if app_seq_i <= 0:
            return SeaPublicWatermarks(
                ok=False,
                skipped_reason=f"generation_unapplied_seq:{name}",
                retained_generations=tuple(str(r[0]) for r in retained),
                in_progress_generations=tuple(str(r[0]) for r in in_progress),
                safe_applied_seq=0,
                min_replay_start={},
            )
        safe_seq = app_seq_i if safe_seq is None else min(safe_seq, app_seq_i)
        rs = basis.get("replay_start") if isinstance(basis, dict) else None
        if not isinstance(rs, dict) or not rs:
            return SeaPublicWatermarks(
                ok=False,
                skipped_reason=f"generation_missing_replay_start:{name}",
                retained_generations=tuple(str(r[0]) for r in retained),
                in_progress_generations=tuple(str(r[0]) for r in in_progress),
                safe_applied_seq=0,
                min_replay_start={},
            )
        has_partition = False
        for topic, parts in rs.items():
            if not isinstance(parts, dict):
                continue
            for part_str, off_val in parts.items():
                try:
                    part_i = int(part_str)
                    off_i = int(off_val)
                except (TypeError, ValueError):
                    continue
                if off_i < 0:
                    continue
                has_partition = True
                key = (str(topic), part_i)
                prev_off = min_replay_start.get(key)
                min_replay_start[key] = off_i if prev_off is None else min(prev_off, off_i)
        if not has_partition:
            return SeaPublicWatermarks(
                ok=False,
                skipped_reason=f"generation_empty_replay_start:{name}",
                retained_generations=tuple(str(r[0]) for r in retained),
                in_progress_generations=tuple(str(r[0]) for r in in_progress),
                safe_applied_seq=0,
                min_replay_start={},
            )

    if safe_seq is None or not min_replay_start:
        return SeaPublicWatermarks(
            ok=False,
            skipped_reason="empty_watermarks",
            retained_generations=tuple(str(r[0]) for r in retained),
            in_progress_generations=tuple(str(r[0]) for r in in_progress),
            safe_applied_seq=0,
            min_replay_start={},
        )
    return SeaPublicWatermarks(
        ok=True,
        skipped_reason=None,
        retained_generations=tuple(str(r[0]) for r in retained),
        in_progress_generations=tuple(str(r[0]) for r in in_progress),
        safe_applied_seq=safe_seq,
        min_replay_start=min_replay_start,
    )


def _gc_abandoned_sea_public_generations(
    conn: psycopg.Connection,
    *,
    execute: bool,
) -> dict[str, Any]:
    """Delete historical unsealed applied_seq=0 generations strictly older than latest sealed generation."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT MAX(COALESCE(basis->>'as_of', ''))
            FROM public.sea_public_generation
            WHERE COALESCE(final_batch_digest, '') <> ''
            """
        )
        latest_sealed_as_of = str(cur.fetchone()[0] or "").strip()
    conn.rollback()
    if not latest_sealed_as_of:
        return {
            "eligible": 0,
            "deleted": 0,
            "skipped_reason": "no_sealed_generation",
            "generations": [],
        }

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT name
            FROM public.sea_public_generation
            WHERE COALESCE(final_batch_digest, '') = ''
              AND COALESCE(applied_seq, 0) = 0
              AND COALESCE(basis->>'as_of', '') <> ''
              AND COALESCE(basis->>'as_of', '') < %s
            ORDER BY COALESCE(basis->>'as_of', ''), name
            """,
            (latest_sealed_as_of,),
        )
        candidates = [str(r[0]) for r in cur.fetchall()]
    conn.rollback()
    if not execute or not candidates:
        return {
            "eligible": len(candidates),
            "deleted": 0,
            "latest_sealed_as_of": latest_sealed_as_of,
            "generations": candidates,
        }

    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM public.sea_public_generation
            WHERE name = ANY(%s)
              AND COALESCE(final_batch_digest, '') = ''
              AND COALESCE(applied_seq, 0) = 0
              AND COALESCE(basis->>'as_of', '') <> ''
              AND COALESCE(basis->>'as_of', '') < %s
            """,
            (candidates, latest_sealed_as_of),
        )
        deleted = int(cur.rowcount or 0)
    conn.commit()
    return {
        "eligible": len(candidates),
        "deleted": deleted,
        "latest_sealed_as_of": latest_sealed_as_of,
        "generations": candidates,
    }


def _prune_sea_public(
    conn: psycopg.Connection,
    *,
    retention_hours: int,
    retain_generations: int,
    batch_size: int,
    max_batches: int,
    execute: bool,
    heavy_disk_lock_path: str | Path | None = None,
    heavy_disk_lock_owned: bool = False,
) -> dict[str, dict[str, Any]]:
    if not heavy_disk_lock_owned:
        heavy_held, heavy_holder = is_heavy_disk_lock_held(lock_path=heavy_disk_lock_path)
        if heavy_held:
            meta = {
                "present": True,
                "eligible": 0,
                "deleted": 0,
                "skipped_reason": "heavy_disk_lock_held",
                "heavy_disk_holder": heavy_holder,
            }
            return {"sea_public_delivery": dict(meta), "sea_public_event": dict(meta)}
    with conn.cursor() as cur:
        wm = _compute_sea_public_watermarks(cur, retain_generations=retain_generations)
    conn.rollback()

    if not wm.ok:
        meta = {
            "present": True,
            "eligible": 0,
            "deleted": 0,
            "skipped_reason": wm.skipped_reason,
            "retained_generations": list(wm.retained_generations),
            "in_progress_generations": list(wm.in_progress_generations),
        }
        return {"sea_public_delivery": dict(meta), "sea_public_event": dict(meta)}

    # Build exact parameterized predicate for offsets strictly below min_replay_start per (topic, partition)
    range_clauses: list[str] = []
    range_params: list[Any] = []
    for (topic, part_i), min_off in sorted(wm.min_replay_start.items()):
        range_clauses.append("(topic = %s AND kafka_partition = %s AND kafka_offset < %s)")
        range_params.extend([topic, part_i, min_off])
    range_sql = "(" + " OR ".join(range_clauses) + ")"

    def _delivery_prune_where(alias: str) -> str:
        scoped_range = (
            range_sql.replace("topic", f"{alias}.topic")
            .replace("kafka_partition", f"{alias}.kafka_partition")
            .replace("kafka_offset", f"{alias}.kafka_offset")
        )
        # Never strip delivery proof rows from sea_public_event rows retained inside retention_hours;
        # otherwise fast-skip (canSkipPublicEvent) cannot skip those events on future OS rebuilds.
        return (
            f"{scoped_range}\n"
            f"  AND (\n"
            f"      {alias}.journal_seq IS NULL\n"
            f"      OR (\n"
            f"          {alias}.journal_seq < %s\n"
            f"          AND NOT EXISTS (\n"
            f"              SELECT 1 FROM public.sea_public_event e\n"
            f"              WHERE e.seq = {alias}.journal_seq\n"
            f"                AND (e.envelope->>'time')::timestamptz >= now() - make_interval(hours => %s)\n"
            f"          )\n"
            f"      )\n"
            f"  )"
        )

    del_params = [*range_params, wm.safe_applied_seq, retention_hours]

    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT count(*)::bigint
            FROM public.sea_public_delivery d
            WHERE {_delivery_prune_where("d")}
            """,
            del_params,
        )
        del_eligible = int(cur.fetchone()[0] or 0)
    conn.rollback()

    del_deleted = 0
    if execute and del_eligible > 0:
        for _ in range(max_batches):
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    DELETE FROM public.sea_public_delivery d
                    WHERE (d.topic, d.kafka_partition, d.kafka_offset) IN (
                        SELECT d2.topic, d2.kafka_partition, d2.kafka_offset
                        FROM public.sea_public_delivery d2
                        WHERE {_delivery_prune_where("d2")}
                        ORDER BY d2.topic, d2.kafka_partition, d2.kafka_offset
                        LIMIT %s
                    )
                    """,
                    [*del_params, batch_size],
                )
                n = int(cur.rowcount or 0)
            conn.commit()
            del_deleted += n
            if n < batch_size:
                break

    # Child delivery rows removed first; now inspect parent sea_public_event eligibility.
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*)::bigint
            FROM public.sea_public_event e
            WHERE e.seq < %s
              AND (e.envelope->>'time')::timestamptz < now() - make_interval(hours => %s)
              AND NOT EXISTS (
                  SELECT 1 FROM public.sea_public_delivery d WHERE d.journal_seq = e.seq
              )
            """,
            (wm.safe_applied_seq, retention_hours),
        )
        evt_eligible = int(cur.fetchone()[0] or 0)
    conn.rollback()

    evt_deleted = 0
    if execute and evt_eligible > 0:
        for _ in range(max_batches):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM public.sea_public_event
                    WHERE seq IN (
                        SELECT e.seq
                        FROM public.sea_public_event e
                        WHERE e.seq < %s
                          AND (e.envelope->>'time')::timestamptz < now() - make_interval(hours => %s)
                          AND NOT EXISTS (
                              SELECT 1 FROM public.sea_public_delivery d WHERE d.journal_seq = e.seq
                          )
                        ORDER BY e.seq
                        LIMIT %s
                    )
                    """,
                    (wm.safe_applied_seq, retention_hours, batch_size),
                )
                n = int(cur.rowcount or 0)
            conn.commit()
            evt_deleted += n
            if n < batch_size:
                break

    return {
        "sea_public_delivery": {
            "present": True,
            "eligible": del_eligible,
            "deleted": del_deleted,
            "safe_applied_seq": wm.safe_applied_seq,
            "retained_generations": list(wm.retained_generations),
        },
        "sea_public_event": {
            "present": True,
            "eligible": evt_eligible,
            "deleted": evt_deleted,
            "safe_applied_seq": wm.safe_applied_seq,
            "retained_generations": list(wm.retained_generations),
        },
    }


def _prune_evd_cleaning_runs(
    conn: psycopg.Connection,
    *,
    retention_hours: int,
    active_cleaner_versions: Sequence[str],
    batch_size: int,
    max_batches: int,
    execute: bool,
) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (run_mode) cleaner_version
            FROM public.evd_cleaning_runs
            ORDER BY run_mode, cleaned_at DESC
            """
        )
        discovered_active = {str(r[0]) for r in cur.fetchall() if isinstance(r[0], str) and r[0]}
        active_list = sorted(discovered_active | {str(v).strip() for v in active_cleaner_versions if str(v).strip()})
        if not active_list:
            conn.rollback()
            return {
                "present": True,
                "eligible": 0,
                "deleted": 0,
                "active_cleaner_versions": [],
            }
        # Never delete non_procurement; preserve all active-version non-error skip/unchanged/cleaned rows.
        cur.execute(
            """
            SELECT count(*)::bigint
            FROM public.evd_cleaning_runs
            WHERE cleaned_at < now() - make_interval(hours => %s)
              AND (
                  status = 'error'
                  OR (
                      status <> 'non_procurement'
                      AND NOT (cleaner_version = ANY(%s))
                  )
              )
            """,
            (retention_hours, active_list),
        )
        eligible = int(cur.fetchone()[0] or 0)
    conn.rollback()
    if not execute or eligible == 0:
        return {
            "present": True,
            "eligible": eligible,
            "deleted": 0,
            "active_cleaner_versions": active_list,
        }

    deleted = 0
    for _ in range(max_batches):
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM public.evd_cleaning_runs
                WHERE (snapshot_id, cleaner_version) IN (
                    SELECT snapshot_id, cleaner_version
                    FROM public.evd_cleaning_runs
                    WHERE cleaned_at < now() - make_interval(hours => %s)
                      AND (
                          status = 'error'
                          OR (
                              status <> 'non_procurement'
                              AND NOT (cleaner_version = ANY(%s))
                          )
                      )
                    LIMIT %s
                )
                """,
                (retention_hours, active_list, batch_size),
            )
            n = int(cur.rowcount or 0)
        conn.commit()
        deleted += n
        if n < batch_size:
            break
    return {
        "present": True,
        "eligible": eligible,
        "deleted": deleted,
        "active_cleaner_versions": active_list,
    }


def _prune_gw_batch_attempts(
    conn: psycopg.Connection,
    *,
    retention_hours: int,
    batch_size: int,
    max_batches: int,
    execute: bool,
) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*)::bigint
            FROM public.gw_batch_attempts
            WHERE created_at < now() - make_interval(hours => %s)
            """,
            (retention_hours,),
        )
        eligible = int(cur.fetchone()[0] or 0)
    conn.rollback()
    if not execute or eligible == 0:
        return {"present": True, "eligible": eligible, "deleted": 0}

    deleted = 0
    for _ in range(max_batches):
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM public.gw_batch_attempts
                WHERE (tenant_id, actor, operation, request_key) IN (
                    SELECT tenant_id, actor, operation, request_key
                    FROM public.gw_batch_attempts
                    WHERE created_at < now() - make_interval(hours => %s)
                    ORDER BY created_at, tenant_id, actor, operation, request_key
                    LIMIT %s
                )
                """,
                (retention_hours, batch_size),
            )
            n = int(cur.rowcount or 0)
        conn.commit()
        deleted += n
        if n < batch_size:
            break
    return {"present": True, "eligible": eligible, "deleted": deleted}


def _vacuum_full_analyze(dsn: str, table_name: str) -> str:
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("VACUUM (FULL, ANALYZE) public.{}").format(sql.Identifier(table_name)))
    return "ok"


def _prune_acq_process_logs(
    conn: psycopg.Connection,
    *,
    retention_hours: int,
    batch_size: int,
    max_batches: int,
    execute: bool,
) -> dict[str, dict[str, Any]]:
    """Prune unreferenced finished-run acq_fetch_attempts, acq_download_starts, and acq_request_tasks rows in short batches."""
    prunable_attempts_sql = """
        SELECT a.id
        FROM public.acq_fetch_attempts a
        JOIN public.acq_collection_runs r ON r.id = a.run_id
        WHERE r.finished_at IS NOT NULL
          AND r.finished_at < now() - make_interval(hours => %s)
          AND NOT EXISTS (SELECT 1 FROM public.acq_source_observations o WHERE o.attempt_id = a.id)
          AND NOT EXISTS (SELECT 1 FROM public.acq_detail_checks c WHERE c.attempt_id = a.id)
          AND NOT EXISTS (SELECT 1 FROM public.acq_observation_attachments oa WHERE oa.attempt_id = a.id)
          AND NOT EXISTS (SELECT 1 FROM public.acq_discovery_pages p WHERE p.attempt_id = a.id)
          AND NOT EXISTS (SELECT 1 FROM public.acq_group_receipts g WHERE g.attempt_id = a.id)
          AND NOT EXISTS (SELECT 1 FROM public.acq_browser_receipts b WHERE b.attempt_id = a.id)
          AND NOT EXISTS (SELECT 1 FROM public.acq_pending_identity pi WHERE pi.attempt_id = a.id)
    """
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*)::bigint FROM ({prunable_attempts_sql}) sub", (retention_hours,))
        att_eligible = int(cur.fetchone()[0] or 0)
        cur.execute(
            """
            SELECT count(*)::bigint
            FROM public.acq_download_starts d
            JOIN public.acq_collection_runs r ON r.id = d.run_id
            WHERE r.finished_at IS NOT NULL
              AND r.finished_at < now() - make_interval(hours => %s)
            """,
            (retention_hours,),
        )
        dl_eligible = int(cur.fetchone()[0] or 0)
        cur.execute(
            """
            SELECT count(*)::bigint
            FROM public.acq_request_tasks t
            JOIN public.acq_collection_runs r ON r.id = t.run_id
            WHERE r.finished_at IS NOT NULL
              AND r.finished_at < now() - make_interval(hours => %s)
              AND NOT EXISTS (SELECT 1 FROM public.acq_group_receipts g WHERE g.task_key = t.task_key)
              AND NOT EXISTS (SELECT 1 FROM public.acq_browser_receipts b WHERE b.task_key = t.task_key)
            """,
            (retention_hours,),
        )
        task_eligible = int(cur.fetchone()[0] or 0)
    conn.rollback()

    if not execute:
        return {
            "acq_fetch_attempts": {"present": True, "eligible": att_eligible, "deleted": 0},
            "acq_download_starts": {"present": True, "eligible": dl_eligible, "deleted": 0},
            "acq_request_tasks": {"present": True, "eligible": task_eligible, "deleted": 0},
        }

    # 1) Short batched owner transactions: select prunable IDs unlocked, then briefly disable trigger, detach FKs, delete batch, re-enable trigger.
    att_deleted = 0
    if att_eligible > 0:
        for _ in range(max_batches):
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT sub.id
                    FROM ({prunable_attempts_sql}) sub
                    ORDER BY sub.id
                    LIMIT %s
                    """,
                    (retention_hours, batch_size),
                )
                batch_ids = [int(r[0]) for r in cur.fetchall()]
            conn.rollback()
            if not batch_ids:
                break
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("ALTER TABLE public.acq_fetch_attempts DISABLE TRIGGER acq_fetch_attempts_append_only")
                    cur.execute(
                        """
                        UPDATE public.acq_request_tasks
                        SET last_attempt = NULL
                        WHERE last_attempt = ANY(%s)
                        """,
                        (batch_ids,),
                    )
                    cur.execute(
                        """
                        DELETE FROM public.acq_fetch_attempts
                        WHERE id = ANY(%s)
                        """,
                        (batch_ids,),
                    )
                    n = int(cur.rowcount or 0)
                    cur.execute("ALTER TABLE public.acq_fetch_attempts ENABLE TRIGGER acq_fetch_attempts_append_only")
            att_deleted += n
            if n < batch_size:
                break

    if dl_eligible > 0:
        for _ in range(max_batches):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT a.id
                    FROM public.acq_fetch_attempts a
                    JOIN public.acq_collection_runs r ON r.id = a.run_id
                    WHERE a.download_id IS NOT NULL
                      AND r.finished_at IS NOT NULL
                      AND r.finished_at < now() - make_interval(hours => %s)
                    ORDER BY a.id
                    LIMIT %s
                    """,
                    (retention_hours, batch_size),
                )
                dl_att_ids = [int(r[0]) for r in cur.fetchall()]
            conn.rollback()
            if not dl_att_ids:
                break
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("ALTER TABLE public.acq_fetch_attempts DISABLE TRIGGER acq_fetch_attempts_append_only")
                    cur.execute(
                        """
                        UPDATE public.acq_fetch_attempts
                        SET download_id = NULL
                        WHERE id = ANY(%s)
                        """,
                        (dl_att_ids,),
                    )
                    n = int(cur.rowcount or 0)
                    cur.execute("ALTER TABLE public.acq_fetch_attempts ENABLE TRIGGER acq_fetch_attempts_append_only")
            if n < batch_size:
                break

    if att_eligible > 0 or dl_eligible > 0:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tgenabled::text FROM pg_trigger WHERE tgrelid = 'public.acq_fetch_attempts'::regclass AND tgname = 'acq_fetch_attempts_append_only'"
            )
            trig = cur.fetchone()
            if not trig or str(trig[0]) != "O":
                raise RuntimeError(f"acq_fetch_attempts_append_only trigger not enabled after prune: {trig!r}")
        conn.commit()

    # 2) Delete finished-run acq_download_starts rows not referenced by any remaining attempt.
    dl_deleted = 0
    while dl_eligible > 0:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM public.acq_download_starts
                WHERE id IN (
                    SELECT d.id
                    FROM public.acq_download_starts d
                    JOIN public.acq_collection_runs r ON r.id = d.run_id
                    WHERE r.finished_at IS NOT NULL
                      AND r.finished_at < now() - make_interval(hours => %s)
                      AND NOT EXISTS (SELECT 1 FROM public.acq_fetch_attempts a WHERE a.download_id = d.id)
                    ORDER BY d.id
                    LIMIT %s
                )
                """,
                (retention_hours, batch_size),
            )
            n = int(cur.rowcount or 0)
        conn.commit()
        dl_deleted += n
        if n < batch_size:
            break

    # 3) Delete finished-run acq_request_tasks rows not referenced by download_starts, group_receipts, or browser_receipts.
    task_deleted = 0
    while task_eligible > 0:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM public.acq_request_tasks
                WHERE task_key IN (
                    SELECT t.task_key
                    FROM public.acq_request_tasks t
                    JOIN public.acq_collection_runs r ON r.id = t.run_id
                    WHERE r.finished_at IS NOT NULL
                      AND r.finished_at < now() - make_interval(hours => %s)
                      AND NOT EXISTS (SELECT 1 FROM public.acq_download_starts d WHERE d.task_key = t.task_key)
                      AND NOT EXISTS (SELECT 1 FROM public.acq_group_receipts g WHERE g.task_key = t.task_key)
                      AND NOT EXISTS (SELECT 1 FROM public.acq_browser_receipts b WHERE b.task_key = t.task_key)
                    ORDER BY t.task_key
                    LIMIT %s
                )
                """,
                (retention_hours, batch_size),
            )
            n = int(cur.rowcount or 0)
        conn.commit()
        task_deleted += n
        if n < batch_size:
            break

    return {
        "acq_fetch_attempts": {"present": True, "eligible": att_eligible, "deleted": att_deleted, "trigger_state_after": "O"},
        "acq_download_starts": {"present": True, "eligible": dl_eligible, "deleted": dl_deleted},
        "acq_request_tasks": {"present": True, "eligible": task_eligible, "deleted": task_deleted},
    }


def _prune_expired_discovery_pages(
    conn: psycopg.Connection,
    *,
    retention_hours: int,
    batch_size: int,
    max_batches: int,
    execute: bool,
) -> dict[str, Any]:
    """Delete aged expired acq_discovery_pages rows unreferenced by receipt tables."""
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH protected AS MATERIALIZED (
                SELECT list_attempt_id FROM public.acq_group_receipts
                UNION
                SELECT list_attempt_id FROM public.acq_browser_receipts
            )
            SELECT count(*)::bigint
            FROM public.acq_discovery_pages p
            WHERE p.expired_at IS NOT NULL
              AND p.expired_at < now() - make_interval(hours => %s)
              AND NOT EXISTS (SELECT 1 FROM protected pr WHERE pr.list_attempt_id = p.attempt_id)
            """,
            (retention_hours,),
        )
        eligible = int(cur.fetchone()[0] or 0)
    conn.rollback()
    if not execute or eligible == 0:
        return {"present": True, "eligible": eligible, "deleted": 0}

    deleted = 0
    for _ in range(max_batches):
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH protected AS MATERIALIZED (
                    SELECT list_attempt_id FROM public.acq_group_receipts
                    UNION
                    SELECT list_attempt_id FROM public.acq_browser_receipts
                )
                DELETE FROM public.acq_discovery_pages p
                WHERE p.attempt_id IN (
                    SELECT p2.attempt_id
                    FROM public.acq_discovery_pages p2
                    WHERE p2.expired_at IS NOT NULL
                      AND p2.expired_at < now() - make_interval(hours => %s)
                      AND NOT EXISTS (SELECT 1 FROM protected pr WHERE pr.list_attempt_id = p2.attempt_id)
                    ORDER BY p2.expired_at, p2.attempt_id
                    LIMIT %s
                )
                """,
                (retention_hours, batch_size),
            )
            n = int(cur.rowcount or 0)
        conn.commit()
        deleted += n
        if n < batch_size:
            break
    return {"present": True, "eligible": eligible, "deleted": deleted}


def _prune_discovery_captures(
    conn: psycopg.Connection,
    *,
    store: ObjectStore | None,
    max_age_hours: int,
    batch_size: int,
    execute: bool,
    purge_s3_versions: bool,
    workers: int,
) -> dict[str, Any]:
    """Expire duplicate or aged finished-run acq_discovery_pages captures while preserving audit metadata."""
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH ranked AS (
                SELECT
                    p.attempt_id,
                    p.object_ref,
                    p.expires_at,
                    r.finished_at,
                    max(p.attempt_id) OVER (PARTITION BY r.source_id, p.response_hash) AS newest_attempt_id
                FROM public.acq_discovery_pages p
                JOIN public.acq_collection_runs r ON r.id = p.run_id
                WHERE p.object_ref IS NOT NULL
                  AND p.expired_at IS NULL
            ),
            classified AS (
                SELECT
                    attempt_id,
                    object_ref,
                    (
                        finished_at IS NOT NULL
                        AND (
                            finished_at < now() - make_interval(hours => %s)
                            OR expires_at <= now()
                            OR attempt_id < newest_attempt_id
                        )
                    ) AS is_eligible
                FROM ranked
            )
            SELECT attempt_id, object_ref, is_eligible
            FROM classified
            ORDER BY attempt_id
            """,
            (max_age_hours,),
        )
        rows = cur.fetchall()
    conn.rollback()

    eligible_ids: list[int] = []
    eligible_refs: set[str] = set()
    protected_refs: set[str] = set()
    for attempt_id, obj_ref, is_eligible in rows:
        if not obj_ref:
            continue
        ref_str = str(obj_ref)
        if bool(is_eligible):
            eligible_ids.append(int(attempt_id))
            eligible_refs.add(ref_str)
        else:
            protected_refs.add(ref_str)

    deletable_refs = sorted(eligible_refs - protected_refs)
    if not execute or not eligible_ids:
        return {
            "present": True,
            "eligible": len(eligible_ids),
            "deleted": 0,
            "unique_eligible_objects": len(eligible_refs),
            "unique_deletable_objects": len(deletable_refs),
            "protected_shared_objects": len(eligible_refs & protected_refs),
            "objects_deleted": 0,
            "versions_purged": 0,
        }
    if store is None:
        raise ValueError("object store is required when --prune-discovery-captures is used with --execute")

    objects_deleted = 0
    versions_purged = 0
    if deletable_refs:
        if isinstance(store, S3ObjectStore):
            batch_res = store.delete_discovery_batch(deletable_refs, purge_versions=purge_s3_versions)
            objects_deleted = int(batch_res["entries_deleted"])
            versions_purged = int(batch_res["versions_purged"])
        else:
            eff_workers = max(1, min(int(workers), 64))
            def _del_one(ref: str) -> None:
                store.delete_discovery(ref, purge_versions=purge_s3_versions)
            if eff_workers == 1 or len(deletable_refs) < 4:
                for ref in deletable_refs:
                    _del_one(ref)
            else:
                with ThreadPoolExecutor(max_workers=eff_workers) as ex:
                    for _ in ex.map(_del_one, deletable_refs):
                        pass
            objects_deleted = len(deletable_refs)

    updated = 0
    for idx in range(0, len(eligible_ids), batch_size):
        chunk = eligible_ids[idx : idx + batch_size]
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.acq_discovery_pages
                SET expired_at = now()
                WHERE attempt_id = ANY(%s)
                  AND expired_at IS NULL
                """,
                (chunk,),
            )
            updated += int(cur.rowcount or 0)
        conn.commit()

    return {
        "present": True,
        "eligible": len(eligible_ids),
        "deleted": updated,
        "unique_eligible_objects": len(eligible_refs),
        "unique_deletable_objects": len(deletable_refs),
        "protected_shared_objects": len(eligible_refs & protected_refs),
        "objects_deleted": objects_deleted,
        "versions_purged": versions_purged,
    }


def run_db_prune(
    *,
    db_dsns: dict[str, str],
    retention_hours: int = _DEFAULT_RETENTION_HOURS,
    inbox_retention_hours: int | None = None,
    public_inbox_retention_hours: int = _DEFAULT_PUBLIC_INBOX_RETENTION_HOURS,
    tenant_inbox_retention_hours: int = _DEFAULT_TENANT_INBOX_RETENTION_HOURS,
    batch_attempts_retention_hours: int = _DEFAULT_BATCH_ATTEMPTS_RETENTION_HOURS,
    retain_generations: int = _DEFAULT_RETAIN_GENERATIONS,
    active_cleaner_versions: Sequence[str] = (),
    batch_size: int = _DEFAULT_BATCH_SIZE,
    max_batches: int = _DEFAULT_MAX_BATCHES,
    execute: bool = False,
    skip_vacuum: bool = False,
    heavy_disk_lock_path: str | Path | None = None,
    gc_abandoned_generations: bool = False,
    prune_discovery_captures: bool = False,
    discovery_max_age_hours: int = 48,
    discovery_store: ObjectStore | None = None,
    purge_s3_versions: bool = False,
    discovery_workers: int = 16,
    prune_expired_discovery_pages: bool = False,
    expired_discovery_retention_hours: int = 24,
    prune_acq_process_logs: bool = False,
    acq_process_retention_hours: int = 168,
    vacuum_full_acq_logs: bool = False,
) -> dict[str, Any]:
    """Run fail-closed PostgreSQL bloat pruning across configured subsystem databases."""
    if not 100 <= batch_size <= 50_000:
        raise ValueError("batch_size must be in 100..50000")
    if max_batches < 1:
        raise ValueError("max_batches must be >= 1")
    if (
        retention_hours < 1
        or public_inbox_retention_hours < 1
        or tenant_inbox_retention_hours < 1
        or batch_attempts_retention_hours < 1
        or discovery_max_age_hours < 0
        or expired_discovery_retention_hours < 1
        or acq_process_retention_hours < 1
    ):
        raise ValueError("retention hours must be >= 1 (discovery_max_age_hours >= 0)")
    if inbox_retention_hours is not None and inbox_retention_hours < 1:
        raise ValueError("inbox_retention_hours must be >= 1")
    if retain_generations < 1:
        raise ValueError("retain_generations must be >= 1")
    if prune_discovery_captures and execute and discovery_store is None:
        raise ValueError("--object-store-dir (or MIAOQIA_EVIDENCE_OBJECT_STORE_DIR) is required for --prune-discovery-captures --execute")

    results: dict[str, Any] = {}
    total_eligible = 0
    total_deleted = 0

    for db_name, dsn in db_dsns.items():
        if not dsn:
            continue
        eff_inbox_hours = (
            inbox_retention_hours
            if inbox_retention_hours is not None
            else (
                public_inbox_retention_hours
                if db_name in _PUBLIC_DOMAIN_DBS
                else tenant_inbox_retention_hours
            )
        )
        db_rep: dict[str, Any] = {
            "retention_hours": retention_hours,
            "inbox_retention_hours": eff_inbox_hours,
            "tables": {},
        }
        with contextlib.ExitStack() as lock_stack:
            if db_name == "sea_public" and gc_abandoned_generations and execute:
                lock_stack.enter_context(
                    acquire_heavy_disk_lock("mq-db-prune-gc", lock_path=heavy_disk_lock_path)
                )
            with psycopg.connect(dsn, autocommit=False) as conn:
                lock_id = _advisory_lock_key(db_name)
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_try_advisory_lock(%s)", (lock_id,))
                    got_lock = bool(cur.fetchone()[0])
                conn.commit()
                if not got_lock:
                    db_rep["skipped_reason"] = "advisory_lock_held"
                    results[db_name] = db_rep
                    continue
                try:
                    db_rep["tables"]["kernel_outbox"] = _prune_kernel_outbox(
                        conn,
                        retention_hours=retention_hours,
                        batch_size=batch_size,
                        max_batches=max_batches,
                        execute=execute,
                    )
                    db_rep["tables"]["kernel_inbox"] = _prune_kernel_inbox(
                        conn,
                        inbox_retention_hours=eff_inbox_hours,
                        batch_size=batch_size,
                        max_batches=max_batches,
                        execute=execute,
                    )

                    if db_name == "acq" and prune_discovery_captures:
                        dp_res = _prune_discovery_captures(
                            conn,
                            store=discovery_store,
                            max_age_hours=discovery_max_age_hours,
                            batch_size=batch_size,
                            execute=execute,
                            purge_s3_versions=purge_s3_versions,
                            workers=discovery_workers,
                        )
                        db_rep["tables"]["acq_discovery_pages"] = dp_res

                    if db_name == "acq" and prune_expired_discovery_pages:
                        dpe_res = _prune_expired_discovery_pages(
                            conn,
                            retention_hours=expired_discovery_retention_hours,
                            batch_size=batch_size,
                            max_batches=max_batches,
                            execute=execute,
                        )
                        db_rep["tables"]["acq_discovery_pages_expired"] = dpe_res

                    if db_name == "acq" and prune_acq_process_logs:
                        pl_res = _prune_acq_process_logs(
                            conn,
                            retention_hours=acq_process_retention_hours,
                            batch_size=batch_size,
                            max_batches=max_batches,
                            execute=execute,
                        )
                        db_rep["tables"].update(pl_res)

                    if db_name == "sea_public":
                        if gc_abandoned_generations:
                            db_rep["gc_abandoned_generations"] = _gc_abandoned_sea_public_generations(
                                conn,
                                execute=execute,
                            )
                        sp_res = _prune_sea_public(
                            conn,
                            retention_hours=retention_hours,
                            retain_generations=retain_generations,
                            batch_size=batch_size,
                            max_batches=max_batches,
                            execute=execute,
                            heavy_disk_lock_path=heavy_disk_lock_path,
                            heavy_disk_lock_owned=bool(gc_abandoned_generations and execute),
                        )
                        db_rep["tables"].update(sp_res)

                    if db_name == "evd":
                        cr_res = _prune_evd_cleaning_runs(
                            conn,
                            retention_hours=retention_hours,
                            active_cleaner_versions=active_cleaner_versions,
                            batch_size=batch_size,
                            max_batches=max_batches,
                            execute=execute,
                        )
                        db_rep["tables"]["evd_cleaning_runs"] = cr_res

                    if db_name == "gwy":
                        ba_res = _prune_gw_batch_attempts(
                            conn,
                            retention_hours=batch_attempts_retention_hours,
                            batch_size=batch_size,
                            max_batches=max_batches,
                            execute=execute,
                        )
                        db_rep["tables"]["gw_batch_attempts"] = ba_res
                finally:
                    try:
                        with conn.cursor() as cur:
                            cur.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
                        conn.commit()
                    except Exception:
                        pass

        for tbl_name, tbl_res in db_rep["tables"].items():
            total_eligible += int(tbl_res.get("eligible") or 0)
            del_cnt = int(tbl_res.get("deleted") or 0)
            total_deleted += del_cnt
            if execute and del_cnt > 0 and not skip_vacuum:
                if db_name == "acq" and vacuum_full_acq_logs and tbl_name in ("acq_discovery_pages_expired", "acq_request_tasks", "acq_download_starts", "acq_fetch_attempts"):
                    continue
                if tbl_name == "acq_discovery_pages_expired":
                    tbl_res["vacuum"] = _vacuum_analyze(dsn, "acq_discovery_pages")
                else:
                    tbl_res["vacuum"] = _vacuum_analyze(dsn, tbl_name)

        if db_name == "acq" and execute and vacuum_full_acq_logs and (prune_acq_process_logs or prune_expired_discovery_pages):
            with acquire_heavy_disk_lock("mq-db-prune-acq-vacuum", lock_path=heavy_disk_lock_path):
                if (
                    "acq_discovery_pages_expired" in db_rep["tables"]
                    and int(db_rep["tables"]["acq_discovery_pages_expired"].get("deleted") or 0) > 0
                ):
                    db_rep["tables"]["acq_discovery_pages_expired"]["vacuum"] = _vacuum_full_analyze(dsn, "acq_discovery_pages")
                for tbl_name in ("acq_request_tasks", "acq_download_starts", "acq_fetch_attempts"):
                    if tbl_name in db_rep["tables"] and int(db_rep["tables"][tbl_name].get("deleted") or 0) > 0:
                        db_rep["tables"][tbl_name]["vacuum"] = _vacuum_full_analyze(dsn, tbl_name)

        results[db_name] = db_rep

    return {
        "mode": "execute" if execute else "dry_run",
        "retention_hours": retention_hours,
        "inbox_retention_hours": inbox_retention_hours,
        "public_inbox_retention_hours": public_inbox_retention_hours,
        "tenant_inbox_retention_hours": tenant_inbox_retention_hours,
        "batch_attempts_retention_hours": batch_attempts_retention_hours,
        "retain_generations": retain_generations,
        "skip_vacuum": skip_vacuum,
        "summary": {
            "databases_checked": len(results),
            "total_eligible": total_eligible,
            "total_deleted": total_deleted,
        },
        "databases": results,
    }


def _resolve_dsns(args) -> dict[str, str]:
    cli_map = {
        "acq": args.acq_dsn,
        "evd": args.evd_dsn,
        "dom": args.dom_dsn,
        "ent": args.ent_dsn,
        "sea_public": args.sea_public_dsn,
        "sea": args.sea_dsn,
        "det": args.det_dsn,
        "gwy": args.gwy_dsn,
    }
    resolved: dict[str, str] = {}
    for db_name, keys in _DB_DSN_ENV_KEYS.items():
        val = (cli_map.get(db_name) or "").strip()
        if not val:
            for env_name in keys:
                cand = os.environ.get(env_name, "").strip()
                if cand:
                    val = cand
                    break
        if val:
            resolved[db_name] = val
    return resolved


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-db-prune", description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect eligible rows without deleting (default)")
    mode.add_argument("--execute", action="store_true", help="Delete eligible rows in batches and run VACUUM (ANALYZE)")
    ap.add_argument("--retention-hours", type=int, default=_DEFAULT_RETENTION_HOURS)
    ap.add_argument("--inbox-retention-hours", type=int, default=None, help="Optional uniform override for all DB kernel_inbox")
    ap.add_argument("--public-inbox-retention-hours", type=int, default=_DEFAULT_PUBLIC_INBOX_RETENTION_HOURS)
    ap.add_argument("--tenant-inbox-retention-hours", type=int, default=_DEFAULT_TENANT_INBOX_RETENTION_HOURS)
    ap.add_argument("--batch-attempts-retention-hours", type=int, default=_DEFAULT_BATCH_ATTEMPTS_RETENTION_HOURS)
    ap.add_argument("--retain-generations", type=int, default=_DEFAULT_RETAIN_GENERATIONS)
    ap.add_argument("--batch-size", type=int, default=_DEFAULT_BATCH_SIZE)
    ap.add_argument("--max-batches", type=int, default=_DEFAULT_MAX_BATCHES)
    ap.add_argument("--skip-vacuum", action="store_true", help="Skip VACUUM (ANALYZE) after deleting")
    ap.add_argument("--active-cleaner-versions", default="", help="Optional comma-separated extra cleaner_version tombstones to preserve")
    ap.add_argument("--heavy-disk-lock-path", default=None, help="Override single-disk heavy job flock path")
    ap.add_argument(
        "--gc-abandoned-generations",
        action="store_true",
        help="Safely GC historical unsealed applied_seq=0 sea_public_generation rows older than latest sealed generation while holding both flock and PG advisory lock",
    )
    ap.add_argument(
        "--prune-discovery-captures",
        action="store_true",
        help="Expire duplicate or aged finished-run acq_discovery_pages captures while preserving response_hash/refs metadata",
    )
    ap.add_argument("--discovery-max-age-hours", type=int, default=48)
    ap.add_argument("--object-store-dir", default=os.environ.get("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR", ""))
    ap.add_argument("--purge-s3-versions", action="store_true")
    ap.add_argument("--discovery-workers", type=int, default=16)
    ap.add_argument(
        "--prune-expired-discovery-pages",
        action="store_true",
        help="Delete expired acq_discovery_pages rows older than --expired-discovery-retention-hours and unreferenced by receipt tables",
    )
    ap.add_argument("--expired-discovery-retention-hours", type=int, default=24)
    ap.add_argument(
        "--prune-acq-process-logs",
        action="store_true",
        help="Prune unreferenced finished-run acq_fetch_attempts, acq_download_starts, and acq_request_tasks rows",
    )
    ap.add_argument("--acq-process-retention-hours", type=int, default=168)
    ap.add_argument("--vacuum-full-acq-logs", action="store_true")
    ap.add_argument("--json-out", type=Path)
    ap.add_argument("--acq-dsn", default="")
    ap.add_argument("--evd-dsn", default="")
    ap.add_argument("--dom-dsn", default="")
    ap.add_argument("--ent-dsn", default="")
    ap.add_argument("--sea-public-dsn", default="")
    ap.add_argument("--sea-dsn", default="")
    ap.add_argument("--det-dsn", default="")
    ap.add_argument("--gwy-dsn", default="")
    args = ap.parse_args(argv)

    db_dsns = _resolve_dsns(args)
    if not db_dsns:
        print("mq-db-prune requires at least one database DSN via flag or MIAOQIA_*_DB_DSN", file=sys.stderr)
        return 2

    active_versions = [tok.strip() for tok in (args.active_cleaner_versions or "").split(",") if tok.strip()]
    discovery_store: ObjectStore | None = None
    if args.prune_discovery_captures:
        if args.execute and not (args.object_store_dir or "").strip():
            print("--object-store-dir (or MIAOQIA_EVIDENCE_OBJECT_STORE_DIR) is required for --prune-discovery-captures --execute", file=sys.stderr)
            return 2
        if (args.object_store_dir or "").strip():
            obj_loc = args.object_store_dir.strip()
            if obj_loc.startswith("s3://"):
                discovery_store = open_object_store(obj_loc, read_timeout=30.0, max_attempts=3)
            else:
                discovery_store = open_object_store(obj_loc)
    try:
        report = run_db_prune(
            db_dsns=db_dsns,
            retention_hours=args.retention_hours,
            inbox_retention_hours=args.inbox_retention_hours,
            public_inbox_retention_hours=args.public_inbox_retention_hours,
            tenant_inbox_retention_hours=args.tenant_inbox_retention_hours,
            batch_attempts_retention_hours=args.batch_attempts_retention_hours,
            retain_generations=args.retain_generations,
            active_cleaner_versions=active_versions,
            batch_size=args.batch_size,
            max_batches=args.max_batches,
            execute=bool(args.execute),
            skip_vacuum=bool(args.skip_vacuum),
            heavy_disk_lock_path=args.heavy_disk_lock_path,
            gc_abandoned_generations=bool(args.gc_abandoned_generations),
            prune_discovery_captures=bool(args.prune_discovery_captures),
            discovery_max_age_hours=args.discovery_max_age_hours,
            discovery_store=discovery_store,
            purge_s3_versions=bool(args.purge_s3_versions),
            discovery_workers=args.discovery_workers,
            prune_expired_discovery_pages=bool(args.prune_expired_discovery_pages),
            expired_discovery_retention_hours=args.expired_discovery_retention_hours,
            prune_acq_process_logs=bool(args.prune_acq_process_logs),
            acq_process_retention_hours=args.acq_process_retention_hours,
            vacuum_full_acq_logs=bool(args.vacuum_full_acq_logs),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"mq-db-prune failed: {exc}", file=sys.stderr)
        return 1
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
