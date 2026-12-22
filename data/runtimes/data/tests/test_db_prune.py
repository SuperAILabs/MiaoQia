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
from miaoqia.runtime_data.heavy_disk_lock import HeavyDiskLockError, acquire_heavy_disk_lock

REPO = Path(__file__).resolve().parents[4]
PUBLIC_MIGRATIONS = REPO / "services" / "subsystems" / "search" / "publicmigrations"
KERNEL_SQL = REPO / "contracts" / "storage" / "kernel.sql"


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
        det = make()
        db.migrate(dom["owner"], domain_intelligence.MIGRATIONS)
        db.migrate(evd["owner"], evidence.MIGRATIONS)
        # Apply public search goose Up SQL directly to test real sea_public schema & FK constraints
        kernel_ddl = KERNEL_SQL.read_text(encoding="utf-8")
        with psycopg.connect(sea_pub["owner"], autocommit=True) as c:
            for sql_file in sorted(PUBLIC_MIGRATIONS.glob("0*.sql")):
                up_sql = sql_file.read_text(encoding="utf-8").split("-- +goose Down")[0]
                up_sql = up_sql.replace("-- +goose Up", "").strip()
                c.execute(up_sql)
            c.execute(kernel_ddl)
        with psycopg.connect(det["owner"], autocommit=True) as c:
            c.execute(kernel_ddl)
        yield {"dom": dom["owner"], "evd": evd["owner"], "sea_public": sea_pub["owner"], "det": det["owner"]}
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
    mid_ts = now - timedelta(hours=120)     # 5d: must NOT prune under 7d/14d/45d defaults
    outbox_old_ts = now - timedelta(hours=170)  # > 7d (168h)
    tenant_old_ts = now - timedelta(hours=340)  # > 14d (336h)
    public_old_ts = now - timedelta(hours=1085) # > 45d (1080h)
    fresh_ts = now - timedelta(hours=12)

    # 1. Seed kernel_outbox & kernel_inbox on dom (public: 7d outbox, 45d inbox) & det (platform: 7d outbox, 14d inbox)
    with psycopg.connect(prune_dbs["dom"]) as c:
        c.execute(
            """
            INSERT INTO kernel_outbox(event_id, topic, partition_key, envelope, created_at, published_at)
            VALUES
              ('evt_old_pub', 't', 'p1', '{}'::jsonb, %s, %s),
              ('evt_mid_pub', 't', 'p2', '{}'::jsonb, %s, %s),
              ('evt_fresh_pub', 't', 'p3', '{}'::jsonb, %s, %s),
              ('evt_old_pending', 't', 'p4', '{}'::jsonb, %s, NULL)
            """,
            (outbox_old_ts, outbox_old_ts, mid_ts, mid_ts, fresh_ts, fresh_ts, public_old_ts),
        )
        c.execute(
            """
            INSERT INTO kernel_inbox(consumer, event_id, processed_at)
            VALUES
              ('c1', 'inb_pub_old', %s),
              ('c1', 'inb_pub_340h_keep', %s),
              ('c1', 'inb_pub_fresh', %s)
            """,
            (public_old_ts, tenant_old_ts, fresh_ts),
        )
        c.commit()

    with psycopg.connect(prune_dbs["det"]) as c:
        c.execute(
            """
            INSERT INTO kernel_outbox(event_id, topic, partition_key, envelope, created_at, published_at)
            VALUES
              ('det_out_old', 't', 'p1', '{}'::jsonb, %s, %s),
              ('det_out_mid', 't', 'p2', '{}'::jsonb, %s, %s)
            """,
            (outbox_old_ts, outbox_old_ts, mid_ts, mid_ts),
        )
        c.execute(
            """
            INSERT INTO kernel_inbox(consumer, event_id, processed_at)
            VALUES
              ('c1', 'det_inb_old', %s),
              ('c1', 'det_inb_120h_keep', %s)
            """,
            (tenant_old_ts, mid_ts),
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
                (sid, f"sk_{idx}", idx, "sha256:" + ("1" * 64), "sha256:" + ("2" * 64), outbox_old_ts),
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
                snp_np, outbox_old_ts,
                snp_unchanged, outbox_old_ts,
                snp_skipped, outbox_old_ts,
                snp_old_cleaned, outbox_old_ts,
                snp_old_err, outbox_old_ts,
                snp_fresh_err, mid_ts,  # 120h (<168h) must NOT be pruned
            ),
        )
        c.commit()

    # 3. Seed sea_public_event, sea_public_delivery, and sea_public.kernel_inbox WITHOUT sealed generation first -> must FAIL CLOSED!
    old_iso = outbox_old_ts.isoformat().replace("+00:00", "Z")
    mid_iso = mid_ts.isoformat().replace("+00:00", "Z")
    with psycopg.connect(prune_dbs["sea_public"]) as c:
        c.execute(
            """
            INSERT INTO kernel_inbox(consumer, event_id, processed_at)
            VALUES ('sp', 'sp_inb_old', %s), ('sp', 'sp_inb_340h_keep', %s)
            """,
            (public_old_ts, tenant_old_ts),
        )
        for i in range(1, 5):
            ev_iso = old_iso if i <= 3 else mid_iso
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

    dsns = {"dom": prune_dbs["dom"], "evd": prune_dbs["evd"], "sea_public": prune_dbs["sea_public"], "det": prune_dbs["det"]}

    # Dry-run first -> zero deletes across all DBs
    rep_dry = run_db_prune(db_dsns=dsns, active_cleaner_versions=("rule@v2",), execute=False)
    assert rep_dry["mode"] == "dry_run"
    assert rep_dry["retention_hours"] == 168
    assert rep_dry["public_inbox_retention_hours"] == 1080
    assert rep_dry["tenant_inbox_retention_hours"] == 336
    assert rep_dry["summary"]["total_deleted"] == 0
    assert rep_dry["databases"]["dom"]["tables"]["kernel_outbox"]["eligible"] == 1
    assert rep_dry["databases"]["dom"]["tables"]["kernel_inbox"]["eligible"] == 1
    assert rep_dry["databases"]["det"]["tables"]["kernel_outbox"]["eligible"] == 1
    assert rep_dry["databases"]["det"]["tables"]["kernel_inbox"]["eligible"] == 1
    assert rep_dry["databases"]["evd"]["tables"]["evd_cleaning_runs"]["eligible"] == 2
    assert rep_dry["databases"]["sea_public"]["tables"]["kernel_inbox"]["eligible"] == 1
    assert rep_dry["databases"]["sea_public"]["tables"]["sea_public_delivery"]["skipped_reason"] == "no_sealed_generation"

    # Fail closed on sea_public delivery/event with no sealed generation even under --execute
    # (note sea_public.kernel_inbox already prunes expired 45d rows cleanly)
    rep_fail_closed = run_db_prune(db_dsns={"sea_public": prune_dbs["sea_public"]}, execute=True)
    sp_fail = rep_fail_closed["databases"]["sea_public"]["tables"]
    assert sp_fail["sea_public_delivery"]["deleted"] == 0
    assert sp_fail["sea_public_delivery"]["skipped_reason"] == "no_sealed_generation"
    assert sp_fail["sea_public_event"]["deleted"] == 0
    assert sp_fail["kernel_inbox"]["deleted"] == 1

    # Add 2 sealed generations + unsealed in-progress gen with OLDER as_of & applied_seq=0 -> STILL fail closed!
    with psycopg.connect(prune_dbs["sea_public"]) as c:
        c.execute(
            """
            INSERT INTO sea_public_generation(name, basis, final_batch_digest, applied_seq)
            VALUES
              ('gen_old', '{"as_of":"2026-12-01T00:00:00Z","replay_start":{"domain.facts":{"0":100}}}'::jsonb, 'dig1', 3),
              ('gen_new', '{"as_of":"2026-12-10T00:00:00Z","replay_start":{"domain.facts":{"0":200}}}'::jsonb, 'dig2', 4),
              ('gen_wip', '{"as_of":"2026-11-01T00:00:00Z","replay_start":{"domain.facts":{"0":220}}}'::jsonb, '', 0)
            """
        )
        c.commit()
    rep_wip = run_db_prune(db_dsns={"sea_public": prune_dbs["sea_public"]}, execute=True)
    assert rep_wip["databases"]["sea_public"]["tables"]["sea_public_delivery"]["deleted"] == 0
    assert "generation_unapplied_seq:gen_wip" == rep_wip["databases"]["sea_public"]["tables"]["sea_public_delivery"]["skipped_reason"]

    # Remove gen_wip so retained generations [gen_new, gen_old] give min_replay_start=100, safe_applied_seq=3
    # Also seed a second expired sea_public.kernel_inbox row so CLI run verifies it end-to-end.
    with psycopg.connect(prune_dbs["sea_public"]) as c:
        c.execute("DELETE FROM sea_public_generation WHERE name = 'gen_wip'")
        c.execute(
            "INSERT INTO kernel_inbox(consumer, event_id, processed_at) VALUES ('sp', 'sp_inb_old_2', %s)",
            (public_old_ts,),
        )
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
        "--det-dsn", prune_dbs["det"],
        "--active-cleaner-versions", "rule@v2",
        "--json-out", str(out_json),
    ])
    assert rc == 0
    rep_exec = json.loads(out_json.read_text(encoding="utf-8"))
    assert rep_exec["databases"]["dom"]["tables"]["kernel_outbox"] == {"present": True, "eligible": 1, "deleted": 1, "vacuum": "ok"}
    assert rep_exec["databases"]["dom"]["tables"]["kernel_inbox"] == {"present": True, "eligible": 1, "deleted": 1, "vacuum": "ok"}
    assert rep_exec["databases"]["det"]["tables"]["kernel_outbox"] == {"present": True, "eligible": 1, "deleted": 1, "vacuum": "ok"}
    assert rep_exec["databases"]["det"]["tables"]["kernel_inbox"] == {"present": True, "eligible": 1, "deleted": 1, "vacuum": "ok"}
    assert rep_exec["databases"]["evd"]["tables"]["evd_cleaning_runs"]["deleted"] == 2
    assert rep_exec["databases"]["evd"]["tables"]["evd_cleaning_runs"]["vacuum"] == "ok"
    assert rep_exec["databases"]["sea_public"]["tables"]["kernel_inbox"] == {"present": True, "eligible": 1, "deleted": 1, "vacuum": "ok"}
    assert rep_exec["databases"]["sea_public"]["tables"]["sea_public_delivery"]["deleted"] == 2
    # Wait: seq=1 is eligible & deleted after offset=50 is gone; seq=2 stays because offset=120 kept by gen_old!
    assert rep_exec["databases"]["sea_public"]["tables"]["sea_public_event"]["deleted"] == 1

    with psycopg.connect(prune_dbs["dom"]) as c:
        remaining_outbox = sorted(r[0] for r in c.execute("SELECT event_id FROM kernel_outbox").fetchall())
        assert remaining_outbox == ["evt_fresh_pub", "evt_mid_pub", "evt_old_pending"]
        remaining_inbox = sorted(r[0] for r in c.execute("SELECT event_id FROM kernel_inbox").fetchall())
        assert remaining_inbox == ["inb_pub_340h_keep", "inb_pub_fresh"]

    with psycopg.connect(prune_dbs["det"]) as c:
        assert [r[0] for r in c.execute("SELECT event_id FROM kernel_outbox").fetchall()] == ["det_out_mid"]
        assert [r[0] for r in c.execute("SELECT event_id FROM kernel_inbox").fetchall()] == ["det_inb_120h_keep"]

    with psycopg.connect(prune_dbs["evd"]) as c:
        rem_cr = sorted((r[0], r[1], r[2]) for r in c.execute("SELECT snapshot_id, cleaner_version, status FROM evd_cleaning_runs").fetchall())
        assert rem_cr == sorted([
            (snp_np, "llm@v1", "non_procurement"),
            (snp_unchanged, "llm@v2", "unchanged"),
            (snp_skipped, "rule@v2", "skipped"),
            (snp_fresh_err, "llm@v2", "error"),
        ])

    with psycopg.connect(prune_dbs["sea_public"]) as c:
        assert [r[0] for r in c.execute("SELECT event_id FROM kernel_inbox").fetchall()] == ["sp_inb_340h_keep"]
        rem_offs = [r[0] for r in c.execute("SELECT kafka_offset FROM sea_public_delivery ORDER BY kafka_offset").fetchall()]
        assert rem_offs == [120, 250]
        rem_seqs = [r[0] for r in c.execute("SELECT seq FROM sea_public_event ORDER BY seq").fetchall()]
        assert rem_seqs == [2, 3, 4]


