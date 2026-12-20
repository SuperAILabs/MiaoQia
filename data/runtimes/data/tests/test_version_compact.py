"""Real-PostgreSQL and offline-zstd tests for ADR-0011 version compaction (`mq-version-compact`)."""
from __future__ import annotations

from compression import zstd
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from miaoqia import domain_intelligence, evidence
from miaoqia.kernel import db, ids, reqctx
from miaoqia.runtime_data.heavy_disk_lock import HeavyDiskLockError, acquire_heavy_disk_lock
from miaoqia.runtime_data.invariant_gate import check_inv01_evidence_integrity
from miaoqia.runtime_data.version_compact import (
    ALL_TABLE_SPECS,
    LocalArchiveSink,
    S3ArchiveSink,
    main as cli_main,
    run_version_compaction,
    verify_cold_archive,
)

REPO = Path(__file__).resolve().parents[4]
PACKS_DIR = REPO / "packs"


def _admin_dsn(admin: str, user: str, dbname: str) -> str:
    u = urlsplit(admin)
    return urlunsplit((u.scheme, f"{user}:pw@{u.hostname}:{u.port or 5432}", f"/{dbname}", u.query, ""))


@pytest.fixture
def c1_dbs():
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    created: list[str] = []

    def make():
        name = f"c1t{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
            c.execute(f"CREATE ROLE {name}_app LOGIN PASSWORD 'pw' NOBYPASSRLS")
            c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
        with psycopg.connect(_admin_dsn(admin, f"{name}_owner", name), autocommit=True) as c:
            c.execute(f"GRANT USAGE ON SCHEMA public TO {name}_app")
            c.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {name}_app")
            c.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {name}_app")
        created.append(name)
        return {"name": name, "owner": _admin_dsn(admin, f"{name}_owner", name), "app": _admin_dsn(admin, f"{name}_app", name)}

    try:
        dom, evd = make(), make()
        db.migrate(dom["owner"], domain_intelligence.MIGRATIONS)
        db.migrate(evd["owner"], evidence.MIGRATIONS)
        yield {"dom_owner": dom["owner"], "dom_app": dom["app"], "evd_owner": evd["owner"], "evd_app": evd["app"]}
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


