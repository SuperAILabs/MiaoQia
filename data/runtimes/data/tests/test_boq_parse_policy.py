"""Tests for attachment admission policy and common-template circuit breaker in mq-boq-parse."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import random
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from miaoqia import domain_intelligence, evidence
from miaoqia.kernel import db, ids, reqctx
from miaoqia.kernel.objectstore import FilesystemObjectStore
from miaoqia.runtime_data.boq_parse import run_boq_parse_batch


def _db_url(admin: str, user: str, dbname: str) -> str:
    u = urlsplit(admin)
    return urlunsplit((u.scheme, f"{user}:pw@{u.hostname}:{u.port or 5432}", f"/{dbname}", u.query, ""))


def test_boq_parse_skips_blocked_policy_and_common_templates(tmp_path):
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    created: list[str] = []

    def make_db():
        name = f"boqp{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
            c.execute(f"CREATE ROLE {name}_app LOGIN PASSWORD 'pw' NOBYPASSRLS")
            c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
        with psycopg.connect(_db_url(admin, f"{name}_owner", name), autocommit=True) as c:
            c.execute(f"GRANT USAGE ON SCHEMA public TO {name}_app")
            c.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {name}_app")
            c.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {name}_app")
        created.append(name)
        return {"owner": _db_url(admin, f"{name}_owner", name), "app": _db_url(admin, f"{name}_app", name)}

    try:
        dom = make_db()
        evd = make_db()
        db.migrate(dom["owner"], domain_intelligence.MIGRATIONS)
        db.migrate(evd["owner"], evidence.MIGRATIONS)
        store = FilesystemObjectStore(tmp_path / "obj")
        now = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)
        common_sha = hashlib.sha256(b"common-template").hexdigest()
        manual_sha = hashlib.sha256(b"manual-pdf").hexdigest()
        zip_sha = hashlib.sha256(b"zip-bytes").hexdigest()
        store.put(f"raw/{common_sha}", b"common-template")
        store.put(f"raw/{manual_sha}", b"manual-pdf")
        store.put(f"raw/{zip_sha}", b"zip-bytes")

        snps = [ids.new("snp") for _ in range(5)]
        ntc_id = ids.new("ntc")
        exr_id = ids.new("exr")
        with psycopg.connect(evd["owner"]) as ec:
            for idx, snp in enumerate(snps):
                ec.execute(
                    "INSERT INTO evd_snapshots(id, source_id, source_key, seq, normalized_hash, raw_sha256, artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at) "
                    "VALUES (%s, 'anhui-ggzy-construction', %s, 1, 'sha256:" + ("1" * 64) + "', 'sha256:" + ("2" * 64) + "', 'raw/doc', 'normalized/doc', 'text/html', 'doc.html@1.0.0', '[\"public:anhui-ggzy-construction\"]'::jsonb, %s)",
                    (snp, f"k{idx}", now),
                )
                receipts = [
                    {"part_key": "common", "name": "规格书.pdf", "status": "available", "artifact_ref": f"raw/{common_sha}", "content_hash": f"sha256:{common_sha}", "media_type": "application/pdf"},
                ]
                if idx == 0:
                    receipts.extend([
                        {"part_key": "manual", "name": "供应商操作手册.pdf", "status": "available", "artifact_ref": f"raw/{manual_sha}", "content_hash": f"sha256:{manual_sha}", "media_type": "application/pdf"},
                        {"part_key": "zip", "name": "图纸.zip", "status": "available", "artifact_ref": f"raw/{zip_sha}", "content_hash": f"sha256:{zip_sha}", "media_type": "application/zip"},
                    ])
                ec.execute(
                    "INSERT INTO evd_snapshot_attachments(snapshot_id, receipts) VALUES (%s, %s::jsonb)",
                    (snp, json.dumps(receipts, ensure_ascii=False)),
                )
            ec.commit()

        with psycopg.connect(dom["owner"]) as dc:
            dc.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', 'anhui-ggzy-construction', 'k0', 0, 1)",
                (ntc_id,),
            )
            dc.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:anhui-ggzy-construction\"]'::jsonb, %s, %s)",
                (ntc_id, json.dumps({"id": ntc_id, "version": 1, "notice_type": "award", "title": {"value": "测试中标公告"}, "observed_at": now.isoformat()}), "sha256:" + "0" * 64, snps[0], exr_id, now, now),
            )
            dc.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, title, published_at, published_at_source, published_at_estimated, observed_at, first_observed_at, recorded_at, region_code, categories) "
                "VALUES (%s, 1, 'anhui-ggzy-construction', 'award', '测试中标公告', %s, 'notice_body', false, %s, %s, %s, '340100', '{}'::text[])",
                (ntc_id, now, now, now, now),
            )
            dc.commit()

        dom_db = db.Database(dom["app"], pool_size=1)
        evd_db = db.Database(evd["app"], pool_size=1)
        try:
            with reqctx.use(reqctx.service("test-boq-policy")):
                stats = run_boq_parse_batch(
                    dom_db=dom_db,
                    evd_db=evd_db,
                    store=store,
                    allow_llm=False,
                    limit=10,
                )
            assert stats["attachments_seen"] == 3
            assert stats["skipped_blocked_policy"] == 2
            assert stats["skipped_common_template"] == 1
            assert stats["parsed_deterministic"] == 0
            assert stats["llm_calls_used"] == 0
        finally:
            dom_db.close()
            evd_db.close()
    finally:
        for dbname in created:
            try:
                with psycopg.connect(admin, autocommit=True) as c:
                    c.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                        (dbname,),
                    )
                    c.execute(f"DROP DATABASE IF EXISTS {dbname}")
                    c.execute(f"DROP ROLE IF EXISTS {dbname}_app")
                    c.execute(f"DROP ROLE IF EXISTS {dbname}_owner")
            except Exception:
                pass