def test_db_prune_retains_delivery_for_fresh_event(prune_dbs):
    now = datetime.now(timezone.utc)
    old_iso = (now - timedelta(hours=170)).isoformat().replace("+00:00", "Z")
    fresh_iso = (now - timedelta(hours=120)).isoformat().replace("+00:00", "Z")  # 120h < 168h default

    with psycopg.connect(prune_dbs["sea_public"]) as c:
        # seq=1 is expired (>168h), seq=2 is fresh (<168h); both below replay_start=100 & applied_seq=10.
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


def test_db_prune_protects_older_as_of_in_progress_and_shares_projection_lock(prune_dbs):
    """Stage 0A.2: unsealed in_progress gen with earlier as_of is protected and lock 714423091892431 fails closed."""
    now = datetime.now(timezone.utc)
    old_iso = (now - timedelta(hours=200)).isoformat().replace("+00:00", "Z")

    with psycopg.connect(prune_dbs["sea_public"]) as c:
        for i in range(1, 5):
            c.execute(
                "INSERT INTO sea_public_event(event_id, envelope) VALUES (%s, %s::jsonb)",
                (f"ev_p_{i}", json.dumps({"id": f"ev_p_{i}", "time": old_iso})),
            )
        c.execute(
            """
            INSERT INTO sea_public_delivery(topic, kafka_partition, kafka_offset, value_sha256, outcome, journal_seq)
            VALUES
              ('domain.facts', 0, 30, decode(repeat('11', 32), 'hex'), 'journaled', 1),
              ('domain.facts', 0, 90, decode(repeat('22', 32), 'hex'), 'journaled', 2),
              ('domain.facts', 0, 150, decode(repeat('33', 32), 'hex'), 'journaled', 3),
              ('domain.facts', 0, 250, decode(repeat('44', 32), 'hex'), 'journaled', 4)
            """
        )
        # gen_sealed has newer as_of (2026-12-10, replay_start=200, applied_seq=4).
        # gen_old_wip has EARLIER as_of (2026-11-01, replay_start=80, applied_seq=2), unsealed!
        c.execute(
            """
            INSERT INTO sea_public_generation(name, basis, final_batch_digest, applied_seq)
            VALUES
              ('gen_sealed', '{"as_of":"2026-12-10T00:00:00Z","replay_start":{"domain.facts":{"0":200}}}'::jsonb, 'dig_sealed', 4),
              ('gen_old_wip', '{"as_of":"2026-11-01T00:00:00Z","replay_start":{"domain.facts":{"0":80}}}'::jsonb, '', 2)
            """
        )
        c.commit()

    # 1) Competing holder of 714423091892431 forces fail-closed skip without deleting anything.
    with psycopg.connect(prune_dbs["sea_public"], autocommit=True) as locker:
        locker.execute("SELECT pg_advisory_lock(714423091892431)")
        try:
            rep_locked = run_db_prune(db_dsns={"sea_public": prune_dbs["sea_public"]}, execute=True)
            assert rep_locked["databases"]["sea_public"]["skipped_reason"] == "advisory_lock_held"
            assert rep_locked["summary"]["total_deleted"] == 0
        finally:
            locker.execute("SELECT pg_advisory_unlock(714423091892431)")

    # 2) Once unlocked, gen_old_wip protects offset 90 (>=80) and seq >= 2: ONLY offset 30 / seq 1 may be pruned!
    rep_ok = run_db_prune(db_dsns={"sea_public": prune_dbs["sea_public"]}, execute=True)
    sp = rep_ok["databases"]["sea_public"]["tables"]
    assert sp["sea_public_delivery"]["deleted"] == 1
    assert sp["sea_public_delivery"]["safe_applied_seq"] == 2
    assert sp["sea_public_event"]["deleted"] == 1

    with psycopg.connect(prune_dbs["sea_public"]) as c:
        offs = [r[0] for r in c.execute("SELECT kafka_offset FROM sea_public_delivery ORDER BY kafka_offset").fetchall()]
        assert offs == [90, 150, 250]
        seqs = [r[0] for r in c.execute("SELECT seq FROM sea_public_event ORDER BY seq").fetchall()]
        assert seqs == [2, 3, 4]