def _seed_c1_fixture(dbs: dict[str, str]) -> dict[str, str]:
    now = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    snp = ids.new("snp")
    ev1 = ids.new("ev")
    ev2 = ids.new("ev")
    exr_rule_old = ids.new("exr")
    exr_rule_pinned_v2 = ids.new("exr")
    exr_rule_cur = ids.new("exr")
    exr_llm_old = ids.new("exr")
    exr_llm_latest = ids.new("exr")

    ntc1 = ids.new("ntc")
    ntc2 = ids.new("ntc")
    proj = ids.new("pp")

    with psycopg.connect(dbs["evd_owner"]) as c:
        c.execute(
            "INSERT INTO evd_snapshots(id, source_id, source_key, seq, normalized_hash, raw_sha256, artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at) "
            "VALUES (%s, 'anhui-ggzy-construction', 'k1', 1, 'sha256:" + ("1" * 64) + "', 'sha256:" + ("2" * 64) + "', 'raw/doc1', 'normalized/doc1', 'text/html', 'doc.html@1.0.0', '[\"public:anhui-ggzy-construction\"]'::jsonb, %s)",
            (snp, now),
        )
        c.execute(
            "INSERT INTO evd_evidence_refs(id, snapshot_id, pipeline_version, locator, quote_hash) VALUES "
            "(%s, %s, 'proc.tender-notice@0.5.0', '{\"block\":0}'::jsonb, 'sha256:" + ("a" * 64) + "'), "
            "(%s, %s, 'proc.tender-notice@0.5.8', '{\"block\":0}'::jsonb, 'sha256:" + ("b" * 64) + "')",
            (ev1, snp, ev2, snp),
        )
        revs = [
            (exr_rule_old, "proc.tender-notice@0.5.0", ev1, now),
            (exr_rule_pinned_v2, "proc.tender-notice@0.5.6", ev1, now.replace(minute=1)),
            (exr_rule_cur, "proc.tender-notice@0.5.8", ev2, now.replace(minute=2)),
            (exr_llm_old, "proc.llm-cleaner@0.8.0", ev1, now.replace(minute=3)),
            (exr_llm_latest, "proc.llm-cleaner@0.8.1", ev2, now.replace(minute=4)),
        ]
        for eid, ext, evr, ts in revs:
            fact_payload = [{"notice_type": "tender", "title": {"value": "测试项目", "prov": {"evidence_ref": evr}}}]
            c.execute(
                "INSERT INTO evd_extraction_revisions(id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings, created_at) "
                "VALUES (%s, %s, %s, 'INF-PROC', '1.10.10', %s::jsonb, 'ok', '[]'::jsonb, %s)",
                (eid, snp, ext, json.dumps(fact_payload, ensure_ascii=False), ts),
            )
        c.execute(
            "INSERT INTO evd_cleaning_runs(snapshot_id, cleaner_version, status, run_mode, revision_id, prompt_tokens, completion_tokens) "
            "VALUES (%s, 'proc.llm-cleaner@0.8.0', 'cleaned', 'prod', %s, 100, 20)",
            (snp, exr_llm_old),
        )
        c.commit()

    def _ntc_json(fid: str, ver: int, rev: str, evr: str) -> str:
        return json.dumps({
            "id": fid,
            "version": ver,
            "info_domain": "INF-PROC",
            "object_type": "tendering.notice",
            "snapshot_ref": snp,
            "revision_ref": rev,
            "rights_tags": ["public:anhui-ggzy-construction"],
            "classification": "public",
            "observed_at": "2026-12-10T08:00:00Z",
            "recorded_at": "2026-12-10T08:01:00Z",
            "notice_type": "tender",
            "title": {"value": f"测试项目-{ver}", "prov": {"evidence_ref": evr}},
        }, ensure_ascii=False)

    with psycopg.connect(dbs["dom_owner"]) as c:
        c.execute(
            "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) VALUES "
            "(%s, 'INF-PROC', 'tendering.notice', 'anhui-ggzy-construction', 'k1', 0, 3), "
            "(%s, 'INF-PROC', 'tendering.notice', 'anhui-ggzy-construction', 'k2', 0, 2), "
            "(%s, 'INF-PROC', 'tendering.procurement_project', 'anhui-ggzy-construction', 'p1', 0, 2)",
            (ntc1, ntc2, proj),
        )
        dfv_rows = [
            # ntc1: v1 prunable, v2 kept via confirmed link, v3 kept as current
            (ntc1, 1, _ntc_json(ntc1, 1, exr_rule_old, ev1), exr_rule_old),
            (ntc1, 2, _ntc_json(ntc1, 2, exr_rule_pinned_v2, ev1), exr_rule_pinned_v2),
            (ntc1, 3, _ntc_json(ntc1, 3, exr_rule_cur, ev2), exr_rule_cur),
            # ntc2: v1 prunable, v2 kept as current
            (ntc2, 1, _ntc_json(ntc2, 1, exr_rule_old, ev1), exr_rule_old),
            (ntc2, 2, _ntc_json(ntc2, 2, exr_rule_cur, ev2), exr_rule_cur),
            # proj: v1 prunable, v2 kept as current
            (proj, 1, json.dumps({"id": proj, "version": 1, "revision_ref": exr_rule_old}), exr_rule_old),
            (proj, 2, json.dumps({"id": proj, "version": 2, "revision_ref": exr_rule_cur}), exr_rule_cur),
        ]
        for idx, (fid, ver, content_js, rev_ref) in enumerate(dfv_rows):
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, %s, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:anhui-ggzy-construction\"]'::jsonb, %s, %s)",
                (fid, ver, content_js, f"sha256:{idx:064x}", snp, rev_ref, now, now),
            )
            c.execute(
                "INSERT INTO dom_version_requirements(fact_id, version, subject_hash, closure, proof_hash, actor, reason) "
                "VALUES (%s, %s, %s, '{}'::jsonb, %s, 'writer', 'init')",
                (fid, ver, f"sub-{idx}", f"prf-{idx}"),
            )
        # dom_notice_links: v1 pending (prunable), v2 confirmed (MUST KEEP), v3 pending (latest, MUST KEEP)
        c.execute(
            "INSERT INTO dom_notice_links(notice_id, notice_version, status, project_id, reason) VALUES "
            "(%s, 1, 'pending', NULL, '{\"basis\":\"no_key\"}'::jsonb), "
            "(%s, 2, 'confirmed', %s, '{\"basis\":\"code_match\"}'::jsonb), "
            "(%s, 3, 'pending', NULL, '{\"basis\":\"no_key\"}'::jsonb), "
            "(%s, 1, 'pending', NULL, '{\"basis\":\"no_key\"}'::jsonb), "
            "(%s, 2, 'confirmed', %s, '{\"basis\":\"code_match\"}'::jsonb)",
            (ntc1, ntc1, proj, ntc1, ntc2, ntc2, proj),
        )
        c.execute(
            "INSERT INTO dom_notice_link_resolutions(notice_id, notice_version, rule_version, status, project_id, reason, recorded_at) VALUES "
            "(%s, 1, 'r1', 'pending', NULL, '{\"basis\":\"no_key\"}'::jsonb, %s), "
            "(%s, 3, 'r3', 'pending', NULL, '{\"basis\":\"no_key\"}'::jsonb, %s)",
            (ntc1, now, ntc1, now.replace(minute=5)),
        )
        # dom_project_dependencies: proj v1 -> ntc1 v1 (PRUNABLE); proj v2 -> ntc1 v3 & ntc2 v2 (KEPT)
        c.execute(
            "INSERT INTO dom_project_dependencies(project_id, project_version, notice_id, notice_version) VALUES "
            "(%s, 1, %s, 1), (%s, 2, %s, 3), (%s, 2, %s, 2)",
            (proj, ntc1, proj, ntc1, proj, ntc2),
        )
        c.commit()

    return {
        "ntc1": ntc1,
        "ntc2": ntc2,
        "proj": proj,
        "exr_rule_old": exr_rule_old,
        "exr_rule_pinned_v2": exr_rule_pinned_v2,
        "exr_rule_cur": exr_rule_cur,
        "exr_llm_old": exr_llm_old,
        "exr_llm_latest": exr_llm_latest,
    }


