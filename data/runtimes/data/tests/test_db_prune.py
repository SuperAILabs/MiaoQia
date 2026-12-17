"""Real-PostgreSQL tests for fail-closed bloat pruning CLI (`mq-db-prune`)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from miaoqia import domain_intelligence, evidence
from miaoqia.kernel import ids
from miaoqia.kernel import db
from miaoqia.runtime_data.db_prune import main as cli_main, run_db_prune

REPO = Path(__file__).resolve().parents[4]
PUBLIC_MIGRATIONS = REPO / "services" / "subsystems" / "search" / "publicmigrations"


def _db_url(admin: str, user: str, dbname: str) -> str:
    u = urlsplit(admin)
    return urlunsplit((u.scheme, f"{user}:pw@{u.hostname}:{u.port or 5432}", f"/{dbname}", u.query, ""))


@pytest.fixture
def prune_dbs():
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    created: list[str] = []

    def make() -> dict[str, str]:
        name = f"prn{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
            c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
        created.append(name)
        return {"name": name, "owner": _db_url(admin, f"{name}_owner", name)}

    try:
        dom = make()
        evd = make()
        sea_pub = make()
        db.migrate(dom["owner"], domain_intelligence.MIGRATIONS)
        db.migrate(evd["owner"], evidence.MIGRATIONS)
        # Apply public search goose Up SQL directly to test real sea_public schema & FK constraints
        with psycopg.connect(sea_pub["owner"], autocommit=True) as c:
            for sql_file in sorted(PUBLIC_MIGRATIONS.glob("0*.sql")):
                up_sql = sql_file.read_text(encoding="utf-8").split("-- +goose Down")[0]
                up_sql = up_sql.replace("-- +goose Up", "").strip()
                c.execute(up_sql)
        yield {"dom": dom["owner"], "evd": evd["owner"], "sea_public": sea_pub["owner"]}
    finally:
        for dbname in created:
            try:
                with psycopg.connect(admin, autocommit=True) as c:
                    c.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                        (dbname,),
                    )
                    c.execute(f"DROP DATABASE IF EXISTS {dbname}")
                    c.execute(f"DROP ROLE IF EXISTS {dbname}_owner")
            except Exception:
                pass


def test_db_prune_fail_closed_invariants_real_pg(prune_dbs, tmp_path):
    now = datetime.now(timezone.utc)
    old_ts = now - timedelta(hours=120)
    fresh_ts = now - timedelta(hours=12)

    # 1. Seed kernel_outbox & kernel_inbox on dom DB
    with psycopg.connect(prune_dbs["dom"]) as c:
        c.execute(
            """
            INSERT INTO kernel_outbox(event_id, topic, partition_key, envelope, created_at, published_at)
            VALUES
              ('evt_old_pub', 't', 'p1', '{}'::jsonb, %s, %s),
              ('evt_fresh_pub', 't', 'p2', '{}'::jsonb, %s, %s),
              ('evt_old_pending', 't', 'p3', '{}'::jsonb, %s, NULL)
            """,
            (old_ts, old_ts, fresh_ts, fresh_ts, old_ts),
        )
        c.execute(
            """
            INSERT INTO kernel_inbox(consumer, event_id, processed_at)
            VALUES
              ('c1', 'inb_old', %s),
              ('c1', 'inb_fresh', %s)
            """,
            (old_ts, fresh_ts),
        )
        c.commit()

    # 2. Seed evd_cleaning_runs with non_procurement tombstone, active unchanged/skipped, error, and old version
    snp_np = ids.new("snp")
    snp_unchanged = ids.new("snp")
    snp_skipped = ids.new("snp")
    snp_old_cleaned = ids.new("snp")
    snp_old_err = ids.new("snp")
    snp_fresh_err = ids.new("snp")
    with psycopg.connect(prune_dbs["evd"]) as c:
        for idx, sid in enumerate((snp_np, snp_unchanged, snp_skipped, snp_old_cleaned, snp_old_err, snp_fresh_err), start=1):
            c.execute(
                """
                INSERT INTO evd_snapshots(
                    id, source_id, source_key, seq, normalized_hash, raw_sha256,
                    artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at
                )
                VALUES (
                    %s, 'shenzhen-ggzy', %s, %s, %s, %s,
                    'raw/doc', 'normalized/doc', 'text/html', 'doc.html@1.0.0', '["public:shenzhen-ggzy"]'::jsonb, %s
                )
                """,
                (sid, f"sk_{idx}", idx, "sha256:" + ("1" * 64), "sha256:" + ("2" * 64), old_ts),
            )
        c.execute(
            """
            INSERT INTO evd_cleaning_runs(snapshot_id, cleaner_version, run_mode, status, cleaned_at)
            VALUES
              (%s, 'llm@v1', 'dev', 'non_procurement', %s),
              (%s, 'llm@v2', 'dev', 'unchanged', %s),
              (%s, 'rule@v2', 'prod', 'skipped', %s),
              (%s, 'llm@v1', 'dev', 'cleaned', %s),
              (%s, 'llm@v2', 'dev', 'error', %s),
              (%s, 'llm@v2', 'dev', 'error', %s)
            """,
            (
                snp_np, old_ts,
                snp_unchanged, old_ts,
                snp_skipped, old_ts,
                snp_old_cleaned, old_ts,
                snp_old_err, old_ts,
                snp_fresh_err, fresh_ts,
            ),
        )
        c.commit()

    # 3. Seed sea_public_event & sea_public_delivery WITHOUT sealed generation first -> must FAIL CLOSED!
    old_iso = old_ts.isoformat().replace("+00:00", "Z")
    fresh_iso = fresh_ts.isoformat().replace("+00:00", "Z")
    with psycopg.connect(prune_dbs["sea_public"]) as c:
        for i in range(1, 5):
            ev_iso = old_iso if i <= 3 else fresh_iso
            c.execute(
                "INSERT INTO sea_public_event(event_id, envelope) VALUES (%s, %s::jsonb)",
                (f"ev_sp_{i}", json.dumps({"id": f"ev_sp_{i}", "time": ev_iso})),
            )
        # Map delivery offsets to seqs:
        # seq=1 -> offset=50 (eligible once safe)
        # seq=2 -> offset=120 (preserved by retained gen_old replay_start=100, keeps seq=2 via FK!)
        # seq=3 -> offset=250 (preserved by gen_new replay_start=200)
        # delivery row offset=40 with journal_seq=NULL (eligible once safe)
        c.execute(
            """
            INSERT INTO sea_public_delivery(topic, kafka_partition, kafka_offset, value_sha256, outcome, journal_seq)
            VALUES
              ('domain.facts', 0, 40, decode(repeat('aa', 32), 'hex'), 'skipped', NULL),
              ('domain.facts', 0, 50, decode(repeat('bb', 32), 'hex'), 'journaled', 1),
              ('domain.facts', 0, 120, decode(repeat('cc', 32), 'hex'), 'journaled', 2),
              ('domain.facts', 0, 250, decode(repeat('dd', 32), 'hex'), 'journaled', 3)
            """
        )
        c.commit()

    dsns = {"dom": prune_dbs["dom"], "evd": prune_dbs["evd"], "sea_public": prune_dbs["sea_public"]}

    # Dry-run first -> zero deletes across all DBs
    rep_dry = run_db_prune(db_dsns=dsns, active_cleaner_versions=("rule@v2",), execute=False)
    assert rep_dry["mode"] == "dry_run"
    assert rep_dry["summary"]["total_deleted"] == 0
    assert rep_dry["databases"]["dom"]["tables"]["kernel_outbox"]["eligible"] == 1
    assert rep_dry["databases"]["dom"]["tables"]["kernel_inbox"]["eligible"] == 1
    assert rep_dry["databases"]["evd"]["tables"]["evd_cleaning_runs"]["eligible"] == 2
    assert rep_dry["databases"]["sea_public"]["tables"]["sea_public_delivery"]["skipped_reason"] == "no_sealed_generation"

    # Fail closed on sea_public with no sealed generation even under --execute
    rep_fail_closed = run_db_prune(db_dsns={"sea_public": prune_dbs["sea_public"]}, execute=True)
    sp_fail = rep_fail_closed["databases"]["sea_public"]["tables"]
    assert sp_fail["sea_public_delivery"]["deleted"] == 0
    assert sp_fail["sea_public_delivery"]["skipped_reason"] == "no_sealed_generation"
    assert sp_fail["sea_public_event"]["deleted"] == 0

    # Add 2 sealed generations + unsealed in-progress gen with applied_seq=0 -> must STILL fail closed on sea_public!
    with psycopg.connect(prune_dbs["sea_public"]) as c:
        c.execute(
            """
            INSERT INTO sea_public_generation(name, basis, final_batch_digest, applied_seq)
            VALUES
              ('gen_old', '{"as_of":"2026-12-01T00:00:00Z","replay_start":{"domain.facts":{"0":100}}}'::jsonb, 'dig1', 3),
              ('gen_new', '{"as_of":"2026-12-10T00:00:00Z","replay_start":{"domain.facts":{"0":200}}}'::jsonb, 'dig2', 4),
              ('gen_wip', '{"as_of":"2026-12-15T00:00:00Z","replay_start":{"domain.facts":{"0":220}}}'::jsonb, '', 0)
            """
        )
        c.commit()
    rep_wip = run_db_prune(db_dsns={"sea_public": prune_dbs["sea_public"]}, execute=True)
    assert rep_wip["databases"]["sea_public"]["tables"]["sea_public_delivery"]["deleted"] == 0
    assert "generation_unapplied_seq:gen_wip" == rep_wip["databases"]["sea_public"]["tables"]["sea_public_delivery"]["skipped_reason"]

    # Remove gen_wip so retained generations [gen_new, gen_old] give min_replay_start=100, safe_applied_seq=3
    with psycopg.connect(prune_dbs["sea_public"]) as c:
        c.execute("DELETE FROM sea_public_generation WHERE name = 'gen_wip'")
        c.commit()

    rep_dry2 = run_db_prune(db_dsns={"sea_public": prune_dbs["sea_public"]}, execute=False)
    assert rep_dry2["databases"]["sea_public"]["tables"]["sea_public_delivery"]["eligible"] == 2

    # Execute via CLI (--json-out + VACUUM ANALYZE)
    out_json = tmp_path / "prune.json"
    rc = cli_main([
        "--execute",
        "--dom-dsn", prune_dbs["dom"],
        "--evd-dsn", prune_dbs["evd"],
        "--sea-public-dsn", prune_dbs["sea_public"],
        "--active-cleaner-versions", "rule@v2",
        "--json-out", str(out_json),
    ])
    assert rc == 0
    rep_exec = json.loads(out_json.read_text(encoding="utf-8"))
    assert rep_exec["databases"]["dom"]["tables"]["kernel_outbox"] == {"present": True, "eligible": 1, "deleted": 1, "vacuum": "ok"}
    assert rep_exec["databases"]["dom"]["tables"]["kernel_inbox"] == {"present": True, "eligible": 1, "deleted": 1, "vacuum": "ok"}
    assert rep_exec["databases"]["evd"]["tables"]["evd_cleaning_runs"]["deleted"] == 2
    assert rep_exec["databases"]["evd"]["tables"]["evd_cleaning_runs"]["vacuum"] == "ok"
    assert rep_exec["databases"]["sea_public"]["tables"]["sea_public_delivery"]["deleted"] == 2
    # Wait: seq=1 is eligible & deleted after offset=50 is gone; seq=2 stays because offset=120 kept by gen_old!
    assert rep_exec["databases"]["sea_public"]["tables"]["sea_public_event"]["deleted"] == 1

    with psycopg.connect(prune_dbs["dom"]) as c:
        remaining_outbox = sorted(r[0] for r in c.execute("SELECT event_id FROM kernel_outbox").fetchall())
        assert remaining_outbox == ["evt_fresh_pub", "evt_old_pending"]
        remaining_inbox = [r[0] for r in c.execute("SELECT event_id FROM kernel_inbox").fetchall()]
        assert remaining_inbox == ["inb_fresh"]

    with psycopg.connect(prune_dbs["evd"]) as c:
        rem_cr = sorted((r[0], r[1], r[2]) for r in c.execute("SELECT snapshot_id, cleaner_version, status FROM evd_cleaning_runs").fetchall())
        assert rem_cr == sorted([
            (snp_np, "llm@v1", "non_procurement"),
            (snp_unchanged, "llm@v2", "unchanged"),
            (snp_skipped, "rule@v2", "skipped"),
            (snp_fresh_err, "llm@v2", "error"),
        ])

    with psycopg.connect(prune_dbs["sea_public"]) as c:
        rem_offs = [r[0] for r in c.execute("SELECT kafka_offset FROM sea_public_delivery ORDER BY kafka_offset").fetchall()]
        assert rem_offs == [120, 250]
        rem_seqs = [r[0] for r in c.execute("SELECT seq FROM sea_public_event ORDER BY seq").fetchall()]
        assert rem_seqs == [2, 3, 4]


def test_db_prune_retains_delivery_for_fresh_event(prune_dbs):
    now = datetime.now(timezone.utc)
    old_iso = (now - timedelta(hours=120)).isoformat().replace("+00:00", "Z")
    fresh_iso = (now - timedelta(hours=12)).isoformat().replace("+00:00", "Z")

    with psycopg.connect(prune_dbs["sea_public"]) as c:
        # seq=1 is expired (>72h), seq=2 is fresh (<72h); both below replay_start=100 & applied_seq=10.
        c.execute(
            "INSERT INTO sea_public_event(event_id, envelope) VALUES (%s, %s::jsonb), (%s, %s::jsonb)",
            (
                "ev_expired",
                json.dumps({"id": "ev_expired", "time": old_iso}),
                "ev_fresh",
                json.dumps({"id": "ev_fresh", "time": fresh_iso}),
            ),
        )
        c.execute(
            """
            INSERT INTO sea_public_delivery(topic, kafka_partition, kafka_offset, value_sha256, outcome, journal_seq)
            VALUES
              ('domain.facts', 0, 50, decode(repeat('aa', 32), 'hex'), 'journaled', 1),
              ('domain.facts', 0, 60, decode(repeat('bb', 32), 'hex'), 'journaled', 2)
            """
        )
        c.execute(
            """
            INSERT INTO sea_public_generation(name, basis, final_batch_digest, applied_seq)
            VALUES
              ('gen_1', '{"as_of":"2026-12-01T00:00:00Z","replay_start":{"domain.facts":{"0":100}}}'::jsonb, 'dig1', 10),
              ('gen_2', '{"as_of":"2026-12-10T00:00:00Z","replay_start":{"domain.facts":{"0":200}}}'::jsonb, 'dig2', 12)
            """
        )
        c.commit()

    rep = run_db_prune(db_dsns={"sea_public": prune_dbs["sea_public"]}, execute=True)
    sp = rep["databases"]["sea_public"]["tables"]
    assert sp["sea_public_delivery"]["eligible"] == 1
    assert sp["sea_public_delivery"]["deleted"] == 1
    assert sp["sea_public_event"]["eligible"] == 1
    assert sp["sea_public_event"]["deleted"] == 1

    with psycopg.connect(prune_dbs["sea_public"]) as c:
        offs = [r[0] for r in c.execute("SELECT kafka_offset FROM sea_public_delivery ORDER BY kafka_offset").fetchall()]
        assert offs == [60]
        seqs = [r[0] for r in c.execute("SELECT seq FROM sea_public_event ORDER BY seq").fetchall()]
        assert seqs == [2]
        orphan_events = c.execute(
            "SELECT count(*) FROM sea_public_event e WHERE NOT EXISTS (SELECT 1 FROM sea_public_delivery d WHERE d.journal_seq = e.seq)"
        ).fetchone()[0]
        assert orphan_events == 0