def test_db_prune_skips_sea_public_when_heavy_disk_lock_held(prune_dbs, tmp_path: Path):
    """Stage 0A Lock B: mq-db-prune skips sea_public_delivery/event fail-closed while heavy-disk lock is held."""
    with psycopg.connect(prune_dbs["sea_public"]) as c:
        c.execute(
            """
            INSERT INTO sea_public_event(event_id, envelope)
            VALUES ('ev_hd_1', '{"time":"2026-01-01T00:00:00Z"}'::jsonb)
            """
        )
        c.execute(
            """
            INSERT INTO sea_public_delivery(topic, kafka_partition, kafka_offset, value_sha256, outcome, journal_seq)
            VALUES ('domain.facts', 0, 10, decode(repeat('55', 32), 'hex'), 'journaled', 1)
            """
        )
        c.execute(
            """
            INSERT INTO sea_public_generation(name, basis, final_batch_digest, applied_seq)
            VALUES ('gen_sealed_1', '{"as_of":"2026-12-10T00:00:00Z","replay_start":{"domain.facts":{"0":100}}}'::jsonb, 'dig1', 20)
            """
        )
        c.commit()

    lock_path = tmp_path / "heavy-disk.lock"
    with acquire_heavy_disk_lock("mq-search-build", lock_path=lock_path):
        rep_locked = run_db_prune(
            db_dsns={"sea_public": prune_dbs["sea_public"]},
            execute=True,
            heavy_disk_lock_path=lock_path,
        )
        sp_locked = rep_locked["databases"]["sea_public"]["tables"]
        assert sp_locked["sea_public_delivery"]["skipped_reason"] == "heavy_disk_lock_held"
        assert sp_locked["sea_public_event"]["skipped_reason"] == "heavy_disk_lock_held"
        assert sp_locked["sea_public_delivery"]["heavy_disk_holder"]["owner"] == "mq-search-build"
        assert rep_locked["summary"]["total_deleted"] == 0

    with psycopg.connect(prune_dbs["sea_public"]) as c:
        assert c.execute("SELECT count(*) FROM sea_public_delivery").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM sea_public_event").fetchone()[0] == 1

    rep_ok = run_db_prune(
        db_dsns={"sea_public": prune_dbs["sea_public"]},
        execute=True,
        heavy_disk_lock_path=lock_path,
    )
    sp_ok = rep_ok["databases"]["sea_public"]["tables"]
    assert sp_ok["sea_public_delivery"]["deleted"] == 1
    assert sp_ok["sea_public_event"]["deleted"] == 1


