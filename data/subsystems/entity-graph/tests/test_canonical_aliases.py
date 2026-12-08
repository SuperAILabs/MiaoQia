"""Real PostgreSQL tests for entity-graph 0003 migration, ent_canonical_aliases, and ent_brand_candidates."""
from __future__ import annotations

from datetime import datetime, timezone

from alembic import command
from alembic.config import Config
import psycopg
import pytest

from miaoqia.entity_graph import MIGRATIONS
from miaoqia.entity_graph.application.canonical_aliases import (
    list_pending_brand_candidates,
    promote_brand_candidate,
    record_unverified_brand_candidates,
    sync_curated_aliases,
)
from miaoqia.entity_graph.domain.canonical_aliases import (
    BrandCandidateObservation,
    CanonicalAlias,
    curated_canonical_aliases,
)
from miaoqia.entity_graph.infrastructure.canonical_aliases import (
    lookup_canonical_alias,
    upsert_canonical_aliases,
)
from miaoqia.kernel import db, ids, reqctx


def _alembic_cfg(dsn: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", db._url(dsn))
    return cfg


def test_migration_0003_upgrade_downgrade_and_reupgrade(pg_factory):
    dsns = pg_factory()
    cfg = _alembic_cfg(dsns["owner"])
    command.upgrade(cfg, "head")

    with psycopg.connect(dsns["owner"]) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert {"ent_canonical_aliases", "ent_brand_candidates"} <= tables

    command.downgrade(cfg, "0002")
    with psycopg.connect(dsns["owner"]) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert "ent_canonical_aliases" not in tables
        assert "ent_brand_candidates" not in tables

    command.upgrade(cfg, "head")
    with psycopg.connect(dsns["owner"]) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert {"ent_canonical_aliases", "ent_brand_candidates"} <= tables


def test_curated_alias_sync_and_brand_candidate_promotion_real_pg(pg_factory):
    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)
    ent_db = db.Database(dsns["app"])
    try:
        expected_curated = curated_canonical_aliases()
        assert len(expected_curated) > 500

        with reqctx.use(reqctx.service("entity-graph")), ent_db.tx() as conn:
            synced_1 = sync_curated_aliases(conn)
            synced_2 = sync_curated_aliases(conn)
            assert synced_1 == synced_2 == len(expected_curated)
            zeiss = lookup_canonical_alias(conn, "brand", "卡尔蔡司")
            assert zeiss is not None and zeiss.canonical_name == "蔡司"
            cscec3 = lookup_canonical_alias(conn, "org", "中建三局")
            assert cscec3 is not None and cscec3.canonical_name == "中国建筑第三工程局有限公司"

        t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
        obs = [
            BrandCandidateObservation(raw="卡尔蔡司", fact_id=ids.new("ntc"), observed_at=t0),  # Tier A -> skipped
            BrandCandidateObservation(raw="详见报价明细表", fact_id=ids.new("ntc"), observed_at=t0),  # Tier B -> skipped
            BrandCandidateObservation(raw="迈思特医疗", fact_id=ids.new("ntc"), observed_at=t0, distinct_buyer_increment=1, distinct_source_increment=1),
            BrandCandidateObservation(raw="迈思特医疗", fact_id=ids.new("ntc"), observed_at=t1, distinct_buyer_increment=1, distinct_source_increment=0),
        ]
        # Also verify sample_fact_ids caps at 20 across repeated observations.
        extra_obs = [
            BrandCandidateObservation(raw="科达精密仪器", fact_id=ids.new("ntc"), observed_at=t0)
            for _ in range(25)
        ]

        with reqctx.use(reqctx.service("entity-graph")), ent_db.tx() as conn:
            recorded = record_unverified_brand_candidates(conn, obs + extra_obs)
            assert recorded == 2
            pending = list_pending_brand_candidates(conn, limit=10)
            by_norm = {c.candidate_norm: c for c in pending}
            assert set(by_norm) == {"迈思特医疗", "科达精密仪器"}
            assert by_norm["迈思特医疗"].mention_count == 2
            assert by_norm["迈思特医疗"].distinct_buyer_count == 2
            assert len(by_norm["科达精密仪器"].sample_fact_ids) == 20

            promoted = promote_brand_candidate(
                conn,
                "迈思特医疗",
                canonical_name="迈思特",
                review_note="Curated Tier C -> Tier A",
            )
            assert promoted is not None and promoted.status == "promoted"
            alias = lookup_canonical_alias(conn, "brand", "迈思特医疗")
            assert alias is not None and alias.canonical_name == "迈思特" and alias.origin == "promoted_candidate"

            # Manual overrides must NOT be clobbered by subsequent curated syncs.
            upsert_canonical_aliases(
                conn,
                [
                    CanonicalAlias(
                        entity_kind="brand",
                        alias_norm="卡尔蔡司",
                        alias_raw="卡尔蔡司",
                        canonical_key="custom_zeiss",
                        canonical_name="自定义蔡司",
                        origin="manual_override",
                    )
                ],
            )
            sync_curated_aliases(conn)
            preserved = lookup_canonical_alias(conn, "brand", "卡尔蔡司")
            assert preserved is not None
            assert preserved.origin == "manual_override"
            assert preserved.canonical_key == "custom_zeiss"
            assert preserved.canonical_name == "自定义蔡司"

        # CHECK constraint rejects invalid status.
        with pytest.raises(psycopg.errors.CheckViolation), psycopg.connect(dsns["owner"]) as conn:
            conn.execute(
                "INSERT INTO ent_brand_candidates (candidate_norm, sample_raw, status, first_seen_at, last_seen_at) VALUES ('bad', 'bad', 'invalid_status', now(), now())"
            )
    finally:
        ent_db.close()
