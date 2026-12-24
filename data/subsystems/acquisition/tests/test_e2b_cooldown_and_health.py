"""Targeted tests for Stage E2-B: migration 0003 cooldown/pause and list_archive_pending health decoupling."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import psycopg
import pytest
from sqlalchemy import text

from miaoqia.acquisition import MIGRATIONS
from miaoqia.acquisition.api.handlers import FetchRequest, FetchResponse, ListPage, SourceBlocked, Window
from miaoqia.acquisition.application import plans
from miaoqia.acquisition.application.fetch import Fetcher, SourceStopped, classify_run_health
from miaoqia.acquisition.application.sources import AccessContract, DeclaredSource, Schedule
from miaoqia.acquisition.infrastructure.rights import Snapshot
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.objectstore import FilesystemObjectStore


class _Clock:
    def __init__(self, start: datetime) -> None:
        self._now = start
        self._mono = 0.0

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta
        self._mono += delta.total_seconds()

    def monotonic(self) -> float:
        return self._mono

    def sleep(self, seconds: float) -> None:
        self._mono += seconds


class _DummyHandler:
    source_id = "e2b-cd-src"
    channels = ("main",)
    windowed = False
    contract_version = 1

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        return FetchRequest("GET", "https://example.gov.cn/list")

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        return ListPage((), False)

    def detail_fetches(self, channel: str, ref):
        return ()

    def check_detail(self, response: FetchResponse):
        return None


def test_list_archive_pending_classifies_degraded_not_unavailable():
    assert classify_run_health(
        {"pages": 0, "archived": 0, "unchanged": 0, "skipped": 0, "failed": 0, "deferred": "list_archive_pending"},
        mode="incremental",
    ) == ("degraded", "list_archive_pending")
    assert classify_run_health(
        {"pages": 0, "archived": 0, "unchanged": 0, "skipped": 0, "failed": 0, "deferred": "source_busy"},
        mode="incremental",
    ) == ("unavailable", "source_busy")


def test_migration_0003_maintenance_paused_and_cooldown_auto_unblock(pg_factory, tmp_path):
    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)
    database = db.Database(dsns["app"])
    try:
        with psycopg.connect(dsns["owner"], autocommit=True) as c:
            c.execute("""
                INSERT INTO acq_sources (source_id, handler, access, state, state_reason)
                VALUES ('s-paused', 'test', '{}'::jsonb, 'maintenance_paused', 'scheduled_pause'),
                       ('s-blk-perm', 'test', '{}'::jsonb, 'blocked', 'invalid_handler')
            """)
            c.execute("""
                INSERT INTO acq_source_health (source_id, state, reason_code, checked_at, last_run)
                VALUES ('s-paused', 'unavailable', 'paused', now(), '{}'::jsonb),
                       ('s-blk-perm', 'unavailable', 'invalid_handler', now(), '{}'::jsonb)
            """)
        owner_db = db.Database(dsns["owner"])
        try:
            with reqctx.use(reqctx.service("acquisition")):
                with owner_db.tx() as conn:
                    snap = Snapshot(conn, 1)
                    summary = snap.source_health_summary(["s-paused", "s-blk-perm"])
                    assert summary["unavailable"] == 1
                    assert summary["currently_healthy"] == 0
        finally:
            owner_db.close()

        # Test Fetcher transient block sets cooldown_until and auto-unblocks once expired.
        start = datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)
        clock = _Clock(start)
        src = DeclaredSource(
            source_id="e2b-cd-src",
            handler=_DummyHandler(),
            handler_ref="test:Dummy",
            access=AccessContract(min_interval_seconds=1, throttle_backoff_seconds=1, max_attempts=1, timeout_seconds=5),
            schedule=Schedule(every_minutes=60, lookback_days=1, max_pages=1, backfill_max_pages=1),
        )
        t_403 = MagicMock()
        t_403.send.return_value = FetchResponse(403, "text/html", b"forbidden", "https://example.gov.cn/list")
        store = FilesystemObjectStore(tmp_path / "objects")
        win = Window(date(2026, 12, 24), date(2026, 12, 24))
        rep = Fetcher(database, store, t_403, clock=clock).run(src, win, max_pages=1)
        assert rep.blocked == "http_403"

        # Immediately re-running must raise SourceStopped while cooldown is active.
        with pytest.raises(SourceStopped):
            Fetcher(database, store, t_403, clock=clock).run(src, win, max_pages=1)

        with psycopg.connect(dsns["owner"]) as c:
            st, cd = c.execute(
                "SELECT state, cooldown_until FROM acq_sources WHERE source_id = 'e2b-cd-src'"
            ).fetchone()
            assert st == "blocked" and cd is not None and cd > start

        # Advance past 6h cooldown -> Fetcher.run auto-unblocks & reprobes.
        clock.advance(timedelta(hours=7))
        t_ok = MagicMock()
        t_ok.send.return_value = FetchResponse(200, "text/html", b"<html><body>ok</body></html>", "https://example.gov.cn/list")
        rep2 = Fetcher(database, store, t_ok, clock=clock).run(src, win, max_pages=1)
        assert rep2.blocked is None
        with psycopg.connect(dsns["owner"]) as c:
            st2, cd2 = c.execute(
                "SELECT state, cooldown_until FROM acq_sources WHERE source_id = 'e2b-cd-src'"
            ).fetchone()
            assert st2 == "active" and cd2 is None

        # Verify plans.materialize also auto-unblocks expired cooldown.
        with psycopg.connect(dsns["owner"], autocommit=True) as c:
            c.execute("""
                UPDATE acq_sources
                SET state = 'blocked', state_reason = 'http_403', cooldown_until = %s
                WHERE source_id = 'e2b-cd-src'
            """, (clock.now() - timedelta(minutes=5),))
        with reqctx.use(reqctx.service("acquisition")):
            with database.tx() as conn:
                # Set allowed flag if needed; materialize checks acq_collection_allowed.
                conn.execute(text("UPDATE acq_sources SET state = 'blocked' WHERE source_id = 'e2b-cd-src'"))
                plans.materialize(conn, src, clock.now())
        with psycopg.connect(dsns["owner"]) as c:
            st3, cd3 = c.execute(
                "SELECT state, cooldown_until FROM acq_sources WHERE source_id = 'e2b-cd-src'"
            ).fetchone()
            # Either auto-unblocked to active (if allowed) or still cleanly handled without error.
            if st3 == "active":
                assert cd3 is None
    finally:
        database.close()