def test_db_prune_gc_abandoned_generations_real_pg(prune_dbs, tmp_path: Path):
    """Stage 0A closure: --gc-abandoned-generations requires BOTH locks, preserves newer unsealed rows, and unblocks sea_public prune."""
    with psycopg.connect(prune_dbs["sea_public"]) as c:
        c.execute(
            """
            INSERT INTO sea_public_event(event_id, envelope)
            VALUES ('ev_gc_1', '{"time":"2026-01-01T00:00:00Z"}'::jsonb)
            """
        )
        c.execute(
            """
            INSERT INTO sea_public_delivery(topic, kafka_partition, kafka_offset, value_sha256, outcome, journal_seq)
            VALUES ('domain.facts', 0, 10, decode(repeat('66', 32), 'hex'), 'journaled', 1)
            """
        )
        c.execute(
            """
            INSERT INTO sea_public_generation(name, basis, final_batch_digest, applied_seq)
            VALUES
              ('gen_abandoned_1', '{"as_of":"2026-12-08T00:00:00Z","replay_start":{"domain.facts":{"0":50}}}'::jsonb, '', 0),
              ('gen_abandoned_2', '{"as_of":"2026-12-09T00:00:00Z","replay_start":{"domain.facts":{"0":60}}}'::jsonb, '', 0),
              ('gen_sealed_cur',  '{"as_of":"2026-12-10T00:00:00Z","replay_start":{"domain.facts":{"0":100}}}'::jsonb, 'dig_sealed', 10),
              ('gen_active_wip',  '{"as_of":"2026-12-11T00:00:00Z","replay_start":{"domain.facts":{"0":120}}}'::jsonb, '', 0)
            """
        )
        c.commit()

    lock_path = tmp_path / "heavy-disk.lock"

    # 1) Refuses fail-closed if heavy_disk_lock is held
    with acquire_heavy_disk_lock("mq-search-build", lock_path=lock_path):
        with pytest.raises(HeavyDiskLockError, match="mq-search-build"):
            run_db_prune(
                db_dsns={"sea_public": prune_dbs["sea_public"]},
                execute=True,
                heavy_disk_lock_path=lock_path,
                gc_abandoned_generations=True,
            )

    # 2) Skips if PG advisory lock 714423091892431 is held
    with psycopg.connect(prune_dbs["sea_public"], autocommit=True) as locker:
        locker.execute("SELECT pg_advisory_lock(714423091892431)")
        try:
            rep_pg_locked = run_db_prune(
                db_dsns={"sea_public": prune_dbs["sea_public"]},
                execute=True,
                heavy_disk_lock_path=lock_path,
                gc_abandoned_generations=True,
            )
            assert rep_pg_locked["databases"]["sea_public"]["skipped_reason"] == "advisory_lock_held"
        finally:
            locker.execute("SELECT pg_advisory_unlock(714423091892431)")

    # 3) Dry-run reports eligible older abandoned rows without deleting
    rep_dry = run_db_prune(
        db_dsns={"sea_public": prune_dbs["sea_public"]},
        execute=False,
        heavy_disk_lock_path=lock_path,
        gc_abandoned_generations=True,
    )
    gc_dry = rep_dry["databases"]["sea_public"]["gc_abandoned_generations"]
    assert gc_dry["eligible"] == 2
    assert gc_dry["deleted"] == 0
    assert gc_dry["generations"] == ["gen_abandoned_1", "gen_abandoned_2"]

    # 4) Execute deletes ONLY rows strictly older than latest sealed generation; preserves gen_active_wip!
    rep_exec = run_db_prune(
        db_dsns={"sea_public": prune_dbs["sea_public"]},
        execute=True,
        heavy_disk_lock_path=lock_path,
        gc_abandoned_generations=True,
    )
    gc_exec = rep_exec["databases"]["sea_public"]["gc_abandoned_generations"]
    assert gc_exec["deleted"] == 2
    assert rep_exec["databases"]["sea_public"]["tables"]["sea_public_delivery"]["skipped_reason"] == "generation_unapplied_seq:gen_active_wip"

    with psycopg.connect(prune_dbs["sea_public"]) as c:
        remaining_gens = [r[0] for r in c.execute("SELECT name FROM sea_public_generation ORDER BY name").fetchall()]
        assert remaining_gens == ["gen_active_wip", "gen_sealed_cur"]
        # Remove newer wip so sea_public pruning recovery can be verified via CLI
        c.execute("DELETE FROM sea_public_generation WHERE name = 'gen_active_wip'")
        c.execute(
            "INSERT INTO sea_public_generation(name, basis, final_batch_digest, applied_seq) "
            "VALUES ('gen_abandoned_3', '{\"as_of\":\"2026-12-09T12:00:00Z\",\"replay_start\":{\"domain.facts\":{\"0\":70}}}'::jsonb, '', 0)"
        )
        c.commit()

    rc = cli_main([
        "--execute",
        "--gc-abandoned-generations",
        "--sea-public-dsn", prune_dbs["sea_public"],
        "--heavy-disk-lock-path", str(lock_path),
    ])
    assert rc == 0
    with psycopg.connect(prune_dbs["sea_public"]) as c:
        assert [r[0] for r in c.execute("SELECT name FROM sea_public_generation").fetchall()] == ["gen_sealed_cur"]
        assert c.execute("SELECT count(*) FROM sea_public_delivery").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM sea_public_event").fetchone()[0] == 0


