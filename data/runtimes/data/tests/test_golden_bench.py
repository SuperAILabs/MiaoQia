"""Real-PostgreSQL and offline corpus tests for mq-golden-bench."""
from __future__ import annotations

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
from miaoqia.kernel import db, ids
from miaoqia.runtime_data.golden_bench import main as cli_main

REPO = Path(__file__).resolve().parents[4]
PACKS_DIR = REPO / "packs"
CORPUS_DIR = PACKS_DIR / "information_domains/procurement/corpus"


def _admin_dsn(admin: str, user: str, dbname: str) -> str:
    u = urlsplit(admin)
    return urlunsplit((u.scheme, f"{user}:pw@{u.hostname}:{u.port or 5432}", f"/{dbname}", u.query, ""))


@pytest.fixture
def bench_dbs():
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    created: list[str] = []

    def make():
        name = f"gbench{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
            c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
        created.append(name)
        return _admin_dsn(admin, f"{name}_owner", name)

    try:
        dom_dsn, evd_dsn = make(), make()
        db.migrate(dom_dsn, domain_intelligence.MIGRATIONS)
        db.migrate(evd_dsn, evidence.MIGRATIONS)
        yield dom_dsn, evd_dsn
    finally:
        for name in created:
            with psycopg.connect(admin, autocommit=True) as c:
                c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
                c.execute(f"DROP ROLE IF EXISTS {name}_owner")


def _seed_stratified_db(dom_dsn: str, evd_dsn: str, count: int = 320):
    now = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)
    provinces = [("330100", "zhejiang-ggzy"), ("370100", "shandong-ggzy"), ("350100", "fujian-ggzy"), ("440305", "shenzhen-ggzy")]
    types = ["tender", "award", "candidate", "contract"]
    cat_sets = [
        ("goods", ["medical_equipment"], "某医院彩超医疗设备采购"),
        ("goods", ["it_software"], "某政务局服务器及办公软件采购"),
        ("works", ["building_materials"], "某道路桥梁建设工程施工总承包"),
        ("services", [], "某园区物业管理运维服务采购"),
    ]
    with psycopg.connect(evd_dsn) as ec, psycopg.connect(dom_dsn) as dc:
        for i in range(count):
            region, src = provinces[i % len(provinces)]
            ntype = types[(i // len(provinces)) % len(types)]
            pcat, cats, base_title = cat_sets[(i // (len(provinces) * len(types))) % len(cat_sets)]
            fid = ids.new("ntc")
            snp = ids.new("snp")
            rev = ids.new("exr")
            ev = ids.new("ev")
            title = f"{base_title}{ntype}{i}"
            winner = f"供应商第{i}有限公司"
            buyer = f"采购单位第{i}中心"

            content: dict = {
                "id": fid,
                "version": 1,
                "info_domain": "INF-PROC",
                "object_type": "tendering.notice",
                "classification": "public",
                "notice_type": ntype,
                "procurement_category": pcat,
                "title": {"value": title, "prov": {"evidence_ref": ev}},
                "buyer": {"name_raw": buyer, "prov": {"evidence_ref": ev}},
                "location": {"region_code": region, "raw": region, "prov": {"evidence_ref": ev}},
                "published_at": {"value": "2026-12-08T01:00:00Z", "prov": {"evidence_ref": ev}},
                "observed_at": "2026-12-08T03:00:00Z",
                "recorded_at": "2026-12-08T03:01:00Z",
            }
            if ntype == "contract":
                content["contract"] = {
                    "id": ids.new("ctr"),
                    "supplier": {"name_raw": winner, "prov": {"evidence_ref": ev}},
                    "amount": {"value": "500000", "currency": "CNY", "raw": "50万元", "prov": {"evidence_ref": ev}},
                }
            elif ntype == "candidate":
                content["lots"] = [{"lot_key": "1", "bid_results": [{"stage": "candidate", "rank": 1, "bidder": {"name_raw": winner, "prov": {"evidence_ref": ev}}}]}]
            elif ntype == "award":
                content["lots"] = [{"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": winner, "prov": {"evidence_ref": ev}}}]}]

            ec.execute(
                "INSERT INTO evd_snapshots(id, source_id, source_key, seq, normalized_hash, raw_sha256, artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at) "
                "VALUES (%s, %s, %s, 1, %s, %s, %s, %s, 'text/html', 'doc.html@1.0.0', %s::jsonb, %s)",
                (snp, src, f"k-{i}", f"sha256:{i:064x}", f"sha256:{i+1:064x}", f"raw/{i:064x}", f"norm/{i}", json.dumps([f"public:{src}"]), now),
            )
            if i % 10 == 0:
                ec.execute("INSERT INTO evd_snapshot_attachments(snapshot_id, receipts) VALUES (%s, '[]'::jsonb)", (snp,))
            ec.execute(
                "INSERT INTO evd_extraction_revisions(id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings) "
                "VALUES (%s, %s, 'proc.test@0.1.0', 'INF-PROC', '1.12.6', '[]'::jsonb, 'ok', '[]'::jsonb)",
                (rev, snp),
            )
            ec.execute(
                "INSERT INTO evd_evidence_refs(id, snapshot_id, pipeline_version, locator, quote_hash) "
                "VALUES (%s, %s, 'doc.html@1.0.0', '{\"block\":0,\"char_start\":0,\"char_end\":1}'::jsonb, %s)",
                (ev, snp, "sha256:" + "a" * 64),
            )

            dc.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                (fid, src, f"k-{i}"),
            )
            dc.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                (fid, json.dumps(content, ensure_ascii=False), f"sha256:{i+2:064x}", snp, rev, json.dumps([f"public:{src}"]), now, now),
            )
            dc.execute(
                "INSERT INTO dom_proc_notices_current("
                "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                "buyer_name, winner_names, categories, region_code, budget_cny, award_amount_cny, "
                "published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                ") VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'notice_body', false)",
                (
                    fid, src, ntype, pcat, title, buyer,
                    [winner] if ntype == "award" else [],
                    cats, region,
                    1000000 if ntype == "tender" else None,
                    500000 if ntype in ("award", "contract") else None,
                    now, now, now, now,
                ),
            )
        ec.commit()
        dc.commit()


