"""W3-E regression tests: single-lot subpackage max_price, 新产业 excludes, and split/unify clusters."""
from __future__ import annotations
from pathlib import Path as _LegacyPath
import importlib.util as _legacy_ilu

def _load_legacy_resolve_cluster_line_activity():
    _spec = _legacy_ilu.spec_from_file_location("_legacy_line_activity", _LegacyPath(__file__).resolve().parent / "_legacy_line_activity.py")
    assert _spec is not None and _spec.loader is not None
    _mod = _legacy_ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    return _mod.resolve_cluster_line_activity

resolve_cluster_line_activity = _load_legacy_resolve_cluster_line_activity()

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

                # Per-scope unify: pp_c has 2 'main' clusters + 1 'ancillary:supervision' cluster.
                # The 2 'main' clusters must merge into 1 while the ancillary cluster stays separate.
                pp_c = ids.new("pp")
                f5, f6, f7 = ids.new("ntc"), ids.new("ntc"), ids.new("ntc")
                c_m1, c_m2, c_anc = ids.new("pcl"), ids.new("pcl"), ids.new("pcl")
                for ord_i, (fid, cid, sc, title) in enumerate((
                    (f5, c_m1, "main", "测试多范围项目招标公告"),
                    (f6, c_m2, "main", "测试多范围项目中标公告"),
                    (f7, c_anc, "ancillary:supervision", "测试多范围项目监理招标公告"),
                ), start=10):
                    conn.execute(
                        text("""
                            INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                            VALUES (:fid, 'INF-PROC', 'tendering.notice', 'national-public-resources', :fid, :ord, 1)
                        """),
                        {"fid": fid, "ord": ord_i},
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
                                :fid, 1, 'national-public-resources', 'award', :title, :pid, 'awarded',
                                '320100', ARRAY['works']::text[], :t0, :t0, :t0, :t0, 'notice_body', false
                            )
                        """),
                        {"fid": fid, "title": title, "pid": pp_c, "t0": now},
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
                                :sc, :title, 'uscc:91320000000000000Y', 'sha256:' || repeat('2', 64), 0,
                                0, 0, 0, 0, :t0, false, :pid
                            )
                        """),
                        {"fid": fid, "sc": sc, "title": title, "pid": pp_c, "t0": now},
                    )
                    conn.execute(
                        text("INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, member_count, rep_fact_id) VALUES (:c, :k, :sc, 1, :f)"),
                        {"c": cid, "k": f"{sc}|{cid}", "sc": sc, "f": fid},
                    )
                    conn.execute(
                        text("INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_rule, match_tier, confidence) VALUES (:c, :f, 'national-public-resources', 'seed', 1, 1.0)"),
                        {"c": cid, "f": fid},
                    )
                unify_c = unify_project_clusters(conn, emit_outbox=False, acquire_locks=True)
                assert unify_c["unified_projects"] == 1
                assert unify_c["clusters_merged"] == 1
                scopes_c = conn.execute(
                    text("""
                        SELECT k.scope, count(DISTINCT m.cluster_id)
                        FROM dom_project_cluster_members m
                        JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                        WHERE k.project_id = :pid
                        GROUP BY k.scope
                        ORDER BY k.scope
                    """),
                    {"pid": pp_c},
                ).all()
                assert scopes_c == [("ancillary:supervision", 1), ("main", 1)]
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


