"""Real PostgreSQL tests for entity-graph 0003 migration, ent_canonical_aliases, and ent_brand_candidates."""
from __future__ import annotations

from datetime import datetime, timezone

from alembic import command
from alembic.config import Config
import psycopg
import pytest
from sqlalchemy import text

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
            kylin = lookup_canonical_alias(conn, "brand", "麒麟")
            assert kylin is not None and kylin.canonical_name == "麒麟"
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

            # Manual overrides (including custom non-active status) must NOT be clobbered by subsequent curated syncs,
            # while a subsequent manual_override upsert CAN update status.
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
                        status="deprecated",
                    )
                ],
            )
            sync_curated_aliases(conn)
            assert lookup_canonical_alias(conn, "brand", "卡尔蔡司") is None
            raw_row = conn.execute(
                text("SELECT origin, status, canonical_key, canonical_name FROM ent_canonical_aliases WHERE entity_kind = 'brand' AND alias_norm = '卡尔蔡司'")
            ).mappings().one()
            assert raw_row["origin"] == "manual_override"
            assert raw_row["canonical_key"] == "custom_zeiss"
            assert raw_row["canonical_name"] == "自定义蔡司"
            assert raw_row["status"] == "deprecated"

            upsert_canonical_aliases(
                conn,
                [
                    CanonicalAlias(
                        entity_kind="brand",
                        alias_norm="卡尔蔡司",
                        alias_raw="卡尔蔡司",
                        canonical_key="custom_zeiss_v2",
                        canonical_name="自定义蔡司2",
                        origin="manual_override",
                        status="active",
                    )
                ],
            )
            updated = lookup_canonical_alias(conn, "brand", "卡尔蔡司")
            assert updated is not None
            assert updated.origin == "manual_override"
            assert updated.canonical_key == "custom_zeiss_v2"
            assert updated.status == "active"

        # CHECK constraint rejects invalid status.
        with pytest.raises(psycopg.errors.CheckViolation), psycopg.connect(dsns["owner"]) as conn:
            conn.execute(
                "INSERT INTO ent_brand_candidates (candidate_norm, sample_raw, status, first_seen_at, last_seen_at) VALUES ('bad', 'bad', 'invalid_status', now(), now())"
            )

        # harvest_procurement_notice persists ONLY Tier C uncatalogued brand candidates.
        from miaoqia.entity_graph.application.procurement_mentions import harvest_procurement_notice

        with reqctx.use(reqctx.service("entity-graph")), ent_db.tx() as conn:
            notice_id = ids.new("ntc")
            fact = {
                "id": notice_id,
                "version": 1,
                "notice_type": "tender",
                "title": {"value": "某医院检验设备采购招标公告"},
                "subject_categories": [{"category": {"code": "medical_equipment"}}],
                "lots": [{
                    "lot_key": "1",
                    "items": [{
                        "name": {"value": "全自动分析仪"},
                        "brand_required": {"value": "Mindray、高密市、按附件要求、新锐科技牌未知品牌X"},
                    }],
                }],
                "observed_at": t1.isoformat(),
                "recorded_at": t1.isoformat(),
            }
            harvest_procurement_notice(conn, fact, source_id="anhui-government-procurement-spa")
            pending_norms = {c.candidate_norm for c in list_pending_brand_candidates(conn, limit=50)}
            assert "新锐科技未知品牌x" in pending_norms or "新锐科技牌未知品牌x" in pending_norms
            assert "mindray" not in pending_norms and "迈瑞" not in pending_norms
            assert "高密市" not in pending_norms
            assert "按附件要求" not in pending_norms
    finally:
        ent_db.close()