def test_golden_bench_fixed_reproducibility_random_unseen_and_regression(bench_dbs, tmp_path):
    dom_dsn, evd_dsn = bench_dbs
    _seed_stratified_db(dom_dsn, evd_dsn, count=320)

    out_fixed1 = tmp_path / "fixed1.json"
    out_fixed2 = tmp_path / "fixed2.json"
    rc1 = cli_main(["--dom-dsn", dom_dsn, "--evd-dsn", evd_dsn, "--seed", "fixed", "--min-score", "95.0", "--out", str(out_fixed1)])
    rc2 = cli_main(["--dom-dsn", dom_dsn, "--evd-dsn", evd_dsn, "--seed", "fixed", "--min-score", "95.0", "--out", str(out_fixed2)])
    assert rc1 == 0 and rc2 == 0
    c1 = json.loads(out_fixed1.read_text(encoding="utf-8"))
    c2 = json.loads(out_fixed2.read_text(encoding="utf-8"))
    assert c1["sample_size"] == 200
    assert c1["sample_ids_sha256"] == c2["sample_ids_sha256"]
    assert c1["sample_ids"] == c2["sample_ids"]
    assert c1["composite_score"] == 100.0
    assert c1["peak_rss_mb"] > 0

    # Random unseen 100-sample draw excluding fixed 200 IDs
    out_rand = tmp_path / "rand.json"
    rc_rand = cli_main([
        "--dom-dsn", dom_dsn,
        "--evd-dsn", evd_dsn,
        "--seed", "random",
        "--exclude-ids-from", str(out_fixed1),
        "--min-score", "95.0",
        "--out", str(out_rand),
    ])
    assert rc_rand == 0
    cr = json.loads(out_rand.read_text(encoding="utf-8"))
    assert cr["seed_mode"] == "random"
    assert cr["sample_size"] == 100
    assert set(cr["sample_ids"]).isdisjoint(set(c1["sample_ids"]))

    # Compare baseline regression check fails when baseline score is higher than current
    inflated_base = tmp_path / "inflated_base.json"
    inflated_base.write_text(json.dumps({**c1, "composite_score": 100.0}))
    with psycopg.connect(dom_dsn) as dc:
        dc.execute("UPDATE dom_proc_notices_current SET buyer_name = NULL WHERE fact_id = ANY(%s)", (c1["sample_ids"][:10],))
        dc.commit()
    rc_reg = cli_main([
        "--dom-dsn", dom_dsn,
        "--evd-dsn", evd_dsn,
        "--seed", "fixed",
        "--compare-baseline", str(inflated_base),
        "--max-regression", "0.2",
    ])
    assert rc_reg == 1


def test_golden_bench_offline_corpus_mode(tmp_path):
    out = tmp_path / "offline_corpus.json"
    rc = cli_main([
        "--corpus-dir", str(CORPUS_DIR),
        "--packs", str(PACKS_DIR),
        "--seed", "fixed",
        "--out", str(out),
    ])
    assert rc == 0
    card = json.loads(out.read_text(encoding="utf-8"))
    assert card["verdict"] == "PASS"
    assert card["sample_size"] >= 20
    assert card["axis_scores"]["evidence_valid"] == 1.0


def test_golden_bench_excludes_staged_sources(bench_dbs, tmp_path):
    """Wave 16E-2: mq-golden-bench excludes staged/revoked sources so public search corpus isn't diluted by hidden stubs."""
    dom_dsn, evd_dsn = bench_dbs
    _seed_stratified_db(dom_dsn, evd_dsn, count=40)
    with psycopg.connect(dom_dsn) as dc:
        # Mark half of the notices as coming from staged sources with missing buyer/category fields.
        rows = dc.execute("SELECT fact_id FROM dom_proc_notices_current ORDER BY fact_id ASC LIMIT 16").fetchall()
        staged_ids = [r[0] for r in rows]
        dc.execute(
            "UPDATE dom_proc_notices_current SET source_id = 'china-post-cg', buyer_name = NULL, procurement_category = NULL WHERE fact_id = ANY(%s)",
            (staged_ids[:8],),
        )
        dc.execute(
            "UPDATE dom_proc_notices_current SET source_id = 'scbid-zbxx', buyer_name = NULL, procurement_category = NULL WHERE fact_id = ANY(%s)",
            (staged_ids[8:],),
        )
        dc.commit()

    out = tmp_path / "active_only.json"
    rc = cli_main([
        "--dom-dsn", dom_dsn,
        "--evd-dsn", evd_dsn,
        "--packs", str(PACKS_DIR),
        "--seed", "fixed",
        "--min-score", "95.5",
        "--out", str(out),
    ])
    assert rc == 0
    card = json.loads(out.read_text(encoding="utf-8"))
    assert card["sample_size"] == 24
    assert set(card["sample_ids"]).isdisjoint(set(staged_ids))
    assert card["composite_score"] == 100.0