def test_w3e3_same_day_higher_rebid_and_post_award_candidate():
    from miaoqia.domain_intelligence.domain.lifecycle import (
        active_retender_after_award_stage,
        compute_project_stage,
        derive_lot_status,
        extract_rebid_round,
        is_higher_rebid_round,
    )

    assert extract_rebid_round("项目第3次终止公告") == 3
    assert extract_rebid_round("项目第4次公开招标公告") == 4
    assert is_higher_rebid_round("项目第4次公开招标公告", "项目第3次终止公告") is True
    assert is_higher_rebid_round("项目第3次公开招标公告", "项目第3次终止公告") is False

    same_day = "2026-12-21T01:00:00Z"
    term_n = {
        "id": "ntc_t3",
        "notice_type": "failure",
        "title": {"value": "长沙市第四医院3D打印设备采购项目第3次终止公告"},
        "published_at": {"value": same_day},
        "observed_at": same_day,
        "lots": [{"lot_key": "1"}],
    }
    tender_n = {
        "id": "ntc_t4",
        "notice_type": "tender",
        "title": {"value": "长沙市第四医院3D打印设备采购项目第4次公开招标公告"},
        "published_at": {"value": same_day},
        "observed_at": same_day,
        "lots": [{"lot_key": "1"}, {"lot_key": "2"}, {"lot_key": "3"}],
    }
    assert derive_lot_status([term_n, tender_n], None) == "open"
    assert compute_project_stage([term_n, tender_n], merged_lots=[{"lot_key": "1", "status": "open"}]) == "announced"

    pub_dt = datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)
    lines = resolve_cluster_line_activity([
        {
            "line_id": "al_term", "fact_id": "ntc_t3", "source_id": "hunan", "notice_type": "failure",
            "stage": "other", "stage_rank": 0, "lot_key_norm": "1",
            "title": term_n["title"]["value"], "published_at": pub_dt, "observed_at": pub_dt,
        },
        {
            "line_id": "al_t1", "fact_id": "ntc_t4", "source_id": "hunan", "notice_type": "tender",
            "stage": "tender", "stage_rank": 1, "lot_key_norm": "1",
            "title": tender_n["title"]["value"], "published_at": pub_dt, "observed_at": pub_dt,
        },
        {
            "line_id": "al_t2", "fact_id": "ntc_t4", "source_id": "hunan", "notice_type": "tender",
            "stage": "tender", "stage_rank": 1, "lot_key_norm": "2",
            "title": tender_n["title"]["value"], "published_at": pub_dt, "observed_at": pub_dt,
        },
    ])
    by_id = {r["line_id"]: r for r in lines}
    assert by_id["al_term"]["is_project_active"] is False
    assert by_id["al_t1"]["is_project_active"] is True
    assert by_id["al_t2"]["is_project_active"] is True

    # Post-award re-issued candidate flips project stage back to candidate_published
    award_m = {
        "id": "ntc_aw",
        "notice_type": "award",
        "title": {"value": "如皋市建设项目十标段中标结果公告"},
        "published_at": {"value": "2026-11-17T01:00:00Z"},
        "observed_at": "2026-11-17T02:00:00Z",
        "lots": [{"lot_key": "1"}],
    }
    reissued_cand = {
        "id": "ntc_cd",
        "notice_type": "candidate",
        "title": {"value": "如皋市建设项目十标段中标候选人公示(重发公告第1次)"},
        "published_at": {"value": "2026-12-14T01:00:00Z"},
        "observed_at": "2026-12-14T02:00:00Z",
        "lots": [{"lot_key": "1"}],
    }
    assert active_retender_after_award_stage([award_m, reissued_cand]) == "candidate_published"
    assert compute_project_stage([award_m, reissued_cand]) == "candidate_published"


def test_w3e3_subpackage_lot_prefix_termination_fallback():

    res = resolve_cluster_line_activity([
        {
            "line_id": "al_tend", "fact_id": "ntc_1", "source_id": "fj", "notice_type": "tender",
            "stage": "tender", "stage_rank": 1, "lot_key_norm": "1-1",
            "title": "闽清县省璜镇人居环境整治项目竞争性磋商公告",
            "published_at": datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc),
        },
        {
            "line_id": "al_fail", "fact_id": "ntc_2", "source_id": "fj", "notice_type": "failure",
            "stage": "other", "stage_rank": 0, "lot_key_norm": "1",
            "title": "闽清县省璜镇人居环境整治项目终止公告（采购包1）",
            "published_at": datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc),
        },
    ])
    by_id = {r["line_id"]: r for r in res}
    assert by_id["al_tend"]["is_project_active"] is False
    assert by_id["al_tend"]["superseded_reason"] == "terminated_or_failed"
    assert by_id["al_fail"]["is_project_active"] is True


