"""W3-E regression tests: single-lot subpackage max_price, 新产业 excludes, and split/unify clusters."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import os
import random
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from sqlalchemy import text

from miaoqia import domain_intelligence
from miaoqia.domain_intelligence.application.clusters import (
    split_multi_project_clusters,
    unify_project_clusters,
)
from miaoqia.domain_intelligence.domain.award_lines import extract_award_lines
from miaoqia.kernel import db, ids, reqctx
from miaoqia.sdk import canon


def _db_url(admin: str, user: str, dbname: str) -> str:
    u = urlsplit(admin)
    return urlunsplit((u.scheme, f"{user}:pw@{u.hostname}:{u.port or 5432}", f"/{dbname}", u.query, ""))


def test_single_lot_subpackage_max_price_prefers_lot_level():
    fact = {
        "id": "ntc_01M9F4H3TTH2JBZ2CZY6BT15CT",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "河南省疾病预防控制局传染病监测预警与应急指挥能力提升2025年项目"},
        "buyer": {"name_raw": "河南省疾病预防控制局"},
        "location": {"code": "410000"},
        "published_at": {"value": "2026-12-10T01:00:00Z"},
        "observed_at": "2026-12-10T02:00:00Z",
        "recorded_at": "2026-12-10T02:00:00Z",
        "budget": {"value": "13079600", "currency": "CNY"},
        "max_price": {"value": "13079600", "currency": "CNY"},
        "lots": [
            {
                "lot_key": "豫政采(2)20252350-5",
                "name": {"value": "第三方软件测试服务"},
                "budget": {"value": "146400", "currency": "CNY"},
                "max_price": {"value": "146400", "currency": "CNY"},
            }
        ],
        "rights_tags": ["public:henan-government-procurement-home"],
    }
    rows = extract_award_lines(
        fact,
        source_id="henan-government-procurement-home",
        cluster_id="pcl_01MAD4ETC58D1WHC5MCXCDNSCV",
        project_id="pp_01M9F4H3VE0D7XKEYE09DJEVGW",
        first_observed_at=datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc),
    )
    assert len(rows) == 1
    assert rows[0]["budget_cny"] == Decimal("146400")
    assert rows[0]["max_price_cny"] == Decimal("146400")


def test_xinchanye_excludes_non_medical_companies():
    expands, excludes = canon.expand_org_query("新产业")
    assert "深圳市新产业生物医学工程股份有限公司" in expands
    for tok in ("东新产业", "更新产业", "三新产业", "新产业服务", "新产业运营", "新产业管理"):
        assert tok in excludes, f"missing exclude {tok} in {excludes}"
    for non_med in (
        "安徽东新产业服务有限公司",
        "天津金河城市更新产业运营有限公司",
        "上海三新产业管理有限公司",
    ):
        assert any(ex in non_med for ex in excludes), f"should exclude {non_med}"


def test_epc_and_survey_design_single_lot_consortium_folding():
    now_iso = "2026-12-10T02:00:00Z"
    cases = [
        (
            "S320八里河至半岗段改扩建工程一期中标结果公告",
            "works",
            {"value": "59365282.55", "currency": "CNY"},
            ["中铁二十局集团有限公司", "颍上交能建设工程有限公司"],
        ),
        (
            "光储充智慧能源停车场（EPC）项目（第二批）（二次）中标结果公示",
            "works",
            None,
            ["福建欣泷建设有限公司(广西建工集团第二安装建设有限公司", "中联合创设计有限公司)"],
        ),
        (
            "颍州区“十五五”农村供水保障工程项目勘察设计中标结果公告",
            "services",
            None,
            ["安徽省阜阳市水利规划设计院有限公司", "安徽省阜阳市勘测院有限公司"],
        ),
    ]
    for title, pcat, award_amt, winner_names in cases:
        fact = {
            "id": ids.new("ntc"),
            "version": 1,
            "notice_type": "award",
            "title": {"value": title},
            "procurement_category": pcat,
            "buyer": {"name_raw": "测试采购人"},
            "location": {"code": "341200"},
            "published_at": {"value": "2026-12-10T01:00:00Z"},
            "observed_at": now_iso,
            "recorded_at": now_iso,
            "lots": [
                {
                    "lot_key": "1",
                    "bid_results": [
                        {
                            "id": ids.new("bdr"),
                            "stage": "award",
                            "is_winner": True,
                            "result_kind": "contract_award",
                            "bidder": {"name_raw": nm},
                        }
                        for nm in winner_names
                    ],
                }
            ],
            "rights_tags": ["public:anhui-ggzy-construction"],
        }
        if award_amt is not None:
            fact["award_amount"] = award_amt
        rows = extract_award_lines(
            fact,
            source_id="anhui-ggzy-construction",
            cluster_id=ids.new("pcl"),
            project_id=ids.new("pp"),
            first_observed_at=datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc),
        )
        assert len(rows) == 2, f"{title}: expected 2 rows, got {len(rows)}"
        assert sum(1 for r in rows if r["is_lead"]) == 1, f"{title}: expected exactly 1 lead: {rows}"
        assert sum(1 for r in rows if r["winner_role"] == "winner") == 1, f"{title}: {rows}"
        assert sum(1 for r in rows if r["winner_role"] == "consortium_member") == 1, f"{title}: {rows}"


def test_split_and_unify_keep_one_cluster_per_project_real_pg():
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    name = f"w3ecl_{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
        c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
    owner_dsn = _db_url(admin, f"{name}_owner", name)
    try:
        db.migrate(owner_dsn, domain_intelligence.MIGRATIONS)
        dom_db = db.Database(owner_dsn)
        pp_a = ids.new("pp")
        pp_b = ids.new("pp")
        f1, f2, f3 = ids.new("ntc"), ids.new("ntc"), ids.new("ntc")
        cid_mix = ids.new("pcl")
        cid_b_existing = ids.new("pcl")
        now = datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)
        with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
            for ord_idx, (fid, pid) in enumerate(((f1, pp_a), (f2, pp_b), (f3, pp_b)), start=1):
                conn.execute(
                    text("""
                        INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                        VALUES (:fid, 'INF-PROC', 'tendering.notice', 'national-public-resources', :fid, :ord, 1)
                    """),
                    {"fid": fid, "ord": ord_idx},
                )
                conn.execute(
                    text("""
                        INSERT INTO dom_fact_versions(
                            fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref,
                            changed_fields, rights_tags, observed_at, recorded_at, derivation_key
                        ) VALUES (
                            :fid, 1, jsonb_build_object('classification', 'public', 'notice_type', 'award'),
                            'sha256:' || repeat('0', 64), '0.1.0', :snp, :rev,
                            '["/title"]'::jsonb, '["public:national-public-resources"]'::jsonb, :t0, :t0, 'base'
                        )
                    """),
                    {"fid": fid, "snp": ids.new("snp"), "rev": ids.new("exr"), "t0": now},
                )
                conn.execute(
                    text("""
                        INSERT INTO dom_proc_notices_current(
                            fact_id, current_version, source_id, notice_type, title, project_id, project_stage,
                            region_code, categories, published_at, observed_at, recorded_at,
                            first_observed_at, published_at_source, published_at_estimated
                        ) VALUES (
                            :fid, 1, 'national-public-resources', 'award', '测试项目结果公告', :pid, 'awarded',
                            '320100', ARRAY['medical_equipment']::text[], :t0, :t0, :t0, :t0, 'notice_body', false
                        )
                    """),
                    {"fid": fid, "pid": pid, "t0": now},
                )
                conn.execute(
                    text("""
                        INSERT INTO dom_notice_canonical_keys(
                            fact_id, fact_version, source_id, source_tier, notice_type, stage_bucket,
                            scope, core_title_norm, body_sha256, body_simhash,
                            simhash_b0, simhash_b1, simhash_b2, simhash_b3,
                            effective_pub_at, code_high_entropy, project_id
                        ) VALUES (
                            :fid, 1, 'national-public-resources', 1, 'award', 'award',
                            'main', '测试项目', 'sha256:' || repeat('0', 64), 0,
                            0, 0, 0, 0, :t0, false, :pid
                        )
                    """),
                    {"fid": fid, "pid": pid, "t0": now},
                )
            conn.execute(
                text("INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, member_count, rep_fact_id) VALUES (:c1, :k1, 'main', 2, :f1), (:c2, :k2, 'main', 1, :f3)"),
                {"c1": cid_mix, "k1": f"main|{cid_mix}", "f1": f1, "c2": cid_b_existing, "k2": f"main|{cid_b_existing}", "f3": f3},
            )
            conn.execute(
                text("INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_rule, match_tier, confidence) VALUES (:c1, :f1, 'national-public-resources', 'seed', 1, 1.0), (:c1, :f2, 'national-public-resources', 'seed', 1, 1.0), (:c2, :f3, 'national-public-resources', 'seed', 1, 1.0)"),
                {"c1": cid_mix, "c2": cid_b_existing, "f1": f1, "f2": f2, "f3": f3},
            )

        with reqctx.use(reqctx.service("domain-intelligence")):
            split_res = split_multi_project_clusters(dom_db, dry_run=False)
            assert split_res["clusters_split"] == 1
            assert split_res["new_clusters_created"] == 0, f"should reuse existing pure cluster: {split_res}"

            # Also verify unify_project_clusters collapses two separate clusters of the same pp_* even if sequences differ.
            cid_b2 = ids.new("pcl")
            f4 = ids.new("ntc")
            with dom_db.tx() as conn:
                conn.execute(
                    text("INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) VALUES (:fid, 'INF-PROC', 'tendering.notice', 'national-public-resources', :fid, 4, 1)"),
                    {"fid": f4},
                )
                conn.execute(
                    text("""
                        INSERT INTO dom_fact_versions(
                            fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref,
                            changed_fields, rights_tags, observed_at, recorded_at, derivation_key
                        ) VALUES (
                            :fid, 1, jsonb_build_object('classification', 'public', 'notice_type', 'award'),
                            'sha256:' || repeat('0', 64), '0.1.0', :snp, :rev,
                            '["/title"]'::jsonb, '["public:national-public-resources"]'::jsonb, :t0, :t0, 'base'
                        )
                    """),
                    {"fid": f4, "snp": ids.new("snp"), "rev": ids.new("exr"), "t0": now},
                )
                conn.execute(
                    text("""
                        INSERT INTO dom_proc_notices_current(
                            fact_id, current_version, source_id, notice_type, title, project_id, project_stage,
                            region_code, categories, published_at, observed_at, recorded_at,
                            first_observed_at, published_at_source, published_at_estimated
                        ) VALUES (
                            :fid, 1, 'national-public-resources', 'award', '测试项目结果公告', :pid, 'awarded',
                            '320100', ARRAY['medical_equipment']::text[], :t0, :t0, :t0, :t0, 'notice_body', false
                        )
                    """),
                    {"fid": f4, "pid": pp_b, "t0": now},
                )
                conn.execute(
                    text("""
                        INSERT INTO dom_notice_canonical_keys(
                            fact_id, fact_version, source_id, source_tier, notice_type, stage_bucket,
                            scope, core_title_norm, buyer_equiv_key, body_sha256, body_simhash,
                            simhash_b0, simhash_b1, simhash_b2, simhash_b3,
                            effective_pub_at, code_high_entropy, project_id
                        ) VALUES (
                            :fid, 1, 'national-public-resources', 1, 'award', 'award',
                            'main', '测试项目二期', 'uscc:91320000000000000X', 'sha256:' || repeat('1', 64), 0,
                            0, 0, 0, 0, :t0, false, NULL
                        )
                    """),
                    {"fid": f4, "t0": now},
                )
                conn.execute(
                    text("INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, member_count, rep_fact_id) VALUES (:c, :k, 'main', 1, :f)"),
                    {"c": cid_b2, "k": f"main|{cid_b2}", "f": f4},
                )
                conn.execute(
                    text("INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_rule, match_tier, confidence) VALUES (:c, :f, 'national-public-resources', 'seed', 1, 1.0)"),
                    {"c": cid_b2, "f": f4},
                )
                unify_res = unify_project_clusters(conn, emit_outbox=False, acquire_locks=True)
                assert unify_res["unified_projects"] == 1
                assert unify_res["clusters_merged"] == 1
                cnt_b = conn.execute(
                    text("""
                        SELECT count(DISTINCT m.cluster_id)
                        FROM dom_project_cluster_members m
                        JOIN dom_proc_notices_current c ON c.fact_id = m.fact_id
                        WHERE c.project_id = :pid
                    """),
                    {"pid": pp_b},
                ).scalar_one()
                assert cnt_b == 1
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