def test_db_prune_gw_batch_attempts_14d_real_pg():
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    name = f"prngw{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
        c.execute(f"CREATE ROLE {name}_app LOGIN PASSWORD 'pw'")
        c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
    owner_dsn = _db_url(admin, f"{name}_owner", name)
    try:
        kernel_ddl = KERNEL_SQL.read_text(encoding="utf-8")
        batch_sql_path = REPO / "services" / "subsystems" / "gateway" / "migrations" / "00001_batch_attempts.sql"
        batch_sql = batch_sql_path.read_text(encoding="utf-8").split("-- +goose Down")[0]
        batch_sql = batch_sql.replace("-- +goose Up", "").replace("-- +goose ENVSUB ON", "").replace("-- +goose ENVSUB OFF", "")
        batch_sql = batch_sql.replace("${MIAOQIA_DB_APP_ROLE}", f"{name}_app")
        with psycopg.connect(owner_dsn, autocommit=True) as c:
            c.execute(kernel_ddl)
            c.execute(batch_sql)
            now = datetime.now(timezone.utc)
            c.execute(
                """
                INSERT INTO gw_batch_attempts (tenant_id, actor, operation, request_key, fingerprint, created_at)
                VALUES
                  ('tnt_01JAAAAAAAAAAAAAAAAAAAAAAA', 'usr_1', 'objects_batch', 'key_old_14d_expired_01', repeat('a', 64), %s),
                  ('tnt_01JAAAAAAAAAAAAAAAAAAAAAAA', 'usr_1', 'evidence_resolve', 'key_fresh_recent_0001', repeat('b', 64), %s)
                """,
                (now - timedelta(hours=340), now - timedelta(hours=24)),
            )

        dry = run_db_prune(db_dsns={"gwy": owner_dsn}, execute=False)
        assert dry["databases"]["gwy"]["tables"]["gw_batch_attempts"]["eligible"] == 1
        assert dry["databases"]["gwy"]["tables"]["gw_batch_attempts"]["deleted"] == 0

        res = run_db_prune(db_dsns={"gwy": owner_dsn}, execute=True)
        assert res["databases"]["gwy"]["tables"]["gw_batch_attempts"]["deleted"] == 1
        with psycopg.connect(owner_dsn) as c:
            rem = [r[0] for r in c.execute("SELECT request_key FROM gw_batch_attempts").fetchall()]
            assert rem == ["key_fresh_recent_0001"]
    finally:
        try:
            with psycopg.connect(admin, autocommit=True) as c:
                c.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (name,),
                )
                c.execute(f"DROP DATABASE IF EXISTS {name}")
                c.execute(f"DROP ROLE IF EXISTS {name}_app")
                c.execute(f"DROP ROLE IF EXISTS {name}_owner")
        except Exception:
            pass


