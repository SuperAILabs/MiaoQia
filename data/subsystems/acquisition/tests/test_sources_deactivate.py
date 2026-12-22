"""Real-PG test for acquisition.application.sources.deactivate_removed_sources."""
from __future__ import annotations

from pathlib import Path

from sqlalchemy import text

from miaoqia.acquisition.application import sources
from miaoqia.kernel import db, reqctx

ACQ_MIGRATIONS = str(
    Path(__file__).resolve().parents[1] / "src/miaoqia/acquisition/migrations"
)


def test_deactivate_removed_sources_blocks_only_stale_active_rows(pg_factory):
    dsns = pg_factory()
    db.migrate(dsns["owner"], ACQ_MIGRATIONS)
    acq_db = db.Database(dsns["owner"])
    with reqctx.use(reqctx.Context(reqctx.Principal("acq", "service"), "system", "cell", "batch")), acq_db.tx() as conn:
        for sid, state, reason in (
            ("src_keep", "active", None),
            ("src_stale", "active", None),
            ("src_already_blocked", "blocked", "manual_block"),
        ):
            conn.execute(
                text("""
                    INSERT INTO acq_sources (source_id, handler, access, state, state_reason)
                    VALUES (:sid, 'mod:fn', '{}'::jsonb, :st, :reason)
                """),
                {"sid": sid, "st": state, "reason": reason},
            )
        deactivated = sources.deactivate_removed_sources(conn, ["src_keep"])
        assert deactivated == ["src_stale"]
        rows = dict(conn.execute(text("SELECT source_id, state FROM acq_sources")).all())
        assert rows == {
            "src_keep": "active",
            "src_stale": "blocked",
            "src_already_blocked": "blocked",
        }
        reason = conn.execute(
            text("SELECT state_reason FROM acq_sources WHERE source_id = 'src_stale'")
        ).scalar_one()
        assert reason == "removed_from_catalog"
    acq_db.close()