def test_w3e3_all_voided_award_emits_single_inactive_other_row():
    fact = {
        "id": "ntc_01MAD9X5Q6MR6NYTWVP727AN50",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "福建省汀州医院手麻管理系统采购项目结果公告（采购包1）"},
        "buyer": {"name_raw": "福建省汀州医院"},
        "location": {"code": "350800"},
        "published_at": {"value": "2026-12-21T01:00:00Z"},
        "observed_at": "2026-12-22T01:00:00Z",
        "recorded_at": "2026-12-22T01:00:00Z",
        "lots": [{"lot_key": "1", "ending": {"ending_type": "voided", "lot_keys": ["1"]}}],
        "rights_tags": ["public:national-public-resources"],
    }
    rows = extract_award_lines(
        fact,
        source_id="national-public-resources",
        cluster_id="pcl_01TESTVOID0000000000000001",
        project_id="pp_01TESTVOID0000000000000001",
    )
    assert len(rows) == 1
    assert rows[0]["stage"] == "other"
    assert rows[0]["stage_rank"] == 0
    assert rows[0]["winner_name"] is None
    assert rows[0]["effective_amount_cny"] is None
    assert rows[0]["is_budget_active"] is False
    assert rows[0]["allocation_method"] == "unallocated"


def test_w3e3_unbalanced_paren_folds_even_with_contract_pricing():
    fact = {
        "id": "ntc_01M85ME595WNAGDKTZFB7WGMZW",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "光储充智慧能源停车场（EPC）项目（第二批）（二次）中标结果公示"},
        "procurement_category": "works",
        "buyer": {"name_raw": "测试采购人"},
        "location": {"code": "350100"},
        "published_at": {"value": "2026-12-10T01:00:00Z"},
        "observed_at": "2026-12-10T02:00:00Z",
        "recorded_at": "2026-12-10T02:00:00Z",
        "lots": [
            {
                "lot_key": "1",
                "conditions": {"contract_pricing": {"value": "设计部分投标报价：17.88%，施工部分投标报价：78%"}},
                "bid_results": [
                    {
                        "id": ids.new("bdr"),
                        "stage": "award",
                        "is_winner": True,
                        "result_kind": "contract_award",
                        "bidder": {"name_raw": "福建欣泷建设有限公司(广西建工集团第二安装建设有限公司"},
                    },
                    {
                        "id": ids.new("bdr"),
                        "stage": "award",
                        "is_winner": True,
                        "result_kind": "contract_award",
                        "bidder": {"name_raw": "中联合创设计有限公司)"},
                    },
                ],
            }
        ],
        "rights_tags": ["public:test"],
    }
    rows = extract_award_lines(
        fact,
        source_id="test",
        cluster_id=ids.new("pcl"),
        project_id=ids.new("pp"),
    )
    assert len(rows) == 2
    assert sum(1 for r in rows if r["is_lead"]) == 1
    assert sum(1 for r in rows if r["winner_role"] == "consortium_member") == 1


def test_w3e4_lot_scoped_failure_keeps_sibling_future_deadline_tender_announced():
    from miaoqia.domain_intelligence.domain.lifecycle import compute_project_stage

    tender_m = {
        "id": "ntc_01M9SV7H9HNE5B9HGPKQ2G533V",
        "notice_type": "tender",
        "title": {"value": "[公开招标]中国铁塔股份有限公司辽宁省分公司2026年第三批次室分疑难站址施工服务采购项目招标公告"},
        "published_at": {"value": "2026-12-14T01:00:00Z"},
        "observed_at": "2026-12-14T02:00:00Z",
        "lots": [
            {
                "lot_key": "1",
                "deadlines": [
                    {"type": "doc_obtain_end", "at": {"value": "2026-12-21T08:30:00Z"}},
                    {"type": "bid_submission", "at": {"value": "2027-01-06T01:00:00Z"}},
                ],
            }
        ],
    }
    fail_lot2 = {
        "id": "ntc_01MAEZ4J46W7SEGX0J3V7DCGZ3",
        "notice_type": "failure",
        "title": {"value": "中国铁塔股份有限公司辽宁省分公司2026年第三批次室分疑难站址施工服务采购项目（标段二）招标失败公示"},
        "published_at": {"value": "2026-12-22T01:00:00Z"},
        "observed_at": "2026-12-22T02:00:00Z",
        "lots": [{"lot_key": "2"}],
    }
    assert compute_project_stage([tender_m, fail_lot2], merged_lots=[{"lot_key": "2", "status": "failed"}]) == "announced"