def test_db_prune_discovery_captures_dedup_and_refcount_real_pg(tmp_path: Path):
    """Expire duplicate or >48h finished-run discovery captures while protecting active runs and shared blobs."""
    from miaoqia import acquisition
    from miaoqia.kernel.objectstore import FilesystemObjectStore

    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    name = f"prna{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
        c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
    owner_dsn = _db_url(admin, f"{name}_owner", name)
    store = FilesystemObjectStore(tmp_path / "obj")
    try:
        db.migrate(owner_dsn, acquisition.MIGRATIONS)
        now = datetime.now(timezone.utc)
        old_ts = now - timedelta(hours=60)
        fresh_ts = now - timedelta(hours=2)
        h_dup = "a" * 64
        h_old = "b" * 64
        h_active = "c" * 64
        ref_shared = f"discovery/src-a/sha256/{h_dup}"
        ref_old = f"discovery/src-a/sha256/{h_old}"
        ref_active = f"discovery/src-a/sha256/{h_active}"
        store.put(ref_shared, b"shared-list-bytes")
        store.put(ref_old, b"old-list-bytes")
        store.put(ref_active, b"active-list-bytes")

        with psycopg.connect(owner_dsn) as c:
            c.execute("INSERT INTO acq_sources(source_id, handler, access) VALUES ('src-a', 'src-a@1', '{}'::jsonb)")
            r_old = c.execute(
                "INSERT INTO acq_collection_runs(source_id, window_start, window_end, max_pages, refetch, started_at, finished_at, report) "
                "VALUES ('src-a', '2026-12-01', '2026-12-01', 1, false, %s, %s, '{}'::jsonb) RETURNING id",
                (old_ts, old_ts),
            ).fetchone()[0]
            r_fresh = c.execute(
                "INSERT INTO acq_collection_runs(source_id, window_start, window_end, max_pages, refetch, started_at, finished_at, report) "
                "VALUES ('src-a', '2026-12-02', '2026-12-02', 1, false, %s, %s, '{}'::jsonb) RETURNING id",
                (fresh_ts, fresh_ts),
            ).fetchone()[0]
            r_active = c.execute(
                "INSERT INTO acq_collection_runs(source_id, window_start, window_end, max_pages, refetch, started_at, finished_at, report) "
                "VALUES ('src-a', '2026-12-03', '2026-12-03', 1, false, %s, NULL, NULL) RETURNING id",
                (old_ts,),
            ).fetchone()[0]

            def add_page(run_id, page_no, rhash, obj_ref):
                att_id = c.execute(
                    "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, run_id) "
                    "VALUES ('src-a', %s, 'GET', 'https://example.test/list', 200, 'ok', 10, %s) RETURNING id",
                    (f"sha256:{rhash}", run_id),
                ).fetchone()[0]
                c.execute(
                    "INSERT INTO acq_discovery_pages(attempt_id, run_id, channel, window_start, window_end, page, response_hash, refs, has_next, object_ref, expires_at) "
                    "VALUES (%s, %s, 'ch', '2026-12-01', '2026-12-01', %s, %s, '[{\"k\":\"1\"}]'::jsonb, false, %s, %s)",
                    (att_id, run_id, page_no, f"sha256:{rhash}", obj_ref, now + timedelta(days=5)),
                )
                return att_id

            # Duplicate older row shares ref_shared with fresh newest row -> row expires, blob MUST stay!
            a_dup_old = add_page(r_old, 1, h_dup, ref_shared)
            # Aged unique finished-run row -> row expires AND ref_old deleted!
            a_old_unique = add_page(r_old, 2, h_old, ref_old)
            # Fresh newest row -> kept unexpired!
            a_dup_new = add_page(r_fresh, 1, h_dup, ref_shared)
            # Unfinished active run (>48h) -> MUST NOT expire!
            a_active = add_page(r_active, 1, h_active, ref_active)
            c.commit()

        dry = run_db_prune(
            db_dsns={"acq": owner_dsn},
            prune_discovery_captures=True,
            discovery_max_age_hours=48,
            discovery_store=store,
            execute=False,
        )
        dp_dry = dry["databases"]["acq"]["tables"]["acq_discovery_pages"]
        assert dp_dry["eligible"] == 2
        assert dp_dry["unique_deletable_objects"] == 1
        assert dp_dry["protected_shared_objects"] == 1

        res = run_db_prune(
            db_dsns={"acq": owner_dsn},
            prune_discovery_captures=True,
            discovery_max_age_hours=48,
            discovery_store=store,
            execute=True,
            discovery_workers=2,
        )
        dp_res = res["databases"]["acq"]["tables"]["acq_discovery_pages"]
        assert dp_res["deleted"] == 2
        assert dp_res["objects_deleted"] == 1

        with pytest.raises(FileNotFoundError):
            store.get(ref_old)
        assert store.get(ref_shared) == b"shared-list-bytes"
        assert store.get(ref_active) == b"active-list-bytes"

        with psycopg.connect(owner_dsn) as c:
            rows_map = {
                r[0]: (r[1] is not None, r[2], r[3])
                for r in c.execute("SELECT attempt_id, expired_at, response_hash, refs FROM acq_discovery_pages").fetchall()
            }
            assert rows_map[a_dup_old][0] is True
            assert rows_map[a_old_unique][0] is True
            assert rows_map[a_dup_new][0] is False
            assert rows_map[a_active][0] is False
            # Audit metadata preserved intact
            assert rows_map[a_old_unique][1] == f"sha256:{h_old}"
            assert rows_map[a_old_unique][2] == [{"k": "1"}]
    finally:
        try:
            with psycopg.connect(admin, autocommit=True) as c:
                c.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (name,),
                )
                c.execute(f"DROP DATABASE IF EXISTS {name}")
                c.execute(f"DROP ROLE IF EXISTS {name}_owner")
        except Exception:
            pass


