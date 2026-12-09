"""Real-PostgreSQL test for streaming cross-DB temporal & source_url backfill."""
from __future__ import annotations

from datetime import date, datetime, timezone
import os
import random
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from miaoqia import acquisition, domain_intelligence, evidence
from miaoqia.kernel import db, ids
from miaoqia.runtime_data.backfill_temporal_and_urls import backfill_temporal_and_urls


def _admin_dsn(admin: str, user: str, dbname: str) -> str:
    u = urlsplit(admin)
    return urlunsplit((u.scheme, f"{user}:pw@{u.hostname}:{u.port or 5432}", f"/{dbname}", u.query, ""))


@pytest.fixture
def three_dbs():
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    created = []

    def make():
        name = f"bft{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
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
        acq, evd, dom = make(), make(), make()
        db.migrate(acq["owner"], acquisition.MIGRATIONS)
        db.migrate(evd["owner"], evidence.MIGRATIONS)
        db.migrate(dom["owner"], domain_intelligence.MIGRATIONS)
        yield acq["app"], evd["app"], dom["app"]
    finally:
        for name in created:
            with psycopg.connect(admin, autocommit=True) as c:
                c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
                c.execute(f"DROP ROLE IF EXISTS {name}_owner")
                c.execute(f"DROP ROLE IF EXISTS {name}_app")


def test_streaming_backfill_upgrades_portal_list_and_live_url(three_dbs):
    acq_dsn, evd_dsn, dom_dsn = three_dbs
    src_id = "anhui-ggzy-construction"
    nkey = "nk-phase1-backfill"
    url = "https://ggzy.ah.gov.cn/detail/nk-phase1-backfill"
    obs_acq = datetime(2026, 11, 10, 6, 30, tzinfo=timezone.utc)
    obs_later = datetime(2026, 11, 12, 8, 0, tzinfo=timezone.utc)
    fact_id = ids.new("ntc")
    snp_id = ids.new("snp")
    exr_id = ids.new("exr")

    with psycopg.connect(acq_dsn) as acq:
        fp = "sha256:" + "c" * 64
        digest = "sha256:" + "a" * 64
        acq.execute("INSERT INTO acq_sources(source_id, handler, access) VALUES (%s, 'h', '{}')", (src_id,))
        (att_id,) = acq.execute(
            "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, outcome, duration_ms, attempted_at) "
            "VALUES (%s, %s, 'GET', %s, 'ok', 10, %s) RETURNING id",
            (src_id, fp, url, obs_acq),
        ).fetchone()
        (art_id,) = acq.execute(
            "INSERT INTO acq_raw_artifacts(source_id, source_key, content_hash, artifact_ref, media_type, size_bytes, source_url, request_fingerprint, fetched_at) "
            "VALUES (%s, %s, %s, %s, 'text/html', 100, %s, %s, %s) RETURNING id",
            (src_id, nkey, digest, "raw/" + "a" * 64, url, fp, obs_acq),
        ).fetchone()
        acq.execute(
            "INSERT INTO acq_source_observations(source_id, notice_key, version, artifact_id, attempt_id, source_url, published_on, observed_at, channel) "
            "VALUES (%s, %s, 1, %s, %s, %s, %s, %s, 'ch')",
            (src_id, nkey, art_id, att_id, url, date(2026, 11, 9), obs_acq),
        )
        acq.commit()

    with psycopg.connect(evd_dsn) as evd:
        evd.execute(
            "INSERT INTO evd_live_observations(source_id, notice_key, version, stream_key) VALUES (%s, %s, 1, %s)",
            (src_id, nkey, f"notice:{nkey}"),
        )
        evd.commit()

    with psycopg.connect(dom_dsn) as dom:
        content = f'{{"id": "{fact_id}"}}'
        dom.execute(
            "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
            "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
            (fact_id, src_id, f"notice:{nkey}"),
        )
        dom.execute(
            "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
            "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
            (fact_id, content, "sha256:" + "b" * 64, snp_id, exr_id, f'["public:{src_id}"]', obs_later, obs_later),
        )
        dom.execute(
            "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, title, published_at, published_at_source, published_at_estimated, first_observed_at, observed_at, recorded_at) "
            "VALUES (%s, 1, %s, 'tender', '无日期公告', %s, 'observed_fallback', true, %s, %s, %s)",
            (fact_id, src_id, obs_later, obs_later, obs_later, obs_later),
        )
        dom.commit()

    stats = backfill_temporal_and_urls(acq_dsn, evd_dsn, dom_dsn, batch_size=2)
    assert stats["scanned"] == 1
    assert stats["evd_updated"] == 1
    assert stats["dom_upgraded_portal_list"] == 1
    assert stats["dom_first_obs_tightened"] == 1

    with psycopg.connect(evd_dsn) as evd:
        pub_on, src_url = evd.execute(
            "SELECT published_on, source_url FROM evd_live_observations WHERE source_id=%s AND notice_key=%s",
            (src_id, nkey),
        ).fetchone()
        assert pub_on == date(2026, 11, 9)
        assert src_url == url

    with psycopg.connect(dom_dsn) as dom:
        pub_at, pub_src, pub_est, first_obs = dom.execute(
            "SELECT published_at, published_at_source, published_at_estimated, first_observed_at "
            "FROM dom_proc_notices_current WHERE fact_id=%s",
            (fact_id,),
        ).fetchone()
        assert pub_src == "portal_list"
        assert pub_est is False
        assert pub_at == datetime(2026, 11, 8, 16, 0, tzinfo=timezone.utc)
        assert first_obs == obs_acq