def test_w3e6_distinct_lot_retender_does_not_revert_contracted_single_lot():
    from miaoqia.domain_intelligence.domain.lifecycle import compute_project_stage

    award_lot1 = {
        "id": "ntc_01MA355QRCKJNA7Z9BAYDSKBA9",
        "notice_type": "award",
        "title": {"value": "金海街道2026年度两网融合运营项目的中标（成交）结果公告"},
        "published_at": {"value": "2026-12-02T05:23:54Z"},
        "observed_at": "2026-12-02T06:00:00Z",
        "lots": [{"lot_key": "2026年两网融合运营服务经费（一）", "name": {"value": "2026年两网融合运营服务经费（一）"}}],
    }
    contract_lot1 = {
        "id": "ntc_01MA2P1YDGSD5H8R5A9HGAWT4Q",
        "notice_type": "contract",
        "title": {"value": "金海街道2026年度两网融合运营项目的合同公告"},
        "published_at": {"value": "2026-12-04T01:36:25Z"},
        "observed_at": "2026-12-04T02:00:00Z",
        "lots": [{"lot_key": "1"}],
    }
    retender_lot2 = {
        "id": "ntc_01M9BBT51CM4H3R430PEPBZVAG",
        "notice_type": "tender",
        "title": {"value": "金海街道2026年度两网融合运营项目第1次再次采购的公开招标公告"},
        "published_at": {"value": "2026-12-09T00:00:00Z"},
        "observed_at": "2026-12-09T01:00:00Z",
        "lots": [{"lot_key": "1", "name": {"value": "2026年两网融合运营服务经费（二）"}}],
    }
    merged_lot1 = [{"lot_key": "2026年两网融合运营服务经费（一）", "name": {"value": "2026年两网融合运营服务经费（一）"}, "status": "awarded"}]
    assert compute_project_stage([award_lot1, contract_lot1, retender_lot2], merged_lots=merged_lot1) == "contracted"

    retender_same_lot1 = {
        **retender_lot2,
        "lots": [{"lot_key": "1", "name": {"value": "2026年两网融合运营服务经费（一）"}}],
    }
    assert compute_project_stage([award_lot1, contract_lot1, retender_same_lot1], merged_lots=merged_lot1) == "announced"


def test_w3e7_project_link_derived_cache_and_member_amounts_parity():
    from miaoqia.domain_intelligence.application import queries as qmod

    pid = "pp_01M9TESTW3E7CACHE000000001"
    nid1 = "ntc_01M9TESTW3E7MEMBER0000001"
    nid2 = "ntc_01M9TESTW3E7MEMBER0000002"
    pdoc_v1 = {
        "version": 1,
        "classification": "public",
        "stage": "awarded",
        "title": {"value": "测试项目"},
        "notice_ids": [nid1],
        "notice_refs": [{"id": nid1, "version": 1}],
        "location": {"code": "330000"},
    }
    member_v1 = {
        "id": nid1,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "测试项目招标公告"},
        "published_at": {"value": "2026-12-01T00:00:00Z"},
        "location": {"code": "330106"},
        "budget": {"value": "123456.00", "currency": "CNY"},
        "lots": [{"lot_key": "1", "budget": {"value": "123456.00", "currency": "CNY"}}],
    }
    qmod._PROJECT_LINK_DERIVED_CACHE.clear()
    try:
        out1 = qmod.Queries._finalize_project_links(
            {nid1: (pid, pdoc_v1)},
            {(nid1, 1): member_v1},
        )
        assert out1[nid1]["project_effective_amount_cny"] == 123456.0
        assert out1[nid1]["project_region"] == "330106"

        # Cache hit works even with empty member_contents dict for the exact same (pid, version, refs).
        out1_cached = qmod.Queries._finalize_project_links(
            {nid1: (pid, pdoc_v1)},
            {},
        )
        assert out1_cached[nid1] == out1[nid1]

        # New project version invalidates cleanly and picks up new member amount/region.
        pdoc_v2 = {
            **pdoc_v1,
            "version": 2,
            "notice_ids": [nid1, nid2],
            "notice_refs": [{"id": nid1, "version": 1}, {"id": nid2, "version": 1}],
        }
        member_v2 = {
            "id": nid2,
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "测试项目变更公告"},
            "published_at": {"value": "2026-12-05T00:00:00Z"},
            "location": {"code": "330106"},
            "budget": {"value": "250000.00", "currency": "CNY"},
        }
        out2 = qmod.Queries._finalize_project_links(
            {nid1: (pid, pdoc_v2)},
            {(nid1, 1): member_v1, (nid2, 1): member_v2},
        )
        assert out2[nid1]["project_effective_amount_cny"] == 250000.0
    finally:
        qmod._PROJECT_LINK_DERIVED_CACHE.clear()

    # Guard that _load_member_contents_conn SQL keeps budget/max_price/award_amount/bid_results.
    src = open(qmod.__file__, encoding="utf-8").read()
    idx = src.index("def _load_member_contents_conn")
    chunk = src[idx:idx + 3500]
    for fld in ("'budget'", "'max_price'", "'award_amount'", "'bid_results'"):
        assert fld in chunk, f"missing {fld} in _load_member_contents_conn SQL projection"