def test_db_prune_acq_process_logs_preserves_observations_and_discovery_real_pg(tmp_path: Path):
    """Prune only unreferenced finished-run attempts, download_starts, and request_tasks; restore trigger to 'O'."""
    from miaoqia import acquisition

    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    name = f"prnl{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
        c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
    owner_dsn = _db_url(admin, f"{name}_owner", name)
    try:
        db.migrate(owner_dsn, acquisition.MIGRATIONS)
        now = datetime.now(timezone.utc)
        old_ts = now - timedelta(hours=72)
        fresh_ts = now - timedelta(hours=4)
        h1, h2, h3 = "1" * 64, "2" * 64, "3" * 64
        with psycopg.connect(owner_dsn) as c:
            c.execute("INSERT INTO acq_sources(source_id, handler, access) VALUES ('src-a', 'src-a@1', '{}'::jsonb)")
            r_old = c.execute(
                "INSERT INTO acq_collection_runs(source_id, window_start, window_end, max_pages, refetch, started_at, finished_at, report) "
                "VALUES ('src-a', '2026-12-01', '2026-12-01', 1, false, %s, %s, '{}'::jsonb) RETURNING id",
                (old_ts, old_ts),
            ).fetchone()[0]
            r_fresh = c.execute(
                "INSERT INTO acq_collection_runs(source_id, window_start, window_end, max_pages, refetch, started_at, finished_at, report) "
                "VALUES ('src-a', '2026-12-02', '2026-12-02', 1, false, %s, %s, '{}'::jsonb) RETURNING id",
                (fresh_ts, fresh_ts),
            ).fetchone()[0]

            c.execute(
                "INSERT INTO acq_request_tasks(task_key, run_id, kind, scope, fingerprint, state) VALUES "
                "(%s, %s, 'body', '[]'::jsonb, %s, 'failed'), (%s, %s, 'list', '[]'::jsonb, %s, 'settled'), (%s, %s, 'body', '[]'::jsonb, %s, 'settled')",
                (h1, r_old, f"sha256:{h1}", h2, r_old, f"sha256:{h2}", h3, r_fresh, f"sha256:{h3}"),
            )
            dl_old = c.execute(
                "INSERT INTO acq_download_starts(run_id, generation, fingerprint, site, task_key) "
                "VALUES (%s, 1, %s, 'example.test', %s) RETURNING id",
                (r_old, f"sha256:{h1}", h1),
            ).fetchone()[0]
            dl_fresh = c.execute(
                "INSERT INTO acq_download_starts(run_id, generation, fingerprint, site, task_key) "
                "VALUES (%s, 1, %s, 'example.test', %s) RETURNING id",
                (r_fresh, f"sha256:{h3}", h3),
            ).fetchone()[0]
            a_unreferenced = c.execute(
                "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, run_id, download_id) "
                "VALUES ('src-a', %s, 'GET', 'https://example.test/old', 500, 'http_error', 10, %s, %s) RETURNING id",
                (f"sha256:{h1}", r_old, dl_old),
            ).fetchone()[0]
            c.execute("UPDATE acq_request_tasks SET last_attempt = %s WHERE task_key = %s", (a_unreferenced, h1))
            a_disc = c.execute(
                "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, run_id) "
                "VALUES ('src-a', %s, 'GET', 'https://example.test/list', 200, 'ok', 10, %s) RETURNING id",
                (f"sha256:{h2}", r_old),
            ).fetchone()[0]
            c.execute(
                "INSERT INTO acq_discovery_pages(attempt_id, run_id, channel, window_start, window_end, page, response_hash, refs, has_next) "
                "VALUES (%s, %s, 'ch', '2026-12-01', '2026-12-01', 1, %s, '[]'::jsonb, false)",
                (a_disc, r_old, f"sha256:{h2}"),
            )
            a_fresh = c.execute(
                "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, run_id, download_id) "
                "VALUES ('src-a', %s, 'GET', 'https://example.test/fresh', 200, 'ok', 10, %s, %s) RETURNING id",
                (f"sha256:{h3}", r_fresh, dl_fresh),
            ).fetchone()[0]
            c.commit()

        dry = run_db_prune(
            db_dsns={"acq": owner_dsn},
            prune_acq_process_logs=True,
            acq_process_retention_hours=48,
            execute=False,
        )
        t_dry = dry["databases"]["acq"]["tables"]
        assert t_dry["acq_fetch_attempts"]["eligible"] == 1
        assert t_dry["acq_download_starts"]["eligible"] == 1
        assert t_dry["acq_request_tasks"]["eligible"] == 2

        res = run_db_prune(
            db_dsns={"acq": owner_dsn},
            prune_acq_process_logs=True,
            acq_process_retention_hours=48,
            vacuum_full_acq_logs=True,
            execute=True,
            heavy_disk_lock_path=tmp_path / "hd.lock",
        )
        t_res = res["databases"]["acq"]["tables"]
        assert t_res["acq_fetch_attempts"]["deleted"] == 1
        assert t_res["acq_fetch_attempts"]["trigger_state_after"] == "O"
        assert t_res["acq_download_starts"]["deleted"] == 1
        assert t_res["acq_request_tasks"]["deleted"] == 2

        with psycopg.connect(owner_dsn) as c:
            assert {r[0] for r in c.execute("SELECT id FROM acq_fetch_attempts").fetchall()} == {a_disc, a_fresh}
            assert c.execute("SELECT count(*) FROM acq_discovery_pages").fetchone()[0] == 1
            assert {r[0] for r in c.execute("SELECT id FROM acq_download_starts").fetchall()} == {dl_fresh}
            assert {r[0] for r in c.execute("SELECT task_key FROM acq_request_tasks").fetchall()} == {h3}
            assert c.execute(
                "SELECT tgenabled FROM pg_trigger WHERE tgrelid = 'public.acq_fetch_attempts'::regclass AND tgname = 'acq_fetch_attempts_append_only'"
            ).fetchone()[0] == "O"
    finally:
        try:
            with psycopg.connect(admin, autocommit=True) as c:
                c.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (name,),
                )
                c.execute(f"DROP DATABASE IF EXISTS {name}")
                c.execute(f"DROP ROLE IF EXISTS {name}_owner")
        except Exception:
            pass


