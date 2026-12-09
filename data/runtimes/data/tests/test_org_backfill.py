"""Real-PostgreSQL tests for mq-org-profile-backfill (`backfill_org_profiles`)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import random
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from sqlalchemy import text

from miaoqia import domain_intelligence, entity_graph
from miaoqia.entity_graph.api.procurement_mentions import ORG_ID_RE
from miaoqia.kernel import db, ids, reqctx
from miaoqia.runtime_data.org_backfill import backfill_org_profiles, purge_junk_org_data


def _admin_dsn(admin: str, user: str, dbname: str) -> str:
    u = urlsplit(admin)
    return urlunsplit((u.scheme, f"{user}:pw@{u.hostname}:{u.port or 5432}", f"/{dbname}", u.query, ""))


@pytest.fixture
def dom_ent_dbs():
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    created = []

    def make():
        name = f"obf{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
            c.execute(f"CREATE ROLE {name}_app LOGIN PASSWORD 'pw' NOBYPASSRLS")
            c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
        with psycopg.connect(_admin_dsn(admin, f"{name}_owner", name), autocommit=True) as c:
            c.execute(f"GRANT USAGE ON SCHEMA public TO {name}_app")
            c.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {name}_app")
            c.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {name}_app")
        created.append(name)
        return {"owner": _admin_dsn(admin, f"{name}_owner", name), "app": _admin_dsn(admin, f"{name}_app", name)}

    try:
        dom, ent = make(), make()
        db.migrate(dom["owner"], domain_intelligence.MIGRATIONS)
        db.migrate(ent["owner"], entity_graph.MIGRATIONS)
        yield dom["app"], ent["app"]
    finally:
        for name in created:
            with psycopg.connect(admin, autocommit=True) as c:
                c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
                c.execute(f"DROP ROLE IF EXISTS {name}_owner")
                c.execute(f"DROP ROLE IF EXISTS {name}_app")


def test_backfill_org_profiles_dry_run_execute_and_idempotency(dom_ent_dbs):
    dom_dsn, ent_dsn = dom_ent_dbs
    src_id = "zhejiang-zfcg"
    f_public = ids.new("ntc")
    f_restricted = ids.new("ntc")
    obs = datetime(2026, 11, 20, 4, 0, tzinfo=timezone.utc)

    public_content = {
        "id": f_public,
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "classification": "public",
        "notice_type": "award",
        "observed_at": "2026-11-20T04:00:00Z",
        "recorded_at": "2026-11-20T04:05:00Z",
        "buyer": {"name_raw": "杭州市生态环境局", "prov": {"evidence_ref": ids.new("ev")}},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "聚光科技(杭州)股份有限公司", "uscc": "91330100734501641X", "prov": {"evidence_ref": ids.new("ev")}},
            }],
        }],
    }
    restricted_content = {
        "id": f_restricted,
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "classification": "restricted",
        "notice_type": "tender",
        "observed_at": "2026-11-20T05:00:00Z",
        "recorded_at": "2026-11-20T05:05:00Z",
        "buyer": {"name_raw": "不应回填的非公开单位", "prov": {"evidence_ref": ids.new("ev")}},
    }

    with psycopg.connect(dom_dsn) as conn:
        for fid, content, tag in (
            (f_public, public_content, f"public:{src_id}"),
            (f_restricted, restricted_content, "restricted:internal"),
        ):
            conn.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                (fid, src_id, f"notice:{fid}"),
            )
            conn.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                (fid, json.dumps(content, ensure_ascii=False), "sha256:" + "a" * 64, ids.new("snp"), ids.new("exr"), json.dumps([tag]), obs, obs),
            )
        conn.commit()

    dom_db = db.Database(dom_dsn)
    ent_db = db.Database(ent_dsn)
    try:
        with reqctx.use(reqctx.service("org-backfill-test")):
            dry = backfill_org_profiles(dom_db, ent_db, batch_size=10, dry_run=True)
            assert dry["dry_run"] is True
            assert dry["scanned"] == 1
            assert dry["errors"] == 0
            assert dry["total_profiles"] == 0
            assert dry["total_mentions"] == 0

            run1 = backfill_org_profiles(dom_db, ent_db, batch_size=10, dry_run=False)
            assert run1["dry_run"] is False
            assert run1["scanned"] == 1
            assert run1["errors"] == 0
            assert run1["total_profiles"] == 2
            assert run1["total_mentions"] == 2

            # Idempotent re-run must keep counts identical with zero duplicate mentions.
            run2 = backfill_org_profiles(dom_db, ent_db, batch_size=10, dry_run=False)
            assert run2["errors"] == 0
            assert run2["total_profiles"] == 2
            assert run2["total_mentions"] == 2

            # Seed one junk org mention/profile plus a second missing public notice, test --purge-junk & --only-missing.
            with ent_db.tx() as econn:
                econn.execute(
                    text("""
                        INSERT INTO ent_public_org_mentions(
                            fact_id, fact_version, source_id, role, name_raw, name_norm,
                            uscc, evidence_ref, field_path, observed_at, recorded_at
                        ) VALUES (
                            :fid, 1, :src, 'candidate', '第二中标候选人', '第二中标候选人',
                            NULL, :ev, '/lots/0/candidates/0', :obs, :obs
                        )
                    """),
                    {"fid": f_public, "src": src_id, "ev": ids.new("ev"), "obs": obs},
                )
                econn.execute(
                    text("""
                        INSERT INTO ent_public_org_profiles(
                            profile_key, identity_basis, display_name, name_norm, uscc,
                            mention_count, award_count, buyer_count, first_seen_at, last_seen_at, public_org_id
                        ) VALUES (
                            'name:第二中标候选人', 'name_only', '第二中标候选人', '第二中标候选人', NULL,
                            1, 0, 0, :obs, :obs, :oid
                        )
                    """),
                    {"obs": obs, "oid": ids.new("org")},
                )
            purged = purge_junk_org_data(ent_db, dry_run=False)
            assert purged["purged_mentions"] == 1
            assert purged["purged_profiles"] == 1

            f_missing = ids.new("ntc")
            missing_content = {
                "id": f_missing,
                "version": 1,
                "classification": "public",
                "notice_type": "tender",
                "observed_at": "2026-11-21T05:00:00Z",
                "recorded_at": "2026-11-21T05:05:00Z",
                "buyer": {"name_raw": "浙江省肿瘤医院", "prov": {"evidence_ref": ids.new("ev")}},
            }
            with psycopg.connect(dom_dsn) as conn:
                conn.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                    (f_missing, src_id, f"notice:{f_missing}"),
                )
                conn.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                    (f_missing, json.dumps(missing_content, ensure_ascii=False), "sha256:" + "b" * 64, ids.new("snp"), ids.new("exr"), json.dumps([f"public:{src_id}"]), obs, obs),
                )
                conn.commit()
            delta = backfill_org_profiles(dom_db, ent_db, batch_size=10, dry_run=False, only_missing=True)
            assert delta["errors"] == 0
            assert delta["mentions_written"] == 1
            assert delta["total_profiles"] == 3

        with reqctx.use(reqctx.service("org-backfill-verify")), ent_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(text("SELECT display_name, public_org_id FROM ent_public_org_profiles")).all()
            assert {r[0] for r in rows} == {"杭州市生态环境局", "聚光科技(杭州)股份有限公司", "浙江省肿瘤医院"}
            for _, oid in rows:
                assert ORG_ID_RE.fullmatch(oid)

        # Wave 13D: --rebuild prunes legacy fact_version<current rows + orphaned profiles,
        # and isolates a single bad notice inside a batch while reporting error_samples and exit 1.
        f_orphan = ids.new("ntc")
        with reqctx.use(reqctx.service("org-backfill-seed-stale")), ent_db.tx() as econn:
            econn.execute(
                text("""
                    INSERT INTO ent_public_org_mentions(
                        fact_id, fact_version, source_id, role, name_raw, name_norm,
                        uscc, evidence_ref, field_path, observed_at, recorded_at
                    ) VALUES
                    (:fid, 1, :src, 'buyer', '历史残留旧版本机构', '历史残留旧版本机构', NULL, :ev1, '/buyer', :obs, :obs),
                    (:fid, 2, :src, 'buyer', '杭州市生态环境局', '杭州市生态环境局', NULL, :ev2, '/buyer', :obs, :obs)
                """),
                {"fid": f_orphan, "src": src_id, "ev1": ids.new("ev"), "ev2": ids.new("ev"), "obs": obs},
            )
            econn.execute(
                text("""
                    INSERT INTO ent_public_org_profiles(
                        profile_key, identity_basis, display_name, name_norm, uscc,
                        mention_count, award_count, buyer_count, first_seen_at, last_seen_at, public_org_id
                    ) VALUES (
                        'name:历史残留旧版本机构', 'name_only', '历史残留旧版本机构', '历史残留旧版本机构', NULL,
                        1, 0, 1, :obs, :obs, :oid
                    )
                """),
                {"obs": obs, "oid": ids.new("org")},
            )

        with reqctx.use(reqctx.service("org-backfill-rebuild")):
            reb = backfill_org_profiles(dom_db, ent_db, batch_size=10, rebuild=True)
            assert reb["errors"] == 0
            assert reb["pruned_stale_mentions"] >= 1
            assert reb["purged_orphans"] >= 1

        f_bad = ids.new("ntc")
        f_good_after = ids.new("ntc")
        good_after_content = {
            "id": f_good_after,
            "version": 1,
            "classification": "public",
            "notice_type": "tender",
            "observed_at": "2026-11-22T05:00:00Z",
            "recorded_at": "2026-11-22T05:05:00Z",
            "buyer": {"name_raw": "隔离批次验证单位有限公司", "prov": {"evidence_ref": ids.new("ev")}},
        }
        with psycopg.connect(dom_dsn) as conn:
            for fid, payload in ((f_bad, {"id": f_bad, "version": 1, "classification": "public"}), (f_good_after, good_after_content)):
                conn.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                    (fid, src_id, f"notice:{fid}"),
                )
                conn.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                    (fid, json.dumps(payload, ensure_ascii=False), "sha256:" + "c" * 64, ids.new("snp"), ids.new("exr"), json.dumps([f"public:{src_id}"]), obs, obs),
                )
            conn.commit()

        from miaoqia.runtime_data import org_backfill as org_backfill_mod

        with reqctx.use(reqctx.service("org-backfill-bad")):
            bad_res = backfill_org_profiles(dom_db, ent_db, batch_size=10, rebuild=False)
            assert bad_res["errors"] == 1
            assert len(bad_res["error_samples"]) == 1
            assert bad_res["error_samples"][0]["fact_id"] == f_bad

        with reqctx.use(reqctx.service("org-backfill-bad-cli")):
            prev_dom = os.environ.get("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN")
            prev_ent = os.environ.get("MIAOQIA_ENTITY_GRAPH_DB_DSN")
            os.environ["MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN"] = dom_dsn
            os.environ["MIAOQIA_ENTITY_GRAPH_DB_DSN"] = ent_dsn
            try:
                assert org_backfill_mod.main(["--batch-size", "10"]) == 1
            finally:
                if prev_dom is None:
                    os.environ.pop("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN", None)
                else:
                    os.environ["MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN"] = prev_dom
                if prev_ent is None:
                    os.environ.pop("MIAOQIA_ENTITY_GRAPH_DB_DSN", None)
                else:
                    os.environ["MIAOQIA_ENTITY_GRAPH_DB_DSN"] = prev_ent

        with reqctx.use(reqctx.service("org-backfill-verify2")), ent_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            names = set(conn.execute(text("SELECT display_name FROM ent_public_org_profiles")).scalars().all())
            assert "隔离批次验证单位有限公司" in names
            assert "历史残留旧版本机构" not in names

        # Wave 13E: targeted --fact-ids --rebuild re-harvests specific notices and purges their orphaned stale profiles
        f_tgt = ids.new("ntc")
        tgt_content = {
            "id": f_tgt,
            "version": 1,
            "classification": "public",
            "notice_type": "tender",
            "observed_at": "2026-11-22T06:00:00Z",
            "recorded_at": "2026-11-22T06:05:00Z",
            "buyer": {"name_raw": "定向重建采购局", "prov": {"evidence_ref": ids.new("ev")}},
        }
        with psycopg.connect(dom_dsn) as conn:
            conn.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                (f_tgt, src_id, f"notice:{f_tgt}"),
            )
            conn.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                (f_tgt, json.dumps(tgt_content, ensure_ascii=False), "sha256:" + "d" * 64, ids.new("snp"), ids.new("exr"), json.dumps([f"public:{src_id}"]), obs, obs),
            )
            conn.commit()
        with reqctx.use(reqctx.service("org-backfill-seed-target-orphan")), ent_db.tx() as econn:
            econn.execute(
                text("""
                    INSERT INTO ent_public_org_mentions(
                        fact_id, fact_version, source_id, role, name_raw, name_norm,
                        uscc, evidence_ref, field_path, observed_at, recorded_at
                    ) VALUES (
                        :fid, 1, :src, 'buyer', '定向待清理脏名 5 地址:测试路1号', '定向待清理脏名 5 地址:测试路1号',
                        NULL, :ev, '/buyer', :obs, :obs
                    )
                """),
                {"fid": f_tgt, "src": src_id, "ev": ids.new("ev"), "obs": obs},
            )
            econn.execute(
                text("""
                    INSERT INTO ent_public_org_profiles(
                        profile_key, identity_basis, display_name, name_norm, uscc,
                        mention_count, award_count, buyer_count, first_seen_at, last_seen_at, public_org_id
                    ) VALUES (
                        'name:定向待清理脏名 5 地址:测试路1号', 'name_only', '定向待清理脏名 5 地址:测试路1号', '定向待清理脏名 5 地址:测试路1号', NULL,
                        1, 0, 1, :obs, :obs, :oid
                    )
                """),
                {"obs": obs, "oid": ids.new("org")},
            )
        with reqctx.use(reqctx.service("org-backfill-target-rebuild")):
            tgt_res = backfill_org_profiles(dom_db, ent_db, batch_size=10, rebuild=True, fact_ids=[f_tgt])
            assert tgt_res["errors"] == 0
            assert tgt_res["scanned"] == 1
        with reqctx.use(reqctx.service("org-backfill-verify3")), ent_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            names3 = set(conn.execute(text("SELECT display_name FROM ent_public_org_profiles")).scalars().all())
            assert "定向重建采购局" in names3
            assert "定向待清理脏名 5 地址:测试路1号" not in names3
    finally:
        dom_db.close()
        ent_db.close()