def test_w3e8_umbrella_unlabelled_award_winner_subbuckets():

    rows = [
        {
            "line_id": "al_w1_old", "fact_id": "ntc_1", "source_id": "zjgp", "notice_type": "award",
            "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": "嘉兴健资医疗器械有限公司",
            "title": "海宁市紧密型医共体医疗设备项目中标(成交)结果公告",
            "lot_amount_cny": Decimal("560000"), "pro_rata_amount_cny": Decimal("560000"),
            "effective_amount_cny": Decimal("560000"),
            "published_at": datetime(2026, 10, 22, 11, 13, tzinfo=timezone.utc),
        },
        {
            "line_id": "al_w1_new", "fact_id": "ntc_2", "source_id": "zjgp", "notice_type": "award",
            "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": "嘉兴健资医疗器械有限公司",
            "title": "海宁市紧密型医共体医疗设备项目中标(成交)结果公告",
            "lot_amount_cny": Decimal("7873000"), "pro_rata_amount_cny": Decimal("7873000"),
            "effective_amount_cny": Decimal("7873000"),
            "published_at": datetime(2026, 11, 4, 11, 16, tzinfo=timezone.utc),
        },
        {
            "line_id": "al_w2", "fact_id": "ntc_3", "source_id": "zjgp", "notice_type": "award",
            "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": "杭州轩柏贸易有限公司",
            "title": "海宁市紧密型医共体医疗设备项目中标(成交)结果公告",
            "lot_amount_cny": Decimal("3775000"), "pro_rata_amount_cny": Decimal("3775000"),
            "effective_amount_cny": Decimal("3775000"),
            "published_at": datetime(2026, 11, 23, 10, 55, tzinfo=timezone.utc),
        },
        {
            "line_id": "al_w3", "fact_id": "ntc_4", "source_id": "zjgp", "notice_type": "award",
            "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": "浙江省医疗健康集团医药有限公司",
            "title": "海宁市紧密型医共体医疗设备项目中标(成交)结果公告",
            "lot_amount_cny": Decimal("11600000"), "pro_rata_amount_cny": Decimal("11600000"),
            "effective_amount_cny": Decimal("11600000"),
            "published_at": datetime(2026, 11, 23, 10, 55, 41, tzinfo=timezone.utc),
        },
    ]
    res = resolve_cluster_line_activity(rows)
    by_id = {r["line_id"]: r for r in res}
    assert by_id["al_w1_old"]["is_project_active"] is False
    assert by_id["al_w1_old"]["superseded_reason"] == "same_stage_duplicate"
    assert by_id["al_w1_new"]["is_project_active"] is True
    assert by_id["al_w2"]["is_project_active"] is True
    assert by_id["al_w3"]["is_project_active"] is True
    for lid in ("al_w1_new", "al_w2", "al_w3"):
        assert by_id[lid]["lot_key_norm"].startswith("1::w:")
    active_sum = sum(r["pro_rata_amount_cny"] for r in res if r["is_project_active"])
    assert active_sum == Decimal("23248000")