def test_backfill_clamps_future_notice_body_published_at_to_first_observed_at(three_dbs):
    acq_dsn, evd_dsn, dom_dsn = three_dbs
    src_id = "crccep-bidding-mat"
    nkey = "nk-future-clamp"
    nkey_ok = "nk-valid-v2"
    url = "https://bidding.example.com/detail/nk-future-clamp"
    url_ok = "https://bidding.example.com/detail/nk-valid-v2"
    obs_first = datetime(2026, 12, 4, 8, 55, tzinfo=timezone.utc)
    obs_v2 = datetime(2026, 12, 5, 19, 0, tzinfo=timezone.utc)
    bad_pub = datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc)
    valid_v2_pub = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
    fact_id = ids.new("ntc")
    fact_ok_id = ids.new("ntc")
    snp_id = ids.new("snp")
    exr_id = ids.new("exr")

    with psycopg.connect(acq_dsn) as acq:
        acq.execute("INSERT INTO acq_sources(source_id, handler, access) VALUES (%s, 'h', '{}')", (src_id,))
        for nk, u, ch in ((nkey, url, "d"), (nkey_ok, url_ok, "a")):
            fp = "sha256:" + ch * 64
            digest = "sha256:" + ("e" if ch == "d" else "b") * 64
            (att_id,) = acq.execute(
                "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, outcome, duration_ms, attempted_at) "
                "VALUES (%s, %s, 'GET', %s, 'ok', 10, %s) RETURNING id",
                (src_id, fp, u, obs_first),
            ).fetchone()
            (art_id,) = acq.execute(
                "INSERT INTO acq_raw_artifacts(source_id, source_key, content_hash, artifact_ref, media_type, size_bytes, source_url, request_fingerprint, fetched_at) "
                "VALUES (%s, %s, %s, %s, 'text/html', 100, %s, %s, %s) RETURNING id",
                (src_id, nk, digest, "raw/" + digest.split(":")[1], u, fp, obs_first),
            ).fetchone()
            acq.execute(
                "INSERT INTO acq_source_observations(source_id, notice_key, version, artifact_id, attempt_id, source_url, published_on, observed_at, channel) "
                "VALUES (%s, %s, 1, %s, %s, %s, NULL, %s, 'ch')",
                (src_id, nk, art_id, att_id, u, obs_first),
            )
        acq.commit()

    with psycopg.connect(evd_dsn) as evd:
        for nk in (nkey, nkey_ok):
            evd.execute(
                "INSERT INTO evd_live_observations(source_id, notice_key, version, stream_key) VALUES (%s, %s, 1, %s)",
                (src_id, nk, f"notice:{nk}"),
            )
        evd.commit()

    with psycopg.connect(dom_dsn) as dom:
        for fid, nk, pub, title in (
            (fact_id, nkey, bad_pub, "未来日期夹断测试"),
            (fact_ok_id, nkey_ok, valid_v2_pub, "有效v2时间保留测试"),
        ):
            content = f'{{"id": "{fid}"}}'
            dom.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 2)",
                (fid, src_id, f"notice:{nk}"),
            )
            dom.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 2, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                (fid, content, "sha256:" + ("f" if fid == fact_id else "c") * 64, snp_id, exr_id, f'["public:{src_id}"]', obs_v2, obs_v2),
            )
            dom.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, title, published_at, published_at_source, published_at_estimated, first_observed_at, observed_at, recorded_at) "
                "VALUES (%s, 2, %s, 'tender', %s, %s, 'notice_body', false, %s, %s, %s)",
                (fid, src_id, title, pub, obs_first, obs_v2, obs_v2),
            )
        dom.commit()

    backfill_temporal_and_urls(acq_dsn, evd_dsn, dom_dsn, batch_size=2)
    with psycopg.connect(dom_dsn) as dom:
        pub_at, pub_src, pub_est = dom.execute(
            "SELECT published_at, published_at_source, published_at_estimated "
            "FROM dom_proc_notices_current WHERE fact_id=%s",
            (fact_id,),
        ).fetchone()
        assert pub_at == obs_first
        assert pub_src == "observed_fallback"
        assert pub_est is True

        ok_pub, ok_src, ok_est, ok_first = dom.execute(
            "SELECT published_at, published_at_source, published_at_estimated, first_observed_at "
            "FROM dom_proc_notices_current WHERE fact_id=%s",
            (fact_ok_id,),
        ).fetchone()
        assert ok_pub == valid_v2_pub
        assert ok_src == "notice_body"
        assert ok_est is False
        assert ok_first == obs_first