def test_c1_dry_run_archive_execute_and_inv01_pass(c1_dbs, tmp_path: Path):
    seeded = _seed_c1_fixture(c1_dbs)
    arch_dir = tmp_path / "c1-archive"

    # 1. Dry-run makes zero mutations and writes zero files
    dry = run_version_compaction(
        dom_owner_dsn=c1_dbs["dom_owner"],
        evd_owner_dsn=c1_dbs["evd_owner"],
        packs_dir=PACKS_DIR,
        execute=False,
        disk_path=tmp_path,
        min_free_headroom_bytes=1024,
    )
    assert dry["mode"] == "dry_run"
    by_tbl = {r["table"]: r for r in dry["tables"]}
    assert by_tbl["dom_version_requirements"]["prunable_rows"] == 3  # ntc1 v1, ntc2 v1, proj v1
    assert by_tbl["dom_notice_links"]["prunable_rows"] == 2          # ntc1 v1, ntc2 v1 (ntc1 v2 confirmed is KEPT!)
    assert by_tbl["dom_notice_link_resolutions"]["prunable_rows"] == 1
    assert by_tbl["dom_project_dependencies"]["prunable_rows"] == 1
    assert by_tbl["dom_fact_versions"]["prunable_rows"] == 3         # ntc1 v1, ntc2 v1, proj v1 (ntc1 v2 KEPT!)
    assert by_tbl["evd_extraction_revisions"]["prunable_rows"] == 2  # exr_rule_old + exr_llm_old
    for row in dry["tables"]:
        assert row["missing_fk_indexes"] == [], row
    assert not arch_dir.exists()

    # 2. Execute compaction with LocalArchiveSink (zstd compressed archive -> delete -> VACUUM FULL)
    sink = LocalArchiveSink(arch_dir, "c1-test")
    res = run_version_compaction(
        dom_owner_dsn=c1_dbs["dom_owner"],
        evd_owner_dsn=c1_dbs["evd_owner"],
        packs_dir=PACKS_DIR,
        sink=sink,
        execute=True,
        disk_path=tmp_path,
        min_free_headroom_bytes=1024,
        chunk_rows=2,
        run_id="run-001",
    )
    assert res["mode"] == "execute"
    assert res["summary"]["all_headroom_ok"] is True

    # Verify every pruned table produced verified zstd archive parts + readable JSON lines
    exec_by_tbl = {r["table"]: r for r in res["tables"]}
    for tbl in ("dom_version_requirements", "dom_notice_links", "dom_notice_link_resolutions", "dom_project_dependencies", "dom_fact_versions", "evd_extraction_revisions"):
        rep = exec_by_tbl[tbl]
        assert rep["action"] == "compacted"
        assert rep["trigger_state_after"] == "O"
        manifest_path = arch_dir / "c1-test" / rep["archive_manifest_key"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["total_rows"] == rep["deleted_rows"]
        recovered_rows = []
        for part in manifest["parts"]:
            raw_jsonl = zstd.decompress((arch_dir / "c1-test" / part["key"]).read_bytes()).decode("utf-8")
            recovered_rows.extend(json.loads(line) for line in raw_jsonl.splitlines() if line.strip())
        assert len(recovered_rows) == rep["deleted_rows"]

    # Verify evd_cleaning_runs preserved row with revision_id cleared for pruned exr_llm_old,
    # and all kept dom_fact_versions / confirmed dom_notice_links / kept evd revisions still intact
    with psycopg.connect(c1_dbs["dom_owner"]) as dc:
        links = dc.execute(
            "SELECT notice_version, status FROM dom_notice_links WHERE notice_id = %s ORDER BY notice_version",
            (seeded["ntc1"],),
        ).fetchall()
        assert links == [(2, "confirmed"), (3, "pending")]
        vers = dc.execute(
            "SELECT version FROM dom_fact_versions WHERE fact_id = %s ORDER BY version",
            (seeded["ntc1"],),
        ).fetchall()
        assert vers == [(2,), (3,)]
        for _dbn, tbl, trg in ALL_TABLE_SPECS:
            if _dbn == "dom":
                assert dc.execute(
                    "SELECT tgenabled FROM pg_trigger WHERE tgrelid = %s::regclass AND tgname = %s",
                    (f"public.{tbl}", trg),
                ).fetchone()[0] == "O"

    with psycopg.connect(c1_dbs["evd_owner"]) as ec:
        cr = ec.execute("SELECT status, prompt_tokens, revision_id FROM evd_cleaning_runs").fetchall()
        assert cr == [("cleaned", 100, None)]
        kept_revs = {r[0] for r in ec.execute("SELECT id FROM evd_extraction_revisions").fetchall()}
        assert kept_revs == {seeded["exr_rule_pinned_v2"], seeded["exr_rule_cur"], seeded["exr_llm_latest"]}
        assert ec.execute(
            "SELECT tgenabled FROM pg_trigger WHERE tgrelid = 'public.evd_extraction_revisions'::regclass AND tgname = 'evd_extraction_revisions_immutable'"
        ).fetchone()[0] == "O"

    # 3. Verify INV-01 passes after compaction (0 orphan ev refs, 0 orphan revisions)
    dom_db = db.Database(c1_dbs["dom_app"], pool_size=1)
    evd_db = db.Database(c1_dbs["evd_app"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test-c1-inv01")):
            inv1 = check_inv01_evidence_integrity(dom_db, evd_db)
        assert inv1["status"] == "PASS", inv1
    finally:
        dom_db.close()
        evd_db.close()


def test_c1_aborts_before_delete_on_insufficient_headroom_or_res_guard(c1_dbs, tmp_path: Path):
    _seed_c1_fixture(c1_dbs)
    sink = LocalArchiveSink(tmp_path / "arch", "prefix")
    # 1) Disk headroom too small -> must abort before deleting anything or disabling triggers
    with pytest.raises(RuntimeError, match="Headroom check failed"):
        run_version_compaction(
            dom_owner_dsn=c1_dbs["dom_owner"],
            evd_owner_dsn=c1_dbs["evd_owner"],
            packs_dir=PACKS_DIR,
            sink=sink,
            execute=True,
            disk_path=tmp_path,
            min_free_headroom_bytes=100 * (1024**4),  # 100 TiB impossible headroom
        )
    with psycopg.connect(c1_dbs["dom_owner"]) as dc:
        assert dc.execute("SELECT count(*) FROM dom_fact_versions").fetchone()[0] == 7
        assert dc.execute(
            "SELECT tgenabled FROM pg_trigger WHERE tgrelid = 'public.dom_fact_versions'::regclass AND tgname = 'dom_fact_versions_immutable'"
        ).fetchone()[0] == "O"

    # 2) Failed archive verification -> must abort BEFORE DELETE
    class _BrokenSink(LocalArchiveSink):
        def stat_size(self, relative_key: str) -> int | None:
            return 1  # corrupt byte-count mismatch

    rc = cli_main([
        "--execute",
        "--table", "dom_version_requirements",
        "--dom-owner-dsn", c1_dbs["dom_owner"],
        "--evd-owner-dsn", c1_dbs["evd_owner"],
        "--packs", str(PACKS_DIR),
        "--archive-dir", str(tmp_path / "broken"),
        "--disk-check-path", str(tmp_path),
        "--min-free-headroom-gb", "0.00001",
    ])
    assert rc == 0  # sanity: single table succeeds with good sink
    with pytest.raises(RuntimeError, match="Archive .*verification failed"):
        run_version_compaction(
            dom_owner_dsn=c1_dbs["dom_owner"],
            evd_owner_dsn=c1_dbs["evd_owner"],
            packs_dir=PACKS_DIR,
            sink=_BrokenSink(tmp_path / "broken2", "p"),
            tables=["dom_fact_versions"],
            execute=True,
            disk_path=tmp_path,
            min_free_headroom_bytes=1024,
        )
    with psycopg.connect(c1_dbs["dom_owner"]) as dc:
        assert dc.execute("SELECT count(*) FROM dom_fact_versions").fetchone()[0] == 7


def test_c1_aborts_before_archive_when_incoming_fk_index_missing(c1_dbs, tmp_path: Path):
    _seed_c1_fixture(c1_dbs)
    with psycopg.connect(c1_dbs["evd_owner"], autocommit=True) as ec:
        ec.execute("DROP INDEX IF EXISTS public.idx_evd_cleaning_runs_revision_id")

    dry = run_version_compaction(
        dom_owner_dsn=c1_dbs["dom_owner"],
        evd_owner_dsn=c1_dbs["evd_owner"],
        packs_dir=PACKS_DIR,
        tables=["evd_extraction_revisions"],
        execute=False,
        disk_path=tmp_path,
        min_free_headroom_bytes=1024,
    )
    missing = dry["tables"][0]["missing_fk_indexes"]
    assert any(m["referencing_table"] == "evd_cleaning_runs" for m in missing), missing

    arch_dir = tmp_path / "fk-abort"
    sink = LocalArchiveSink(arch_dir, "fk-abort")
    with pytest.raises(RuntimeError, match="Missing supporting index"):
        run_version_compaction(
            dom_owner_dsn=c1_dbs["dom_owner"],
            evd_owner_dsn=c1_dbs["evd_owner"],
            packs_dir=PACKS_DIR,
            sink=sink,
            tables=["evd_extraction_revisions"],
            execute=True,
            disk_path=tmp_path,
            min_free_headroom_bytes=1024,
        )
    assert not list(arch_dir.rglob("*"))
    with psycopg.connect(c1_dbs["evd_owner"]) as ec:
        assert ec.execute("SELECT count(*) FROM evd_extraction_revisions").fetchone()[0] == 5


def test_c1_aborts_on_pk_fingerprint_drift_and_active_writers(c1_dbs, tmp_path: Path):
    """P2-6: Verify order-independent PK-set fingerprint mismatch (same row count!) & active writer session abort."""
    from miaoqia.runtime_data.version_compact import (
        _archive_table_prunable_rows,
        _compute_prunable_pk_fingerprint,
        _delete_and_vacuum_single_table,
        _evd_prunable_predicate,
        _load_active_extractor_refs,
        _collect_kept_dom_revision_refs,
        _populate_evd_keep_temp_table,
    )

    _seed_c1_fixture(c1_dbs)

    # 1) Same row count (1 row) but drifted PK between archive & delete -> must abort BEFORE trigger disable / delete
    arch_dir = tmp_path / "fp-drift"
    sink = LocalArchiveSink(arch_dir, "fp-drift")
    with psycopg.connect(c1_dbs["dom_owner"]) as dc:
        kept_refs = _collect_kept_dom_revision_refs(dc)
    active_refs = _load_active_extractor_refs(PACKS_DIR)

    with psycopg.connect(c1_dbs["evd_owner"], autocommit=False) as ec:
        _populate_evd_keep_temp_table(ec, kept_refs, active_refs)
        pred = _evd_prunable_predicate()
        manifest = _archive_table_prunable_rows(
            ec,
            run_id="fp-test",
            db_name="evd",
            table_name="evd_extraction_revisions",
            predicate_sql=pred,
            expected_rows=2,
            sink=sink,
            chunk_rows=100,
        )
        ec.rollback()

    bad_fp = {
        **manifest["pk_fingerprint"],
        "pk_xor_hash": int(manifest["pk_fingerprint"]["pk_xor_hash"]) ^ 12345,
    }
    with pytest.raises(RuntimeError, match="fingerprint drifted"):
        _delete_and_vacuum_single_table(
            c1_dbs["evd_owner"],
            db_name="evd",
            table_name="evd_extraction_revisions",
            trigger_name="evd_extraction_revisions_immutable",
            predicate_sql=_evd_prunable_predicate(),
            setup_keep_fn=lambda conn: _populate_evd_keep_temp_table(conn, kept_refs, active_refs),
            expected_delete_rows=2,
            expected_pk_fingerprint=bad_fp,
            writer_roles=(),
            est_live_bytes=4096,
            disk_path=tmp_path,
            min_headroom_bytes=1024,
        )
    with psycopg.connect(c1_dbs["evd_owner"]) as ec:
        assert ec.execute("SELECT count(*) FROM evd_extraction_revisions").fetchone()[0] == 5
        assert ec.execute(
            "SELECT tgenabled FROM pg_trigger WHERE tgrelid = 'public.evd_extraction_revisions'::regclass AND tgname = 'evd_extraction_revisions_immutable'"
        ).fetchone()[0] == "O"

    # 2) Active writer session present in pg_stat_activity -> refuse --execute immediately before archiving
    app_role = urlsplit(c1_dbs["dom_app"]).username
    assert app_role is not None
    with psycopg.connect(c1_dbs["dom_app"]) as _active_writer:
        sink2 = LocalArchiveSink(tmp_path / "writer-abort", "writer-abort")
        with pytest.raises(RuntimeError, match="active writer session"):
            run_version_compaction(
                dom_owner_dsn=c1_dbs["dom_owner"],
                evd_owner_dsn=c1_dbs["evd_owner"],
                packs_dir=PACKS_DIR,
                sink=sink2,
                tables=["dom_fact_versions"],
                execute=True,
                disk_path=tmp_path,
                min_free_headroom_bytes=1024,
                writer_roles_by_db={"dom": (app_role,)},
            )
    assert not list((tmp_path / "writer-abort").rglob("*"))


def test_version_compact_rejects_when_heavy_disk_lock_held(c1_dbs, tmp_path: Path):
    """Stage 0A Lock B: mq-version-compact --execute refuses concurrent run while mq-search-build holds lock."""
    _seed_c1_fixture(c1_dbs)
    lock_path = tmp_path / "heavy-disk.lock"
    arch_dir = tmp_path / "locked-arch"
    sink = LocalArchiveSink(arch_dir, "locked")
    with acquire_heavy_disk_lock("mq-search-build", lock_path=lock_path):
        with pytest.raises(HeavyDiskLockError, match="mq-search-build"):
            run_version_compaction(
                dom_owner_dsn=c1_dbs["dom_owner"],
                evd_owner_dsn=c1_dbs["evd_owner"],
                packs_dir=PACKS_DIR,
                sink=sink,
                tables=["dom_fact_versions"],
                execute=True,
                disk_path=tmp_path,
                min_free_headroom_bytes=1024,
                writer_roles_by_db={},
                heavy_disk_lock_path=lock_path,
            )
    assert not list(arch_dir.rglob("*"))


def test_c1_cold_archive_readback_integrity_and_tamper_detection_real_pg(c1_dbs, tmp_path: Path):
    """Stage 0A.3: Cold archive readback verifies md5_64x2 PK parity, record lookup, and detects tampering."""
    _seed_c1_fixture(c1_dbs)
    arch_dir = tmp_path / "cold-arch"
    prefix = "c1-test"
    sink = LocalArchiveSink(arch_dir, prefix)
    lock_path = tmp_path / "heavy-disk.lock"

    report = run_version_compaction(
        dom_owner_dsn=c1_dbs["dom_owner"],
        evd_owner_dsn=c1_dbs["evd_owner"],
        packs_dir=PACKS_DIR,
        sink=sink,
        tables=None,
        execute=True,
        disk_path=tmp_path,
        min_free_headroom_bytes=1024,
        writer_roles_by_db={},
        heavy_disk_lock_path=lock_path,
    )
    tbl_rep = next(t for t in report["tables"] if t["table"] == "dom_fact_versions")
    manifest_key = tbl_rep["archive_manifest_key"]
    assert tbl_rep["action"] == "compacted"
    assert tbl_rep["deleted_rows"] > 0

    manifest_raw = sink.get_bytes(manifest_key)
    manifest = json.loads(manifest_raw.decode("utf-8"))
    assert manifest["pk_fingerprint"]["pk_hash_alg"] == "md5_64x2"
    first_part_key = manifest["parts"][0]["key"]
    first_part_raw = sink.get_bytes(first_part_key)
    first_row = json.loads(zstd.decompress(first_part_raw).splitlines()[0].decode("utf-8"))
    sample_pk = f"{first_row['fact_id']}:{first_row['version']}"

    # 1) Programmatic cold verify + lookup
    res = verify_cold_archive(sink=sink, manifest_key=manifest_key, lookup_keys=[sample_pk])
    assert res["verdict"] == "PASS"
    assert res["total_rows"] == tbl_rep["deleted_rows"]
    assert res["pk_fingerprint_verified"]["pk_hash_alg"] == "md5_64x2"
    assert res["pk_fingerprint_verified"]["pk_xor_hash"] == manifest["pk_fingerprint"]["pk_xor_hash"]
    assert res["pk_fingerprint_verified"]["pk_sum_hash"] == manifest["pk_fingerprint"]["pk_sum_hash"]
    assert len(res["restored_records"]) == 1
    assert res["restored_records"][0]["pk"] == sample_pk
    assert res["unique_ev_refs_count"] >= len(res["restored_records"][0]["ev_refs"])

    # 2) CLI --verify-archive works WITHOUT --dom-owner-dsn / --evd-owner-dsn
    out_records = tmp_path / "restored.jsonl"
    out_json = tmp_path / "verify.json"
    rc = cli_main([
        "--verify-archive",
        "--archive-dir", str(arch_dir),
        "--s3-prefix", prefix,
        "--manifest-key", manifest_key,
        "--lookup-keys", sample_pk,
        "--out-records", str(out_records),
        "--json-out", str(out_json),
    ])
    assert rc == 0
    cli_rep = json.loads(out_json.read_text(encoding="utf-8"))
    assert cli_rep["verdict"] == "PASS"
    jsonl_lines = [json.loads(line) for line in out_records.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(jsonl_lines) == 1 and jsonl_lines[0]["pk"] == sample_pk

    # 3a) Missing lookup key must fail closed
    with pytest.raises(RuntimeError, match="lookup key"):
        verify_cold_archive(sink=sink, manifest_key=manifest_key, lookup_keys=["ntc_missing:999"])
    assert cli_main([
        "--verify-archive",
        "--archive-dir", str(arch_dir),
        "--s3-prefix", prefix,
        "--manifest-key", manifest_key,
        "--lookup-keys", "ntc_missing:999",
    ]) == 1

    # 3b) Manifest PK fingerprint tampering must fail closed
    tampered_manifest = json.loads(manifest_raw.decode("utf-8"))
    tampered_manifest["pk_fingerprint"]["pk_xor_hash"] ^= 1
    sink.put_bytes(manifest_key, json.dumps(tampered_manifest).encode("utf-8"))
    with pytest.raises(RuntimeError, match="md5_64x2 fingerprint mismatch"):
        verify_cold_archive(sink=sink, manifest_key=manifest_key)
    sink.put_bytes(manifest_key, manifest_raw)

    # 3c) Corrupted .jsonl.zst part bytes must fail closed
    bad_part = bytearray(first_part_raw)
    bad_part[-1] ^= 0xFF
    sink.put_bytes(first_part_key, bytes(bad_part))
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        verify_cold_archive(sink=sink, manifest_key=manifest_key)
    assert cli_main([
        "--verify-archive",
        "--archive-dir", str(arch_dir),
        "--s3-prefix", prefix,
        "--manifest-key", manifest_key,
    ]) == 1


def test_s3_archive_sink_get_bytes_roundtrip(monkeypatch):
    import io
    import miaoqia.runtime_data.version_compact as vc_mod

    store: dict[tuple[str, str], bytes] = {}

    class _FakeS3:
        def head_bucket(self, *, Bucket: str):
            assert Bucket == "my-bucket"

        def put_object(self, *, Bucket: str, Key: str, Body: bytes):
            store[(Bucket, Key)] = Body

        def head_object(self, *, Bucket: str, Key: str):
            return {"ContentLength": len(store[(Bucket, Key)])}

        def get_object(self, *, Bucket: str, Key: str):
            return {"Body": io.BytesIO(store[(Bucket, Key)])}

    monkeypatch.setattr(vc_mod.boto3, "client", lambda *_a, **_kw: _FakeS3())
    sink = S3ArchiveSink(
        endpoint="http://127.0.0.1:8333",
        bucket="my-bucket",
        prefix="/archives/c1/",
        access_key="ak",
        secret_key="sk",
    )
    sink.check_access()
    sink.put_bytes("/run1/manifest.json", b'{"ok":true}')
    assert ("my-bucket", "archives/c1/run1/manifest.json") in store
    assert sink.stat_size("run1/manifest.json") == 11
    assert sink.get_bytes("run1/manifest.json") == b'{"ok":true}'


def test_c1_cold_archive_verify_legacy_manifest_without_pk_fingerprint(tmp_path: Path):
    """Legacy C.1 manifests lacking pk_fingerprint must still verify SHA-256/sizes/rows and compute md5_64x2."""
    import hashlib

    ev_ref = ids.new("ev")
    fact1 = ids.new("ntc")
    fact2 = ids.new("ntc")
    sink = LocalArchiveSink(tmp_path / "legacy-arch", "archives/c1-version-compaction")
    raw_lines = (
        json.dumps({"fact_id": fact1, "version": 1, "req": ev_ref}) + "\n"
        + json.dumps({"fact_id": fact2, "version": 2}) + "\n"
    ).encode("utf-8")
    comp = zstd.compress(raw_lines)
    part_key = "20261213T123033Z-legacy/dom_version_requirements/part-00000.jsonl.zst"
    sink.put_bytes(part_key, comp)
    manifest_key = "20261213T123033Z-legacy/dom_version_requirements/manifest.json"
    manifest = {
        "schema": "miaoqia.c1.version_archive/v1",
        "run_id": "20261213T123033Z-legacy",
        "database": "dom",
        "table": "dom_version_requirements",
        "total_rows": 2,
        "total_raw_bytes": len(raw_lines),
        "total_compressed_bytes": len(comp),
        "parts": [
            {
                "key": part_key,
                "rows": 2,
                "raw_bytes": len(raw_lines),
                "compressed_bytes": len(comp),
                "sha256": hashlib.sha256(comp).hexdigest(),
            }
        ],
    }
    sink.put_bytes(manifest_key, json.dumps(manifest).encode("utf-8"))

    res = verify_cold_archive(
        sink=sink,
        manifest_key=manifest_key,
        lookup_keys=[f"{fact1}:1"],
    )
    assert res["verdict"] == "PASS"
    assert res["total_rows"] == 2
    assert res["pk_fingerprint_verified"]["pk_hash_alg"] == "md5_64x2"
    assert res["pk_fingerprint_verified"]["manifest_hash_alg"] is None
    assert res["restored_records"][0]["ev_refs"] == [ev_ref]

    # Corrupt total_rows on legacy manifest still fails closed
    manifest["total_rows"] = 3
    sink.put_bytes(manifest_key, json.dumps(manifest).encode("utf-8"))
    with pytest.raises(RuntimeError, match="Total rows mismatch"):
        verify_cold_archive(sink=sink, manifest_key=manifest_key)


def test_direct_delete_no_archive_and_evidence_refs_gc_real_pg(tmp_path: Path):
    """Direct-delete mode skips archiving while preserving dom/evd/ent referenced ev_* rows and passing INV-01."""
    from miaoqia import entity_graph

    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    created: list[str] = []

    def make_db():
        name = f"c1d{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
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
        dom = make_db()
        evd = make_db()
        ent = make_db()
        db.migrate(dom["owner"], domain_intelligence.MIGRATIONS)
        db.migrate(evd["owner"], evidence.MIGRATIONS)
        db.migrate(ent["owner"], entity_graph.MIGRATIONS)
        dbs = {"dom_owner": dom["owner"], "dom_app": dom["app"], "evd_owner": evd["owner"], "evd_app": evd["app"]}
        seeded = _seed_c1_fixture(dbs)
        ev_orphan = ids.new("ev")
        ev_ent_only = ids.new("ev")
        with psycopg.connect(evd["owner"]) as ec:
            snp = ec.execute("SELECT id FROM evd_snapshots LIMIT 1").fetchone()[0]
            ec.execute(
                "INSERT INTO evd_evidence_refs(id, snapshot_id, pipeline_version, locator, quote_hash) VALUES "
                "(%s, %s, 'proc.tender-notice@0.4.0', '{\"block\":1}'::jsonb, 'sha256:" + ("c" * 64) + "'), "
                "(%s, %s, 'proc.tender-notice@0.4.0', '{\"block\":2}'::jsonb, 'sha256:" + ("d" * 64) + "')",
                (ev_orphan, snp, ev_ent_only, snp),
            )
            ec.commit()
        with psycopg.connect(ent["owner"]) as nc:
            nc.execute(
                "INSERT INTO ent_public_org_mentions("
                "fact_id, fact_version, source_id, role, name_raw, name_norm, "
                "evidence_ref, field_path, observed_at, recorded_at"
                ") VALUES (%s, 1, 'anhui-ggzy-construction', 'buyer', '虚构单位', '虚构单位', "
                "%s, '/buyer/name_raw', now(), now())",
                (seeded["ntc1"], ev_ent_only),
            )
            nc.commit()

        # Missing ent_owner_dsn must fail closed when evd_evidence_refs is requested
        with pytest.raises(ValueError, match="ent-owner-dsn"):
            run_version_compaction(
                dom_owner_dsn=dom["owner"],
                evd_owner_dsn=evd["owner"],
                include_evidence_refs=True,
                no_archive=True,
                execute=False,
                disk_path=tmp_path,
                min_free_headroom_bytes=1024,
            )

        dry = run_version_compaction(
            dom_owner_dsn=dom["owner"],
            evd_owner_dsn=evd["owner"],
            ent_owner_dsn=ent["owner"],
            packs_dir=PACKS_DIR,
            include_evidence_refs=True,
            no_archive=True,
            execute=False,
            disk_path=tmp_path,
            min_free_headroom_bytes=1024,
        )
        assert dry["no_archive"] is True
        dry_ev = next(r for r in dry["tables"] if r["table"] == "evd_evidence_refs")
        assert dry_ev["prunable_rows"] == 1

        res = run_version_compaction(
            dom_owner_dsn=dom["owner"],
            evd_owner_dsn=evd["owner"],
            ent_owner_dsn=ent["owner"],
            packs_dir=PACKS_DIR,
            include_evidence_refs=True,
            no_archive=True,
            execute=True,
            disk_path=tmp_path,
            min_free_headroom_bytes=1024,
            writer_roles_by_db={},
            heavy_disk_lock_path=tmp_path / "hd.lock",
        )
        assert res["no_archive"] is True
        assert res["archive_destination"] is None
        ev_rep = next(r for r in res["tables"] if r["table"] == "evd_evidence_refs")
        assert ev_rep["action"] == "compacted_direct"
        assert ev_rep["deleted_rows"] == 1
        assert ev_rep["trigger_state_after"] == "O"
        with psycopg.connect(evd["owner"]) as ec:
            rem_evs = {r[0] for r in ec.execute("SELECT id FROM evd_evidence_refs").fetchall()}
            assert ev_orphan not in rem_evs
            assert ev_ent_only in rem_evs
            assert ec.execute(
                "SELECT tgenabled FROM pg_trigger WHERE tgrelid = 'public.evd_evidence_refs'::regclass AND tgname = 'evd_evidence_refs_immutable'"
            ).fetchone()[0] == "O"

        dom_db = db.Database(dom["app"], pool_size=1)
        evd_db = db.Database(evd["app"], pool_size=1)
        try:
            with reqctx.use(reqctx.service("test-direct-inv01")):
                inv1 = check_inv01_evidence_integrity(dom_db, evd_db)
            assert inv1["status"] == "PASS", inv1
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