def test_w3e8_umbrella_subbuckets_skip_amendment_correction_and_termination():

    base = [
        {
            "line_id": "al_1", "fact_id": "ntc_1", "source_id": "s", "notice_type": "award",
            "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": "供应商甲有限公司", "title": "某设备采购结果公告",
            "lot_amount_cny": Decimal("100000"), "pro_rata_amount_cny": Decimal("100000"),
            "effective_amount_cny": Decimal("100000"),
            "published_at": datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc),
        },
        {
            "line_id": "al_2", "fact_id": "ntc_2", "source_id": "s", "notice_type": "award",
            "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": "供应商乙有限公司", "title": "某设备采购结果公告",
            "lot_amount_cny": Decimal("120000"), "pro_rata_amount_cny": Decimal("120000"),
            "effective_amount_cny": Decimal("120000"),
            "published_at": datetime(2026, 11, 5, 1, 0, tzinfo=timezone.utc),
        },
    ]

    # Amendment must keep default slot '1' supersession.
    amend_case = [dict(base[0]), {**base[1], "notice_type": "amendment"}]
    out_amend = resolve_cluster_line_activity(amend_case)
    assert sum(int(r["is_project_active"]) for r in out_amend) == 1
    assert all(r["lot_key_norm"] == "1" for r in out_amend)

    # Correction title must keep default slot '1' supersession.
    corr_case = [dict(base[0]), {**base[1], "title": "某设备采购结果更正公告"}]
    out_corr = resolve_cluster_line_activity(corr_case)
    assert sum(int(r["is_project_active"]) for r in out_corr) == 1
    assert all(r["lot_key_norm"] == "1" for r in out_corr)

    # Default-slot termination blocks winner sub-bucketing.
    term_case = [
        dict(base[0]),
        dict(base[1]),
        {
            "line_id": "al_term", "fact_id": "ntc_3", "source_id": "s", "notice_type": "termination",
            "stage": "other", "stage_rank": 0, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": None, "title": "某设备采购终止公告",
            "published_at": datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc),
        },
    ]
    out_term = {r["line_id"]: r for r in resolve_cluster_line_activity(term_case)}
    assert out_term["al_1"]["is_project_active"] is False
    assert out_term["al_2"]["is_project_active"] is False
    assert out_term["al_term"]["is_project_active"] is True


def test_w3e8_cross_stage_contract_supersedes_matching_winner_subbucket_only():

    rows = [
        {
            "line_id": "al_a1", "fact_id": "ntc_a1", "source_id": "zjgp", "notice_type": "award",
            "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": "供应商甲有限公司", "title": "某医疗设备项目中标公告",
            "lot_amount_cny": Decimal("200000"), "pro_rata_amount_cny": Decimal("200000"),
            "effective_amount_cny": Decimal("200000"),
            "published_at": datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc),
        },
        {
            "line_id": "al_a2", "fact_id": "ntc_a2", "source_id": "zjgp", "notice_type": "award",
            "stage": "award", "stage_rank": 2, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": "供应商乙有限公司", "title": "某医疗设备项目中标公告",
            "lot_amount_cny": Decimal("350000"), "pro_rata_amount_cny": Decimal("350000"),
            "effective_amount_cny": Decimal("350000"),
            "published_at": datetime(2026, 11, 2, 1, 0, tzinfo=timezone.utc),
        },
        {
            "line_id": "al_c1", "fact_id": "ntc_c1", "source_id": "zjgp", "notice_type": "contract",
            "stage": "contract", "stage_rank": 3, "lot_key_norm": "1", "lot_name": None, "fact_lot_count": 1,
            "is_lead": True, "winner_name": "供应商甲有限公司", "title": "某医疗设备项目合同公告",
            "lot_amount_cny": Decimal("200000"), "pro_rata_amount_cny": Decimal("200000"),
            "effective_amount_cny": Decimal("200000"),
            "published_at": datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc),
        },
    ]
    res = resolve_cluster_line_activity(rows)
    by_id = {r["line_id"]: r for r in res}
    assert by_id["al_a1"]["is_project_active"] is False
    assert by_id["al_a1"]["superseded_reason"] == "higher_stage"
    assert by_id["al_c1"]["is_project_active"] is True
    assert by_id["al_a2"]["is_project_active"] is True
    assert by_id["al_c1"]["lot_key_norm"] == by_id["al_a1"]["lot_key_norm"]
    assert by_id["al_c1"]["lot_key_norm"].startswith("1::w:")
    assert sum(r["pro_rata_amount_cny"] for r in res if r["is_project_active"]) == Decimal("550000")
