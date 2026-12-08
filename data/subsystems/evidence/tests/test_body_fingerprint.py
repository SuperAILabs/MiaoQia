"""Real-PG tests for migration 0006 body_sha256 fingerprinting and same-source cleaning dup skip."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from miaoqia.evidence import MIGRATIONS
from miaoqia.evidence.application.cleaning import DEFAULT_CLEANER_VERSION, _claim_candidates
from miaoqia.evidence.application.pipeline import Artifact, Pipeline
from miaoqia.evidence.extensions import packs
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.objectstore import FilesystemObjectStore

REPO = Path(__file__).resolve().parents[4]


def _alembic_cfg(dsn: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", dsn.replace("postgres://", "postgresql+psycopg://", 1))
    return cfg


def test_migration_0006_and_same_source_body_sha256_cleaning_skip(pg_factory, tmp_path):
    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)
    cfg = _alembic_cfg(dsns["owner"])
    command.downgrade(cfg, "0005")
    command.upgrade(cfg, "head")

    database = db.Database(dsns["app"])
    pipeline = Pipeline(FilesystemObjectStore(tmp_path / "objects"), packs.load(REPO / "packs"))
    try:
        html = (
            b"<html><body><h1>\xe5\xb8\xb8\xe5\xb7\x9e\xe5\xb8\x82\xe6\x9f\x90\xe5\x85\xac\xe8\xb7\xad\xe5\x90\x88\xe5\x90\x8c\xe5\x85\xac\xe5\x91\x8a</h1>"
            b"<p>\xe5\x90\x88\xe5\x90\x8c\xe7\xbc\x96\xe5\x8f\xb7\xef\xbc\x9aCZ-2026-888</p>"
            b"<p>\xe9\x87\x87\xe8\xb4\xad\xe4\xba\xba\xef\xbc\x9a\xe5\xb8\xb8\xe5\xb7\x9e\xe5\xb8\x82\xe4\xba\xa4\xe9\x80\x9a\xe8\xbf\x90\xe8\xbe\x93\xe5\xb1\x80</p>"
            b"<p>\xe4\xbe\x9b\xe5\xba\x94\xe5\x95\x86\xef\xbc\x9a\xe6\xb1\x9f\xe8\x8b\x8f\xe6\x9f\x90\xe5\xb7\xa5\xe7\xa8\x8b\xe6\x9c\x89\xe9\x99\x90\xe5\x85\xac\xe5\x8f\xb8</p>"
            b"<p>\xe5\x90\x88\xe5\x90\x8c\xe9\x87\x91\xe9\x82\x9d\xef\xbc\x9a120\xe4\xb8\x87\xe5\x85\x83</p></body></html>"
        ).replace(b"\xe9\x87\x91\xe9\x82\x9d", "\u91d1\u989d".encode("utf-8"))
        t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=2)

        with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
            first = pipeline.ingest(
                conn,
                Artifact(
                    source_id="changzhou-ggzy",
                    source_key="notice:contract-uuid-1",
                    source_url="https://ggzy.changzhou.gov/1",
                    media_type="text/html",
                    raw=html,
                    rights_tags=("public:changzhou-ggzy",),
                    observed_at=t0,
                ),
            )
            dup = pipeline.ingest(
                conn,
                Artifact(
                    source_id="changzhou-ggzy",
                    source_key="notice:contract-uuid-2",
                    source_url="https://ggzy.changzhou.gov/2",
                    media_type="text/html",
                    raw=html,
                    rights_tags=("public:changzhou-ggzy",),
                    observed_at=t1,
                ),
            )
            cross_mirror = pipeline.ingest(
                conn,
                Artifact(
                    source_id="jiangsu-ggzy-construction",
                    source_key="notice:mirror-js-1",
                    source_url="https://jsggzy.gov/1",
                    media_type="text/html",
                    raw=html,
                    rights_tags=("public:jiangsu-ggzy-construction",),
                    observed_at=t1,
                ),
            )
            rows = conn.execute(
                text("SELECT id, normalized_hash, body_sha256 FROM evd_snapshots WHERE id = ANY(:ids)"),
                {"ids": [first.snapshot_ref, dup.snapshot_ref, cross_mirror.snapshot_ref]},
            ).mappings().all()
            by_id = {r["id"]: r for r in rows}

        # normalized_hash differs due to distinct source_url, while URL-free body_sha256 is identical!
        assert by_id[first.snapshot_ref]["normalized_hash"] != by_id[dup.snapshot_ref]["normalized_hash"]
        assert (
            by_id[first.snapshot_ref]["body_sha256"]
            == by_id[dup.snapshot_ref]["body_sha256"]
            == by_id[cross_mirror.snapshot_ref]["body_sha256"]
        )

        # Same-source later duplicate MUST be skipped by _claim_candidates, while cross-source mirror stays eligible.
        with reqctx.use(reqctx.service("evidence")):
            claimed = _claim_candidates(
                database,
                limit=10,
                cleaner_version=DEFAULT_CLEANER_VERSION,
                retry_errors=False,
                source_id=None,
                owner_id="test-owner",
                lease_ttl_seconds=60,
            )
        claimed_ids = {r[0] for r in claimed}
        assert first.snapshot_ref in claimed_ids
        assert cross_mirror.snapshot_ref in claimed_ids
        assert dup.snapshot_ref not in claimed_ids
    finally:
        database.close()