def test_db_prune_expired_discovery_pages_unblocks_attempts_real_pg(tmp_path):
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    from miaoqia import acquisition

    name = f"prndp{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
        c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
    owner_dsn = _db_url(admin, f"{name}_owner", name)
    now = datetime.now(timezone.utc)
    old_ts = now - timedelta(hours=72)
    recent_exp = now - timedelta(hours=2)
    try:
        db.migrate(owner_dsn, acquisition.MIGRATIONS)
        with psycopg.connect(owner_dsn) as c:
            c.execute("INSERT INTO acq_sources(source_id, handler, access) VALUES ('src-a', 'src-a@1', '{}'::jsonb)")
            r_old = c.execute(
                "INSERT INTO acq_collection_runs(source_id, window_start, window_end, max_pages, refetch, started_at, finished_at, report) "
                "VALUES ('src-a', '2026-12-01', '2026-12-01', 1, false, %s, %s, '{}'::jsonb) RETURNING id",
                (old_ts, old_ts),
            ).fetchone()[0]
            h1, h2, h3, h4 = "1" * 64, "2" * 64, "3" * 64, "4" * 64
            c.execute(
                "INSERT INTO acq_request_tasks(task_key, run_id, kind, scope, fingerprint, state) VALUES "
                "(%s, %s, 'list', '[]'::jsonb, %s, 'settled'), (%s, %s, 'list', '[]'::jsonb, %s, 'settled'), "
                "(%s, %s, 'list', '[]'::jsonb, %s, 'settled'), (%s, %s, 'body', '[]'::jsonb, %s, 'settled')",
                (h1, r_old, f"sha256:{h1}", h2, r_old, f"sha256:{h2}", h3, r_old, f"sha256:{h3}", h4, r_old, f"sha256:{h4}"),
            )
            a_del = c.execute(
                "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, run_id) "
                "VALUES ('src-a', %s, 'GET', 'https://example.test/l1', 200, 'ok', 10, %s) RETURNING id",
                (f"sha256:{h1}", r_old),
            ).fetchone()[0]
            a_recent = c.execute(
                "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, run_id) "
                "VALUES ('src-a', %s, 'GET', 'https://example.test/l2', 200, 'ok', 10, %s) RETURNING id",
                (f"sha256:{h2}", r_old),
            ).fetchone()[0]
            a_ref = c.execute(
                "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, run_id) "
                "VALUES ('src-a', %s, 'GET', 'https://example.test/l3', 200, 'ok', 10, %s) RETURNING id",
                (f"sha256:{h3}", r_old),
            ).fetchone()[0]
            a_grp = c.execute(
                "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, run_id) "
                "VALUES ('src-a', %s, 'GET', 'https://example.test/g4', 200, 'ok', 10, %s) RETURNING id",
                (f"sha256:{h4}", r_old),
            ).fetchone()[0]
            c.execute(
                "INSERT INTO acq_discovery_pages(attempt_id, run_id, channel, window_start, window_end, page, response_hash, refs, has_next, expired_at) VALUES "
                "(%s, %s, 'ch', '2026-12-01', '2026-12-01', 1, %s, '[]'::jsonb, false, %s), "
                "(%s, %s, 'ch', '2026-12-01', '2026-12-01', 2, %s, '[]'::jsonb, false, %s), "
                "(%s, %s, 'ch', '2026-12-01', '2026-12-01', 3, %s, '[]'::jsonb, false, %s)",
                (a_del, r_old, f"sha256:{h1}", old_ts, a_recent, r_old, f"sha256:{h2}", recent_exp, a_ref, r_old, f"sha256:{h3}", old_ts),
            )
            art_id = c.execute(
                "INSERT INTO acq_raw_artifacts(source_id, source_key, content_hash, artifact_ref, media_type, size_bytes, source_url, request_fingerprint, fetched_at) "
                "VALUES ('src-a', 'k4', %s, %s, 'text/html', 12, 'https://example.test/g4', %s, %s) RETURNING id",
                (f"sha256:{h4}", f"raw/{h4}", f"sha256:{h4}", old_ts),
            ).fetchone()[0]
            c.execute(
                "INSERT INTO acq_group_receipts(attempt_id, task_key, list_attempt_id, run_id, source_id, group_key, artifact_id, channel, window_start, window_end, received_at, media_type, size_bytes, members) "
                "VALUES (%s, %s, %s, %s, 'src-a', 'grp-1', %s, 'ch', '2026-12-01', '2026-12-01', %s, 'text/html', 12, '[]'::jsonb)",
                (a_grp, h4, a_ref, r_old, art_id, old_ts),
            )
            c.commit()

        res = run_db_prune(
            db_dsns={"acq": owner_dsn},
            prune_expired_discovery_pages=True,
            expired_discovery_retention_hours=24,
            prune_acq_process_logs=True,
            acq_process_retention_hours=48,
            vacuum_full_acq_logs=True,
            execute=True,
            heavy_disk_lock_path=tmp_path / "hd.lock",
        )
        t_res = res["databases"]["acq"]["tables"]
        assert t_res["acq_discovery_pages_expired"]["eligible"] == 1
        assert t_res["acq_discovery_pages_expired"]["deleted"] == 1
        assert t_res["acq_fetch_attempts"]["deleted"] == 1
        with psycopg.connect(owner_dsn) as c:
            assert {r[0] for r in c.execute("SELECT attempt_id FROM acq_discovery_pages").fetchall()} == {a_recent, a_ref}
            assert {r[0] for r in c.execute("SELECT id FROM acq_fetch_attempts").fetchall()} == {a_recent, a_ref, a_grp}
    finally:
        try:
            with psycopg.connect(admin, autocommit=True) as c:
                c.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (name,),
                )
                c.execute(f"DROP DATABASE IF EXISTS {name}")
                c.execute(f"DROP ROLE IF EXISTS {name}_owner")
        except Exception:
            pass





