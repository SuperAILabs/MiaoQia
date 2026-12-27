"""Real-PostgreSQL and mock-HTTP tests for mq-invariant-gate (INV-01..INV-07)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import random
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from miaoqia import acquisition, domain_intelligence, entity_graph, evidence
from miaoqia.domain_intelligence.domain.award_lines import award_line_id_for
from miaoqia.entity_graph.api.procurement_mentions import public_org_id_for
from miaoqia.kernel import db, ids, reqctx
from miaoqia.runtime_data.award_lines_backfill import _resolve_excluded_sources
from miaoqia.runtime_data.converge import CascadeReconciler
from miaoqia.runtime_data.invariant_gate import (
    check_inv01_evidence_integrity,
    check_inv02_clustering_hygiene,
    check_inv03_temporal_and_regions,
    check_inv04_canon_and_org_dossiers,
    check_inv05_yield_and_classification,
    check_inv06_rights_access_and_watches,
    check_inv07_parity_replay_and_smoke,
    check_inv10_metamorphic_cross_surface,
    main as cli_main,
    run_invariant_gate,
)
from miaoqia.runtime_data.quality_common import build_ssl_context, load_source_catalog_sets

REPO = Path(__file__).resolve().parents[4]
PACKS_DIR = REPO / "packs"


def _admin_dsn(admin: str, user: str, dbname: str) -> str:
    u = urlsplit(admin)
    return urlunsplit((u.scheme, f"{user}:pw@{u.hostname}:{u.port or 5432}", f"/{dbname}", u.query, ""))


@pytest.fixture
def gate_dbs():
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    created: list[str] = []

    def make():
        name = f"invg{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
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
        dom, evd, ent, acq, search = make(), make(), make(), make(), make()
        db.migrate(dom["owner"], domain_intelligence.MIGRATIONS)
        db.migrate(evd["owner"], evidence.MIGRATIONS)
        db.migrate(ent["owner"], entity_graph.MIGRATIONS)
        db.migrate(acq["owner"], acquisition.MIGRATIONS)
        with psycopg.connect(search["owner"], autocommit=True) as sc:
            for sql_path in sorted((REPO / "services/subsystems/search/migrations").glob("*.sql")):
                up_sql = sql_path.read_text(encoding="utf-8").split("-- +goose Down")[0]
                up_sql = up_sql.replace("${MIAOQIA_DB_APP_ROLE}", f"{search['name']}_app")
                sc.execute(up_sql)
            for sql_path in sorted((REPO / "services/subsystems/search/publicmigrations").glob("*.sql")):
                up_sql = sql_path.read_text(encoding="utf-8").split("-- +goose Down")[0]
                up_sql = up_sql.replace("${MIAOQIA_DB_APP_ROLE}", f"{search['name']}_app")
                sc.execute(up_sql)
        yield {
            "dom": dom["owner"],
            "evd": evd["owner"],
            "ent": ent["owner"],
            "acq": acq["owner"],
            "search_owner": search["owner"],
            "search_app": search["app"],
        }
    finally:
        for name in created:
            with psycopg.connect(admin, autocommit=True) as c:
                c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
                c.execute(f"DROP ROLE IF EXISTS {name}_owner")
                c.execute(f"DROP ROLE IF EXISTS {name}_app")


class _MockServer:
    def __init__(self, state: dict):
        self.state = state
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: ARG002
                return

            def _send(self, code: int, body: dict | None):
                self.send_response(code)
                if body is None:
                    self.end_headers()
                    return
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict:
                n = int(self.headers.get("Content-Length") or "0")
                return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

            def do_GET(self):  # noqa: N802
                s = outer.state
                if self.path == "/openapi.json":
                    self._send(200, {"openapi": "3.1.0", "paths": {"/v1/search": {}, "/v1/organizations/lookup": {}}})
                elif self.path.startswith("/v1/organizations/lookup"):
                    self._send(200, {"items": [{"org_id": s["org_id"], "name": s["winner"], "identity_basis": "name_only",
                                                "registry_confirmed": False, "mention_count": 1, "award_count": 1, "buyer_count": 0}]})
                elif self.path == f"/v1/objects/{s['org_id']}":
                    self._send(s.get("org_status", 200), {"object_id": s["org_id"], "name": s["winner"]})
                elif self.path in {
                    f"/v1/objects/{s['org_id']}/sections/summary",
                    f"/v1/objects/{s['org_id']}/sections/registration",
                    f"/v1/objects/{s['org_id']}/sections/won_history",
                }:
                    self._send(s.get("org_section_status", s.get("org_status", 200)), {"status": "ok"})
                elif self.path.startswith("/v1/objects/org_0000"):
                    self._send(404, {"code": "object_not_found"})
                elif self.path.startswith("/v1/objects/") and "/sections/eligibility" in self.path:
                    self._send(200, {"status": "ok", "items": [{"text": "具有有效的医疗器械经营许可证"}]})
                elif self.path.startswith("/v1/objects/") and "/sections/summary" in self.path:
                    pp_fallback = self.path.split("/")[3]
                    self._send(200, {"status": "ok", "items": s.get("summary_items", [{"id": s.get("pp_id", pp_fallback), "budget": {"value": "2400000"}, "notice_count": 1}])})
                elif self.path.startswith("/v1/objects/") and "/sections/lots" in self.path:
                    self._send(200, {"status": "ok", "items": s.get("lots_items", [])})
                elif self.path.startswith("/v1/objects/") and "/sections/parent_projects" in self.path:
                    self._send(200, {"status": "ok", "items": []})
                elif self.path.startswith("/v1/objects/"):
                    self._send(200, {"object_id": self.path.split("/")[-1], "status": "ok"})
                elif self.path.startswith("/v1/notices/"):
                    nid = self.path.split("/")[-1]
                    self._send(200, s.get("notice_details", {}).get(nid, {"notice_id": nid, "version": 1}))
                elif self.path == "/v1/search/watches":
                    self._send(200, {"items": list((s.get("watches") or {}).values())})
                elif self.path.startswith("/v1/evidence/"):
                    evid = self.path.split("/")[-1]
                    self._send(200, {"evidence_id": evid, "source": {"url": "https://example.gov.cn/n/1"}})
                elif self.path == "/v1/capabilities":
                    self._send(
                        s.get("capabilities_status", 200),
                        s.get(
                            "capabilities_body",
                            {
                                "coverage": {
                                    "total_notices": s["active_count"],
                                    "by_category": [
                                        {
                                            "category": "medical_equipment",
                                            "notice_count": s["active_count"],
                                            "result_notice_count": s["active_count"],
                                        }
                                    ],
                                }
                            },
                        ),
                    )
                elif self.path == "/_nodes/stats/jvm":
                    self._send(200, {"nodes": {"n1": {"jvm": {"mem": {
                        "heap_used_in_bytes": 268435456,
                        "heap_used_percent": 52,
                        "pools": {"old": {"used_in_bytes": 134217728, "max_in_bytes": 335544320}},
                    }}}}})
                else:
                    self._send(404, {"code": "not_found"})

            def do_POST(self):  # noqa: N802
                s = outer.state
                body = self._read_json()
                if self.path.endswith("/_count"):
                    qstr_c = json.dumps(body, ensure_ascii=False)
                    if '"project_id"' in qstr_c or '"key"' in qstr_c:
                        self._send(200, {"count": s.get("retracted_pp_active_count", 0)})
                    else:
                        self._send(200, {"count": s["active_count"]})
                elif self.path.endswith("/_search"):
                    qstr = json.dumps(body, ensure_ascii=False)
                    if "docvalue_fields" in body:
                        self._send(200, {"hits": {"hits": s.get("os_drift_hits", [])}})
                    elif "orgs" in (body.get("aggs") or {}):
                        fld = body["aggs"]["orgs"]["composite"]["sources"][0]["org"]["terms"]["field"]
                        os_orgs = s.get("os_org_composite") or {
                            "buyer.raw": [s["buyer"]],
                            "winners.raw": [s["winner"]],
                        }
                        vals = os_orgs.get(fld) or []
                        if body["aggs"]["orgs"]["composite"].get("after"):
                            vals = []
                        buckets = [{"key": {"org": v}, "doc_count": 1} for v in vals]
                        self._send(200, {"aggregations": {"orgs": {"buckets": buckets}}})
                    elif "source_ids" in qstr:
                        buckets = [{"key": k, "doc_count": v} for k, v in (s.get("leaked_sources") or {}).items()]
                        self._send(200, {"aggregations": {"by_source": {"buckets": buckets}}})
                    else:
                        if s.get("os_brand_status", 200) != 200:
                            self._send(s["os_brand_status"], {"error": "os_agg_failed"})
                        else:
                            buckets = [{"key": b, "doc_count": 3} for b in s["brands"]]
                            self._send(200, {"aggregations": {"top_brands": {"buckets": buckets}}})
                elif self.path == "/v1/search/analytics":
                    q = body.get("query") or {}
                    tp_val = s.get("analytics_total_projects", 1)
                    if "notice_type" in q or "procurement_category" in q or "category" in q:
                        skey = q.get("notice_type") or q.get("procurement_category") or q.get("category")
                        tp_val = (s.get("slice_analytics_projects") or {}).get(skey, tp_val)
                    tn_val = s.get("analytics_total_notices", s["active_count"])
                    self._send(200, {
                        "total_notices": tn_val,
                        "total_projects": tp_val,
                        "notice_type_breakdown": [{"value": "tender", "notice_count": tn_val}],
                        "stage_breakdown": [{"value": "announced", "notice_count": tn_val}],
                        "top_cities": [{"value": "440300", "label": "深圳市", "notice_count": tn_val}],
                        "top_buyers": [{"value": s["buyer"], "notice_count": 1, "project_count": 1, "amount_sum_cny": 0}],
                        "top_winners": s.get("top_winners") or [{"value": s["winner"], "notice_count": 1, "project_count": 1, "amount_sum_cny": 100000}],
                        "top_candidates": [],
                        "top_brands": [{"value": b, "notice_count": 1, "project_count": 1, "amount_sum_cny": 0} for b in s["brands"]],
                    })
                elif self.path == "/v1/search":
                    q = body.get("query") or {}
                    if body.get("group_by") == "project":
                        hits_map = s.get("slice_group_project_hits") or {}
                        skey = q.get("notice_type") or q.get("procurement_category") or q.get("category") or "global"
                        th_val = hits_map.get(skey, 1)
                        default_facets = {
                            "regions": [],
                            "notice_types": [{"value": "award", "count": hits_map.get("award", 1)}],
                            "procurement_categories": [{"value": "works", "count": hits_map.get("works", 1)}],
                            "categories": [
                                {"value": "it_software", "count": hits_map.get("it_software", 1)},
                                {"value": "medical_equipment", "count": hits_map.get("medical_equipment", 1)},
                            ],
                        }
                        self._send(200, {
                            "total_hits": th_val,
                            "facets": s.get("search_facets", default_facets),
                            "hits": [],
                        })
                    elif body.get("sort") == "published_desc":
                        self._send(200, {"total_hits": 2, "hits": s["sort_hits"]})
                    elif q.get("sme_reserved") is True:
                        self._send(200, {"total_hits": 1, "hits": [{"ref": {"kind": "notice", "id": s.get("f_id", "")}, "summary": {"sme_reserved": True}}]})
                    elif q.get("sme_reserved") is False:
                        self._send(200, {"total_hits": 1, "hits": s["sme_false_hits"]})
                    elif q.get("region") == "100000":
                        self._send(200, {"total_hits": s.get("region_100000_hits", 2), "hits": []})
                    else:
                        self._send(200, {
                            "total_hits": s.get("search_total_hits", 1),
                            "facets": s.get("search_facets", {"regions": []}),
                            "hits": s["search_hits"],
                        })
                elif self.path == "/v1/search/watches":
                    wid = ids.new("swt")
                    s["watches"][wid] = {"id": wid, "name": body["name"], "status": "active", "query": body["query"]}
                    self._send(201, s["watches"][wid])
                else:
                    self._send(404, {"code": "not_found"})

            def do_PATCH(self):  # noqa: N802
                s = outer.state
                wid = self.path.split("/")[-1]
                body = self._read_json()
                w = s["watches"][wid]
                if not s.get("clobber_patch"):
                    w["query"] = {**w["query"], **(body.get("query") or {})}
                else:
                    w["query"] = body.get("query") or {}
                self._send(200, w)

            def do_DELETE(self):  # noqa: N802
                wid = self.path.split("/")[-1]
                outer.state["watches"].pop(wid, None)
                self._send(204, None)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.srv.server_address
        return f"http://{host}:{port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.srv.shutdown()
        self.srv.server_close()


def _seed_clean_corpus(dbs: dict[str, str]):
    now = datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)
    src = "shenzhen-ggzy"
    buyer = "深圳市南山区财政局"
    winner = "迈瑞医疗股份有限公司"
    f_id = ids.new("ntc")
    pp_id = ids.new("pp")
    pcl_id = ids.new("pcl")
    snp_id = ids.new("snp")
    rev_id = ids.new("exr")
    ev_title = ids.new("ev")
    ev_buyer = ids.new("ev")
    ev_win = ids.new("ev")
    profile_key = f"name:{winner}"
    org_id = public_org_id_for(profile_key)

    content = {
        "id": f_id,
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "classification": "public",
        "notice_type": "award",
        "procurement_category": "goods",
        "title": {"value": "深圳市医疗器械采购中标公告", "prov": {"evidence_ref": ev_title}},
        "buyer": {"name_raw": buyer, "prov": {"evidence_ref": ev_buyer}},
        "location": {"region_code": "440305", "raw": "深圳市南山区", "prov": {"evidence_ref": ev_title}},
        "lots": [{
            "lot_key": "1",
            "items": [{"brand": {"value": "迈瑞", "prov": {"evidence_ref": ev_title}}}],
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": winner, "prov": {"evidence_ref": ev_win}},
                "price": {"value": "2400000", "currency": "CNY", "raw": "240万元", "prov": {"evidence_ref": ev_win}},
            }],
        }],
        "published_at": {"value": "2026-12-08T01:00:00Z", "prov": {"evidence_ref": ev_title}},
        "observed_at": "2026-12-08T02:00:00Z",
        "recorded_at": "2026-12-08T02:01:00Z",
    }

    with psycopg.connect(dbs["evd"]) as c:
        c.execute(
            "INSERT INTO evd_snapshots(id, source_id, source_key, seq, normalized_hash, raw_sha256, artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at) "
            "VALUES (%s, %s, %s, 1, %s, %s, %s, %s, 'text/html', 'doc.html@1.0.0', %s::jsonb, %s)",
            (snp_id, src, "k1", "sha256:" + "a" * 64, "sha256:" + "b" * 64, "raw/" + "b" * 64, "normalized/1", json.dumps([f"public:{src}"]), now),
        )
        c.execute(
            "INSERT INTO evd_extraction_revisions(id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings) "
            "VALUES (%s, %s, 'proc.result-notice@0.2.13', 'INF-PROC', '1.12.6', %s::jsonb, 'ok', '[]'::jsonb)",
            (rev_id, snp_id, json.dumps([content])),
        )
        for ev in (ev_title, ev_buyer, ev_win):
            c.execute(
                "INSERT INTO evd_evidence_refs(id, snapshot_id, pipeline_version, locator, quote_hash) "
                "VALUES (%s, %s, 'doc.html@1.0.0', '{\"block\":0,\"char_start\":0,\"char_end\":4}'::jsonb, %s)",
                (ev, snp_id, "sha256:" + "c" * 64),
            )
        c.execute(
            "INSERT INTO evd_live_observations(source_id, notice_key, stream_key, version, source_url) "
            "VALUES (%s, 'k1', 'k1', 1, 'https://example.gov.cn/n/1')",
            (src,),
        )
        c.commit()

    with psycopg.connect(dbs["dom"]) as c:
        c.execute(
            "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
            "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, 'k1', 0, 1)",
            (f_id, src),
        )
        c.execute(
            "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
            "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
            (f_id, json.dumps(content), "sha256:" + "d" * 64, snp_id, rev_id, json.dumps([f"public:{src}"]), now, now),
        )
        c.execute(
            "INSERT INTO dom_proc_notices_current("
            "fact_id, current_version, source_id, notice_type, procurement_category, title, project_code, project_id, "
            "buyer_name, winner_names, region_code, award_amount_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
            ") VALUES (%s, 1, %s, 'award', 'goods', '深圳市医疗器械采购中标公告', 'SZ-2026-001', %s, %s, %s, '440305', 2400000, %s, %s, %s, %s, 'notice_body', false)",
            (f_id, src, pp_id, buyer, [winner], now - timedelta(hours=1), now, now, now),
        )
        c.execute(
            "INSERT INTO dom_notice_canonical_keys("
            "fact_id, fact_version, source_id, source_tier, notice_type, stage_bucket, scope, province_prefix, code_norm, code_high_entropy, buyer_equiv_key, "
            "body_sha256, body_simhash, simhash_b0, simhash_b1, simhash_b2, simhash_b3, effective_pub_at, project_id"
            ") VALUES (%s, 1, %s, 1, 'award', 'award', 'goods', '44', 'SZ2026001', true, 'b1', 's', 1, 1, 1, 1, 1, %s, %s)",
            (f_id, src, now, pp_id),
        )
        c.execute(
            "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
            "VALUES (%s, '44|goods|b1|SZ2026001', 'goods', '44', true, 1, %s)",
            (pcl_id, f_id),
        )
        c.execute(
            "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
            "VALUES (%s, %s, %s, 1, 'exact_code', 1.0)",
            (pcl_id, f_id, src),
        )
        c.commit()

    with psycopg.connect(dbs["ent"]) as c:
        c.execute(
            "INSERT INTO ent_public_org_mentions(fact_id, fact_version, source_id, role, name_raw, name_norm, evidence_ref, field_path, observed_at, recorded_at) "
            "VALUES (%s, 1, %s, 'winner', %s, %s, %s, '/lots/0/bid_results/0/bidder', %s, %s)",
            (f_id, src, winner, winner, ev_win, now, now),
        )
        c.execute(
            "INSERT INTO ent_public_org_profiles(profile_key, identity_basis, display_name, name_norm, mention_count, award_count, buyer_count, first_seen_at, last_seen_at, public_org_id) "
            "VALUES (%s, 'name_only', %s, %s, 1, 1, 0, %s, %s, %s)",
            (profile_key, winner, winner, now, now, org_id),
        )
        c.commit()

    state = {
        "active_count": 1,
        "buyer": buyer,
        "winner": winner,
        "org_id": org_id,
        "brands": ["迈瑞"],
        "watches": {},
        "sort_hits": [
            {"ref": {"id": f_id}, "summary": {"project_id": pp_id, "published_at": "2026-12-08T10:00:00Z", "published_at_estimated": False}},
            {"ref": {"id": f_id}, "summary": {"project_id": pp_id, "published_at": "2026-12-08T09:00:00Z", "published_at_estimated": True}},
        ],
        "sme_false_hits": [{"ref": {"id": f_id}, "summary": {"sme_reserved": False}}],
        "search_hits": [{"ref": {"id": f_id}, "summary": {"project_id": pp_id, "project_effective_amount_cny": 2400000.0, "primary_evidence_id": ev_title}}],
    }
    return {"f_id": f_id, "pp_id": pp_id, "pcl_id": pcl_id, "snp_id": snp_id, "ev_win": ev_win, "state": state}


def _seed_medical_180d_depth(dbs: dict[str, str], seeded: dict) -> None:
    """Seed 25 active notices/month across 2026-06..2026-12 for medical_equipment & medical_consumables."""
    months = (6, 7, 8, 9, 10, 11, 12)
    dom_facts_rows = []
    dom_ver_rows = []
    cur_rows = []
    ck_rows = []
    pcl_rows = []
    mem_rows = []
    base_title_hash = "sha256:" + "d" * 64
    exr_ref = ids.new("exr")
    snp_ref = seeded["snp_id"]
    ev_ref = seeded["ev_win"]
    buyer = seeded["state"]["buyer"]
    src = "shenzhen-ggzy"
    rights = json.dumps([f"public:{src}"])
    added = 0

    for cat in ("medical_equipment", "medical_consumables"):
        for m in months:
            pub_dt = datetime(2026, m, 10, 4, 0, tzinfo=timezone.utc)
            for idx in range(25):
                added += 1
                fid = ids.new("ntc")
                pcl = ids.new("pcl")
                ttl = f"深圳市{cat}采购招标{m:02d}-{idx:02d}"
                doc = {
                    "id": fid,
                    "version": 1,
                    "notice_type": "tender",
                    "procurement_category": "goods",
                    "categories": [cat],
                    "title": {"value": ttl, "prov": {"evidence_ref": ev_ref}},
                    "buyer": {"name_raw": buyer, "prov": {"evidence_ref": ev_ref}},
                    "published_at": pub_dt.isoformat().replace("+00:00", "Z"),
                    "observed_at": pub_dt.isoformat().replace("+00:00", "Z"),
                    "recorded_at": pub_dt.isoformat().replace("+00:00", "Z"),
                }
                dom_facts_rows.append((fid, "INF-PROC", "tendering.notice", src, f"med:{cat}:{m}:{idx}", 0, 1))
                dom_ver_rows.append((fid, 1, json.dumps(doc, ensure_ascii=False), base_title_hash, "1.3.0", snp_ref, exr_ref, '["/title"]', rights, pub_dt, pub_dt))
                cur_rows.append((fid, 1, src, "tender", "goods", [cat], ttl, seeded["pp_id"], buyer, "440305", pub_dt, pub_dt, pub_dt, pub_dt, "notice_body", False))
                ck_rows.append((fid, 1, src, 1, "tender", "tender", "goods", "44", f"M{m:02d}{idx:02d}", False, "b1", f"h{added}", 1, 1, 1, 1, 1, pub_dt))
                pcl_rows.append((pcl, f"44|goods|med|{added}", "goods", "44", False, 1, fid))
                mem_rows.append((pcl, fid, src, 1, "exact_title", 1.0))

    with psycopg.connect(dbs["evd"]) as ec:
        ec.execute(
            "INSERT INTO evd_extraction_revisions(id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings) "
            "VALUES (%s, %s, 'proc.tender-notice@0.5.24', 'INF-PROC', '1.12.6', '[]'::jsonb, 'ok', '[]'::jsonb)",
            (exr_ref, snp_ref),
        )
        ec.commit()

    with psycopg.connect(dbs["dom"]) as dc:
        with dc.cursor() as cur:
            cur.executemany(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                dom_facts_rows,
            )
            cur.executemany(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)",
                dom_ver_rows,
            )
            cur.executemany(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, categories, title, project_id, buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                cur_rows,
            )
            cur.executemany(
                "INSERT INTO dom_notice_canonical_keys(fact_id, fact_version, source_id, source_tier, notice_type, stage_bucket, scope, province_prefix, code_norm, code_high_entropy, buyer_equiv_key, body_sha256, body_simhash, simhash_b0, simhash_b1, simhash_b2, simhash_b3, effective_pub_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                ck_rows,
            )
            cur.executemany(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                pcl_rows,
            )
            cur.executemany(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) VALUES (%s, %s, %s, %s, %s, %s)",
                mem_rows,
            )
        dc.commit()

    seeded["state"]["active_count"] += added
    seeded["state"]["analytics_total_projects"] = seeded["state"]["active_count"]
    seeded["state"]["slice_analytics_projects"] = {"award": 1, "works": 1, "it_software": 1, "medical_equipment": 1}
    seeded["state"]["slice_group_project_hits"] = {
        "global": seeded["state"]["active_count"],
        "award": 1,
        "works": 1,
        "it_software": 1,
        "medical_equipment": 1,
    }


def test_invariant_gate_full_pass_and_cli_outputs(gate_dbs, tmp_path):
    seeded = _seed_clean_corpus(gate_dbs)
    _seed_medical_180d_depth(gate_dbs, seeded)
    replay_file = tmp_path / "replay-status.json"
    replay_file.write_text(json.dumps({"gaps": []}), encoding="utf-8")
    json_out = tmp_path / "out/gate.json"
    md_out = tmp_path / "out/gate.md"

    with _MockServer(seeded["state"]) as srv:
        rc = cli_main([
            "--dom-dsn", gate_dbs["dom"],
            "--evd-dsn", gate_dbs["evd"],
            "--ent-dsn", gate_dbs["ent"],
            "--acq-dsn", gate_dbs["acq"],
            "--search-dsn", gate_dbs["search_app"],
            "--opensearch-url", srv.url,
            "--gateway-url", srv.url,
            "--bearer-token", "tok",
            "--replay-status-json", str(replay_file),
            "--packs", str(PACKS_DIR),
            "--require-clusters",
            "--strict-all",
            "--json-out", str(json_out),
            "--markdown-out", str(md_out),
        ])
    assert rc == 0
    rep = json.loads(json_out.read_text(encoding="utf-8"))
    assert rep["verdict"] == "PASS"
    assert rep["peak_rss_mb"] > 0
    assert rep["failed_invariants"] == []
    assert rep["skipped_invariants"] == []
    assert [i["status"] for i in rep["invariants"]] == ["PASS"] * 10
    assert [i["id"] for i in rep["invariants"]][-1] == "INV-10"
    assert "PASS" in md_out.read_text(encoding="utf-8")


def test_wave13c_inv04_slice_dedup_latency_and_inv08_regional_balance(gate_dbs):
    from miaoqia.kernel import reqctx
    from miaoqia.runtime_data.invariant_gate import (
        check_inv04_canon_and_org_dossiers,
        check_inv08_regional_balance,
    )

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = db.Database(gate_dbs["dom"], pool_size=1)
    ent_db = db.Database(gate_dbs["ent"], pool_size=1)
    try:
        # 1. INV-04 catches consortium string inside ent_public_org_profiles
        with psycopg.connect(gate_dbs["ent"]) as ec:
            ec.execute(
                "INSERT INTO ent_public_org_profiles(profile_key, identity_basis, public_org_id, display_name, name_norm, mention_count, first_seen_at, last_seen_at) "
                "VALUES ('name:坏联合体', 'name_only', %s, '联合体牵头人：甲公司\n联合体成员：乙公司', '坏联合体', 1, now(), now())",
                (ids.new("org"),),
            )
            ec.commit()
        with reqctx.use(reqctx.service("test")):
            r4_bad = check_inv04_canon_and_org_dossiers(dom_db, ent_db, excluded_sources=set())
            assert r4_bad["status"] == "FAIL" and r4_bad["metrics"]["consortium_org_profiles_count"] == 1

            # 2. INV-08 fails when one province exceeds max_province_award_share with >= min_awards_for_share_gate
            with psycopg.connect(gate_dbs["dom"]) as c:
                for idx in range(25):
                    fid = ids.new("ntc")
                    reg = "340100" if idx < 10 else f"{11 + (idx % 10)}0100"
                    c.execute(
                        "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                        "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', %s, 0, 1)",
                        (fid, f"k8_{idx}"),
                    )
                    c.execute(
                        "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                        "VALUES (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, now(), now())",
                        (fid, f"sha256:{idx:064x}", seeded["snp_id"], ids.new("exr")),
                    )
                    c.execute(
                        "INSERT INTO dom_proc_notices_current("
                        "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                        "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                        ") VALUES (%s, 1, 'shenzhen-ggzy', 'award', 'goods', '分布测试', '某单位', %s, now(), now(), now(), now(), 'notice_body', false)",
                        (fid, reg),
                    )
                c.commit()
            r8_bad = check_inv08_regional_balance(dom_db, excluded_sources=set(), max_province_award_share=0.18)
            assert r8_bad["status"] == "FAIL"
            assert r8_bad["metrics"]["top_raw_province"] == "34"
            r8_relaxed = check_inv08_regional_balance(dom_db, excluded_sources=set(), max_province_award_share=0.50)
            assert r8_relaxed["status"] == "PASS"
    finally:
        dom_db.close()
        ent_db.close()


def test_invariant_gate_catches_each_failure_mode(gate_dbs, tmp_path):
    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = db.Database(gate_dbs["dom"], pool_size=1)
    evd_db = db.Database(gate_dbs["evd"], pool_size=1)
    ent_db = db.Database(gate_dbs["ent"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test-inv-gate")):
            # INV-03: live same-day estimated inversion fails
            seeded["state"]["sort_hits"] = [
                {"ref": {"id": seeded["f_id"]}, "summary": {"published_at": "2026-12-08T10:00:00Z", "published_at_estimated": True}},
                {"ref": {"id": seeded["f_id"]}, "summary": {"published_at": "2026-12-08T09:00:00Z", "published_at_estimated": False}},
            ]
            with _MockServer(seeded["state"]) as srv:
                r3 = check_inv03_temporal_and_regions(dom_db, excluded_sources=set(), gateway_url=srv.url, bearer="tok")
                assert r3["status"] == "FAIL"

                # INV-04: brand alias split ("卡尔蔡司" + "蔡司") & Tier-B junk ("美国") + 503 fails
                seeded["state"]["brands"] = ["蔡司", "卡尔蔡司", "美国"]
                seeded["state"]["org_status"] = 503
                r4 = check_inv04_canon_and_org_dossiers(dom_db, ent_db, excluded_sources=set(), gateway_url=srv.url, bearer="tok", opensearch_url=srv.url)
                assert r4["status"] == "FAIL"
                assert "美国" in r4["samples"]["brand_hygiene"]["junk_brands"]
                assert "蔡司" in r4["samples"]["brand_hygiene"]["alias_splits"]

                # INV-04: OpenSearch top_brands HTTP 500 fails explicitly (no silent ignore)
                seeded["state"]["brands"] = ["迈瑞"]
                seeded["state"]["org_status"] = 200
                seeded["state"]["os_brand_status"] = 500
                r4_os = check_inv04_canon_and_org_dossiers(dom_db, ent_db, excluded_sources=set(), gateway_url=srv.url, bearer="tok", opensearch_url=srv.url)
                assert r4_os["status"] == "FAIL"
                assert any("OpenSearch top_brands agg HTTP 500" in e for e in r4_os["samples"]["gateway_errors"])
                seeded["state"]["os_brand_status"] = 200

                # INV-04: org_* /sections/won_history returning 404 fails (never masked)
                seeded["state"]["org_section_status"] = 404
                r4_sec = check_inv04_canon_and_org_dossiers(dom_db, ent_db, excluded_sources=set(), gateway_url=srv.url, bearer="tok", opensearch_url=srv.url)
                assert r4_sec["status"] == "FAIL"
                assert any("won_history HTTP 404" in e for e in r4_sec["samples"]["gateway_errors"])
                seeded["state"]["org_section_status"] = 200

                # INV-04: tight max_ent_lookup_ms triggers FAIL if ent SQL exceeds budget, while healthy threshold passes
                r4_ent_slow = check_inv04_canon_and_org_dossiers(
                    dom_db, ent_db, excluded_sources=set(), gateway_url=srv.url, bearer="tok", opensearch_url=srv.url,
                    max_ent_lookup_ms=0.0001, max_org_lookup_ms=1500.0,
                )
                assert r4_ent_slow["status"] == "FAIL"
                assert "max_ent_lookup_ms" in r4_ent_slow["metrics"]
                assert any("ent lookup" in e for e in r4_ent_slow["samples"]["gateway_errors"])
                r4_ok = check_inv04_canon_and_org_dossiers(
                    dom_db, ent_db, excluded_sources=set(), gateway_url=srv.url, bearer="tok", opensearch_url=srv.url,
                    max_ent_lookup_ms=200.0, max_org_lookup_ms=1500.0,
                )
                assert r4_ok["status"] == "PASS"
                assert r4_ok["metrics"]["max_ent_lookup_ms"] < 200.0

                # Wave 14A INV-04: low-rank dirty profile below top_n and stale_mentions > 0 both fail INV-04
                with psycopg.connect(gate_dbs["ent"]) as ec:
                    ec.execute(
                        "INSERT INTO ent_public_org_profiles(profile_key, identity_basis, public_org_id, display_name, name_norm, mention_count, first_seen_at, last_seen_at) "
                        "VALUES ('name:低频脏地址单位', 'name_only', %s, '某低频科技有限公司招标地址:合肥市', '低频脏地址单位', 0, now(), now())",
                        (ids.new("org"),),
                    )
                    ec.commit()
                r4_low = check_inv04_canon_and_org_dossiers(
                    dom_db, ent_db, excluded_sources=set(), top_n=1,
                    gateway_url=srv.url, bearer="tok", opensearch_url=srv.url,
                    max_ent_lookup_ms=200.0, max_org_lookup_ms=1500.0,
                )
                assert r4_low["status"] == "FAIL"
                assert r4_low["metrics"]["ent_profiles_checked"] >= 2
                assert any("低频科技有限公司招标地址" in x for x in r4_low["samples"]["bad_org_profiles"])
                with psycopg.connect(gate_dbs["ent"]) as ec:
                    ec.execute("DELETE FROM ent_public_org_profiles WHERE profile_key = 'name:低频脏地址单位'")
                    ec.execute(
                        "INSERT INTO ent_public_org_mentions(fact_id, fact_version, source_id, role, name_raw, name_norm, evidence_ref, field_path, observed_at, recorded_at) "
                        "VALUES (%s, 2, 'shenzhen-ggzy', 'winner', %s, %s, %s, '/lots/0/bid_results/0/bidder', now(), now())",
                        (seeded["f_id"], seeded["state"]["winner"], seeded["state"]["winner"], seeded["ev_win"]),
                    )
                    ec.commit()
                r4_stale = check_inv04_canon_and_org_dossiers(
                    dom_db, ent_db, excluded_sources=set(),
                    gateway_url=srv.url, bearer="tok", opensearch_url=srv.url,
                    max_ent_lookup_ms=200.0, max_org_lookup_ms=1500.0,
                )
                assert r4_stale["status"] == "FAIL"
                assert r4_stale["metrics"]["stale_mentions_count"] == 1
                with psycopg.connect(gate_dbs["ent"]) as ec:
                    ec.execute("DELETE FROM ent_public_org_mentions WHERE fact_id = %s AND fact_version = 2", (seeded["f_id"],))
                    ec.commit()

                with psycopg.connect(gate_dbs["dom"]) as c:
                    c.execute(
                        "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                        "VALUES (%s, 'INF-PROC', 'tendering.procurement_project', 'shenzhen-ggzy', 'orph-k1', 0, 1) "
                        "ON CONFLICT (id) DO NOTHING",
                        (seeded["pp_id"],),
                    )
                    c.execute("UPDATE dom_proc_notices_current SET project_id = NULL WHERE fact_id = %s", (seeded["f_id"],))
                    c.commit()
                r2_orph = check_inv02_clustering_hygiene(dom_db, excluded_sources=set(), require_clusters=True)
                assert r2_orph["status"] == "FAIL"
                assert r2_orph["metrics"]["orphan_active_projects"] == 1
                with psycopg.connect(gate_dbs["dom"]) as c:
                    c.execute("UPDATE dom_proc_notices_current SET project_id = %s WHERE fact_id = %s", (seeded["pp_id"], seeded["f_id"]))
                    c.commit()

                # INV-06: leaked staged source in OpenSearch fails
                seeded["state"]["leaked_sources"] = {"scbid-zbxx": 12}
                r6 = check_inv06_rights_access_and_watches(packs_dir=PACKS_DIR, opensearch_url=srv.url)
                assert r6["status"] == "FAIL"

                # INV-06: stale SavedSearchWatch is visible & caught under NOBYPASSRLS via svc:detection
                stale_wid = ids.new("swt")
                stale_tid = ids.new("tnt")
                with psycopg.connect(gate_dbs["search_owner"], autocommit=True) as sc:
                    sc.execute(
                        "INSERT INTO sea_saved_watches(id, tenant_id, cell, created_by, name) "
                        "VALUES (%s, %s, 'c1', 'usr_test', '[R15-stale-probe]')",
                        (stale_wid, stale_tid),
                    )
                search_app_db = db.Database(gate_dbs["search_app"], pool_size=1)
                try:
                    r6_watch = check_inv06_rights_access_and_watches(packs_dir=PACKS_DIR, search_db=search_app_db)
                    assert r6_watch["status"] == "FAIL"
                    assert any(w["name"] == "[R15-stale-probe]" for w in r6_watch["samples"]["stale_watches"])
                    with psycopg.connect(gate_dbs["search_owner"], autocommit=True) as sc:
                        sc.execute("DELETE FROM sea_saved_watches WHERE id = %s", (stale_wid,))
                    r6_clean = check_inv06_rights_access_and_watches(packs_dir=PACKS_DIR, search_db=search_app_db, dom_db=dom_db)
                    assert r6_clean["status"] == "PASS"
                    assert r6_clean["metrics"]["award_item_quotes_leaked_sources"] == 0

                    # INV-06: staged source row in dom_award_item_quotes fails
                    aiq_id = ids.new("aiq")
                    staged_fid = ids.new("ntc")
                    staged_snp = ids.new("snp")
                    staged_exr = ids.new("exr")
                    with psycopg.connect(gate_dbs["dom"], autocommit=True) as dc:
                        dc.execute(
                            "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                            "VALUES (%s, 'INF-PROC', 'tendering.proc_notice', 'shaanxi-government-procurement', %s, 99, 1)",
                            (staged_fid, f"sk-{staged_fid}"),
                        )
                        dc.execute(
                            "INSERT INTO dom_fact_versions("
                            "fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at"
                            ") VALUES (%s, 1, '{\"classification\":\"public\"}'::jsonb, %s, '1.0.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shaanxi-government-procurement\"]'::jsonb, now())",
                            (staged_fid, f"sha256:{'0' * 64}", staged_snp, staged_exr),
                        )
                        dc.execute(
                            "INSERT INTO dom_award_item_quotes("
                            "quote_id, fact_id, fact_version, snapshot_ref, revision_ref, source_id, notice_type, "
                            "lot_key_norm, quote_source, row_ordinal, item_name, item_name_norm, observed_at, "
                            "quantity_unit_norm, unit_price_unit_norm, tax_regime, price_basis, "
                            "is_comparable_unit_price, comparability_reason, arithmetic_checked, is_stage_active, is_project_active, is_content_dup"
                            ") VALUES (%s, %s, 1, %s, %s, 'shaanxi-government-procurement', 'award', '1', 'body_item', 0, '设备', '设备', now(), '台', '台', 'unknown', 'unpriced', false, 'unpriced_item', false, true, true, false)",
                            (aiq_id, staged_fid, staged_snp, staged_exr),
                        )
                    r6_aiq = check_inv06_rights_access_and_watches(packs_dir=PACKS_DIR, dom_db=dom_db)
                    assert r6_aiq["status"] == "FAIL"
                    assert r6_aiq["metrics"]["award_item_quotes_leaked_sources"] == 1
                    assert r6_aiq["samples"]["leaked_award_item_quotes_sources"] == {"shaanxi-government-procurement": 1}
                    with psycopg.connect(gate_dbs["dom"], autocommit=True) as dc:
                        dc.execute("DELETE FROM dom_award_item_quotes WHERE quote_id = %s", (aiq_id,))
                    r6_reclean = check_inv06_rights_access_and_watches(packs_dir=PACKS_DIR, dom_db=dom_db)
                    assert r6_reclean["status"] == "PASS"
                    assert r6_reclean["metrics"]["award_item_quotes_leaked_sources"] == 0
                finally:
                    search_app_db.close()

                # INV-07: conflict gap + total_hits=None + sme_reserved=None + PATCH clobber fail
                bad_replay = tmp_path / "bad_replay.json"
                bad_replay.write_text(json.dumps({"gaps": [{"topic": "public.domain", "outcome": "conflict"}]}))
                seeded["state"]["search_total_hits"] = None
                seeded["state"]["sme_false_hits"] = [{"ref": {"id": seeded["f_id"]}, "summary": {}}]
                seeded["state"]["clobber_patch"] = True
                r7 = check_inv07_parity_replay_and_smoke(
                    dom_db, excluded_sources=set(), replay_status_json=bad_replay, opensearch_url=srv.url, gateway_url=srv.url, bearer="tok"
                )
                assert r7["status"] == "FAIL"
                assert any("conflict" in f or "gap" in f for f in r7["failures"])
                assert any("PATCH" in f for f in r7["failures"])

            # INV-05: inject works leakage into dom_proc_notices_current
            f_leak = ids.new("ntc")
            with psycopg.connect(gate_dbs["dom"]) as c:
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'kleak', 0, 1)",
                    (f_leak,),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, now(), now())",
                    (f_leak, "sha256:" + "e" * 64, seeded["snp_id"], ids.new("exr")),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 'tender', 'works', '华诚建设工程咨询有限公司无人机运维服务采购', '某单位', '440305', now(), now(), now(), now(), 'notice_body', false)",
                    (f_leak,),
                )
                c.commit()
            r5 = check_inv05_yield_and_classification(dom_db, excluded_sources=set())
            assert r5["status"] == "FAIL"
            assert r5["metrics"]["works_leakage_count"] >= 1

            # INV-02: cross-scope cluster merge
            f_sup = ids.new("ntc")
            with psycopg.connect(gate_dbs["dom"]) as c:
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'ksup', 0, 1)",
                    (f_sup,),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, now(), now())",
                    (f_sup, "sha256:" + "f" * 64, seeded["snp_id"], ids.new("exr")),
                )
                c.execute(
                    "INSERT INTO dom_notice_canonical_keys("
                    "fact_id, fact_version, source_id, source_tier, notice_type, stage_bucket, scope, province_prefix, "
                    "body_sha256, body_simhash, simhash_b0, simhash_b1, simhash_b2, simhash_b3, effective_pub_at"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 1, 'tender', 'tender', 'works_supervision', '44', 'x', 1, 1, 1, 1, 1, now())",
                    (f_sup,),
                )
                c.execute(
                    "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                    "VALUES (%s, %s, 'shenzhen-ggzy', 2, 'bad_merge', 0.9)",
                    (seeded["pcl_id"], f_sup),
                )
                c.commit()
            r2 = check_inv02_clustering_hygiene(dom_db, excluded_sources=set(), require_clusters=True)
            assert r2["status"] == "FAIL"
            assert r2["metrics"]["cross_scope_merges"] >= 1

            # INV-01: orphan ev_* inside injected dom_fact_versions
            f_orph = ids.new("ntc")
            missing_ev = ids.new("ev")
            with psycopg.connect(gate_dbs["dom"]) as c:
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'korph', 0, 1)",
                    (f_orph,),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, now(), now())",
                    (f_orph, json.dumps({"title": {"value": "x", "prov": {"evidence_ref": missing_ev}}}), "sha256:" + "1" * 64, seeded["snp_id"], ids.new("exr")),
                )
                c.commit()
            r1 = check_inv01_evidence_integrity(dom_db, evd_db)
            assert r1["status"] == "FAIL"
            assert missing_ev in r1["samples"]["orphan_ev_refs"]
    finally:
        dom_db.close()
        evd_db.close()
        ent_db.close()


def test_load_source_catalog_sets_defaults_active():
    active, staged = load_source_catalog_sets(PACKS_DIR)
    for sid in ("anhui-ggzy-construction", "anhui-government-procurement-spa", "national-public-resources"):
        assert sid in active, f"{sid} must default to active per acquisition rules"
        assert sid not in staged, f"{sid} must not be classified as staged"


def test_inv07_scopes_conflicts_to_active_generation_and_allows_page2_null_total_hits(gate_dbs, tmp_path):
    from miaoqia.kernel import db as kdb

    seeded = _seed_clean_corpus(gate_dbs)
    admin = os.environ["MIAOQIA_TEST_PG"]
    name = f"pubsea{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
        c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
    pub_owner = _admin_dsn(admin, f"{name}_owner", name)
    try:
        with psycopg.connect(pub_owner, autocommit=True) as sc:
            for sql_path in sorted((REPO / "services/subsystems/search/publicmigrations").glob("*.sql")):
                up_sql = sql_path.read_text(encoding="utf-8").split("-- +goose Down")[0]
                sc.execute(up_sql)
            # Active generation starts at offset 100; pre-100 conflict is historical.
            sc.execute(
                "INSERT INTO sea_public_generation(name, basis, applied_seq) VALUES (%s, %s::jsonb, 200)",
                ("gen_new", json.dumps({"replay_start": {"public.domain": {"0": 100}}})),
            )
            sc.execute(
                "INSERT INTO sea_public_delivery(topic, kafka_partition, kafka_offset, value_sha256, outcome) "
                "VALUES ('public.domain', 0, 50, %s, 'conflict')",
                (b"\x01" * 32,),
            )

        dom_db = kdb.Database(gate_dbs["dom"], pool_size=1)
        pub_db = kdb.Database(pub_owner, pool_size=1)
        try:
            replay_file = tmp_path / "replay-ok.json"
            replay_file.write_text(json.dumps({"gaps": [], "replay_start": {"public.domain": {"0": 100}}}))

            with reqctx.use(reqctx.service("test-inv07")):
                with _MockServer(seeded["state"]) as srv:
                    # 1) Historical conflict (< replay_start=100) must PASS.
                    r_ok = check_inv07_parity_replay_and_smoke(
                        dom_db,
                        excluded_sources=set(),
                        replay_status_json=replay_file,
                        search_db=pub_db,
                        opensearch_url=srv.url,
                        gateway_url=srv.url,
                        bearer="tok",
                        cross_surface_samples=1,
                    )
                    assert r_ok["status"] == "PASS"
                    assert r_ok["metrics"]["replay_conflicts"] == 0
                    assert r_ok["metrics"]["historical_replay_conflicts"] == 1

                # 2) In-window conflict (>= replay_start=100) must FAIL.
                with psycopg.connect(pub_owner, autocommit=True) as sc:
                    sc.execute(
                        "INSERT INTO sea_public_delivery(topic, kafka_partition, kafka_offset, value_sha256, outcome) "
                        "VALUES ('public.domain', 0, 120, %s, 'conflict')",
                        (b"\x02" * 32,),
                    )
                with _MockServer(seeded["state"]) as srv:
                    r_fail = check_inv07_parity_replay_and_smoke(
                        dom_db,
                        excluded_sources=set(),
                        replay_status_json=replay_file,
                        search_db=pub_db,
                        opensearch_url=srv.url,
                        gateway_url=srv.url,
                        bearer="tok",
                        cross_surface_samples=1,
                    )
                    assert r_fail["status"] == "FAIL"
                    assert r_fail["metrics"]["replay_conflicts"] == 1
        finally:
            dom_db.close()
            pub_db.close()
    finally:
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            c.execute(f"DROP ROLE IF EXISTS {name}_owner")

    # 3) Verify page-2 collapsed search omitting total_hits (None on cursor != None) passes while page-1 None fails.
    class Page2Mock(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: ARG002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/openapi.json":
                raw = json.dumps({"paths": {"/v1/search": {}}}).encode()
            elif self.path == "/v1/capabilities":
                raw = json.dumps({
                    "coverage": {
                        "total_notices": 1,
                        "by_category": [{"category": "medical_equipment", "notice_count": 1, "result_notice_count": 1}],
                    }
                }).encode()
            elif self.path.startswith("/v1/notices/"):
                raw = json.dumps({"notice_id": self.path.split("/")[-1], "version": 1}).encode()
            else:
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(n).decode()) if n else {}
            if self.path == "/v1/search/analytics":
                out = {"total_notices": 1, "total_projects": 1}
            elif self.path == "/v1/search":
                q = body.get("query") or {}
                if q.get("sme_reserved") is False:
                    out = {"total_hits": 1, "hits": [{"ref": {"id": seeded["f_id"]}, "summary": {"sme_reserved": False}}]}
                elif body.get("cursor"):
                    out = {"total_hits": None, "hits": [{"ref": {"kind": "notice", "id": seeded["f_id"]}, "summary": {}}]}
                elif body.get("page_size") == 50:
                    out = {"total_hits": 1, "hits": [{"ref": {"kind": "notice", "id": seeded["f_id"]}, "summary": {}}], "next_cursor": "p2"}
                else:
                    out = {
                        "total_hits": 1,
                        "facets": {
                            "notice_types": [{"value": "award", "count": 1}],
                            "procurement_categories": [{"value": "works", "count": 1}],
                            "categories": [
                                {"value": "it_software", "count": 1},
                                {"value": "medical_equipment", "count": 1},
                            ],
                        },
                        "hits": [],
                    }
            elif self.path == "/v1/search/watches":
                out = {"id": "swt_1", "name": body["name"], "query": body["query"]}
                raw = json.dumps(out).encode()
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            elif self.path.endswith("/_count"):
                out = {"count": 1}
            else:
                out = {}
            raw = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_PATCH(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(n).decode()) if n else {}
            out = {"id": "swt_1", "query": {"regions": ["330000"], "keywords_any": ["CT"], **(body.get("query") or {})}}
            raw = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_DELETE(self):  # noqa: N802
            self.send_response(204)
            self.end_headers()

    srv2 = ThreadingHTTPServer(("127.0.0.1", 0), Page2Mock)
    t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
    t2.start()
    dom_db = kdb.Database(gate_dbs["dom"], pool_size=1)
    try:
        url2 = f"http://{srv2.server_address[0]}:{srv2.server_address[1]}"
        with reqctx.use(reqctx.service("test-inv07-page2")):
            r_p2 = check_inv07_parity_replay_and_smoke(
                dom_db,
                excluded_sources=set(),
                opensearch_url=url2,
                gateway_url=url2,
                bearer="tok",
                cross_surface_samples=60,
            )
        assert r_p2["status"] == "PASS", r_p2
        assert r_p2["metrics"]["null_total_hits"] == 0
    finally:
        dom_db.close()
        srv2.shutdown()
        srv2.server_close()


def test_build_ssl_context_and_public_search_dsn_cli(gate_dbs, tmp_path):
    assert build_ssl_context(None, None, None) is None
    seeded = _seed_clean_corpus(gate_dbs)
    _seed_medical_180d_depth(gate_dbs, seeded)
    replay_file = tmp_path / "replay-status.json"
    replay_file.write_text(json.dumps({"gaps": []}), encoding="utf-8")
    with _MockServer(seeded["state"]) as srv:
        rc = cli_main([
            "--dom-dsn", gate_dbs["dom"],
            "--evd-dsn", gate_dbs["evd"],
            "--ent-dsn", gate_dbs["ent"],
            "--acq-dsn", gate_dbs["acq"],
            "--search-dsn", gate_dbs["search_app"],
            "--public-search-dsn", gate_dbs["search_app"],
            "--opensearch-url", srv.url,
            "--gateway-url", srv.url,
            "--bearer-token", "tok",
            "--replay-status-json", str(replay_file),
            "--packs", str(PACKS_DIR),
            "--strict-all",
        ])
    assert rc == 0


def test_inv03_v2_observed_at_valid_and_non_aggregator_null_region_fails(gate_dbs):
    from miaoqia.kernel import db as kdb

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = kdb.Database(gate_dbs["dom"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test-inv03-extra")):
            now = datetime.now(timezone.utc)
            v2_id = ids.new("ntc")
            non_agg_id = ids.new("ntc")
            with psycopg.connect(gate_dbs["dom"]) as c:
                # 1) v2 notice with first_observed_at = now - 5d, observed_at = now, published_at = now -> PASSES INV-03
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'crccep-bidding-mat', 'kv2', 0, 2)",
                    (v2_id,),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 2, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:crccep-bidding-mat\"]'::jsonb, %s, %s)",
                    (v2_id, "sha256:" + "a" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 2, 'crccep-bidding-mat', 'tender', 'goods', 'v2有效时间测试', '某中央企业', '100000', %s, %s, %s, %s, 'notice_body', false)",
                    (v2_id, now, now, now, now - timedelta(days=5)),
                )
                c.commit()

            r3_ok = check_inv03_temporal_and_regions(dom_db, excluded_sources=set())
            assert r3_ok["status"] == "PASS", r3_ok
            assert r3_ok["metrics"]["invalid_or_future_published_at_count"] == 0
            assert r3_ok["metrics"]["non_aggregator_null_region_count"] == 0

            # 2) Inject 1 non-aggregator row with NULL region_code -> FAILS even with max_null_region_ratio=0.90
            with psycopg.connect(gate_dbs["dom"]) as c:
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'knullreg', 0, 1)",
                    (non_agg_id,),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (non_agg_id, "sha256:" + "b" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 'tender', 'goods', '非聚合源空区划失败测试', '某单位', NULL, %s, %s, %s, %s, 'notice_body', false)",
                    (non_agg_id, now, now, now, now),
                )
                c.commit()

            r3_fail = check_inv03_temporal_and_regions(dom_db, excluded_sources=set(), max_null_region_ratio=0.90)
            assert r3_fail["status"] == "FAIL"
            assert r3_fail["metrics"]["non_aggregator_null_region_count"] == 1

            # 3) M4.3 same-province province-to-district inheritance (110000 -> 110105) PASSES,
            #    while cross-province Chaoyang misattribution (211300 -> 110105) FAILS.
            same_prov_id = ids.new("ntc")
            cross_prov_id = ids.new("ntc")
            with psycopg.connect(gate_dbs["dom"]) as c:
                c.execute("UPDATE dom_proc_notices_current SET region_code = '110000' WHERE fact_id = %s", (non_agg_id,))
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'ksameprov', 0, 1)",
                    (same_prov_id,),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (same_prov_id, json.dumps({"title": {"value": "北京市某采购项目"}, "region_code": {"value": "110000"}}), "sha256:" + "c" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 'tender', 'goods', '北京市同省继承测试', '北京某单位', '110105', %s, %s, %s, %s, 'notice_body', false)",
                    (same_prov_id, now, now, now, now),
                )
                c.commit()

            r3_inherit = check_inv03_temporal_and_regions(dom_db, excluded_sources=set())
            assert r3_inherit["status"] == "PASS", r3_inherit
            assert r3_inherit["metrics"]["beijing_chaoyang_misattr_count"] == 0

            with psycopg.connect(gate_dbs["dom"]) as c:
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'kcrossprov', 0, 1)",
                    (cross_prov_id,),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (cross_prov_id, json.dumps({"title": {"value": "朝阳市某采购项目"}, "region_code": {"value": "211300"}}), "sha256:" + "d" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 'tender', 'goods', '朝阳市跨省误判测试', '朝阳某单位', '110105', %s, %s, %s, %s, 'notice_body', false)",
                    (cross_prov_id, now, now, now, now),
                )
                c.commit()

            r3_cross = check_inv03_temporal_and_regions(dom_db, excluded_sources=set())
            assert r3_cross["status"] == "FAIL"
            assert r3_cross["metrics"]["beijing_chaoyang_misattr_count"] == 1
    finally:
        dom_db.close()


def test_inv07_gateway_analytics_accounts_for_effective_content_dups_and_promoted_survivors(gate_dbs):
    from miaoqia.kernel import db as kdb

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = kdb.Database(gate_dbs["dom"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test-inv07-dup")):
            now = datetime.now(timezone.utc)
            dup1_id = ids.new("ntc")
            same_stage_sibling = ids.new("ntc")
            promo_cluster_id = ids.new("pcl")
            promo_a = ids.new("ntc")
            promo_b = ids.new("ntc")

            with psycopg.connect(gate_dbs["dom"]) as c:
                # 1) Add 1 active duplicate to seeded cluster plus 1 non-dup same-stage cross-portal sibling
                #    (total in seeded cluster: 3 award notices -> 1 content_dup suppressed, 2 non-content-dup, 1 stage_rep).
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'kdup1', 0, 1), "
                    "       (%s, 'INF-PROC', 'tendering.notice', 'nanjing-ggzy', 'ksib1', 0, 1)",
                    (dup1_id, same_stage_sibling),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s), "
                    "       (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:nanjing-ggzy\"]'::jsonb, %s, %s)",
                    (dup1_id, "sha256:" + "c" * 64, seeded["snp_id"], ids.new("exr"), now, now,
                     same_stage_sibling, "sha256:" + "f" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 'award', 'goods', '深圳市医疗器械采购中标公告', '深圳市人民医院', '440305', %s, %s, %s, %s, 'notice_body', false), "
                    "         (%s, 1, 'nanjing-ggzy', 'award', 'goods', '深圳市医疗器械采购中标结果转发', '深圳市人民医院', '440305', %s, %s, %s, %s, 'notice_body', false)",
                    (dup1_id, now, now, now, now, same_stage_sibling, now, now, now, now),
                )
                c.execute(
                    "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup) "
                    "VALUES (%s, %s, 'shenzhen-ggzy', 1, 'exact_body_sha256', 1.0, true), "
                    "       (%s, %s, 'nanjing-ggzy', 2, 'high_entropy_code', 0.95, false)",
                    (seeded["pcl_id"], dup1_id, seeded["pcl_id"], same_stage_sibling),
                )

                # 2) Separate cluster where BOTH active rows have is_content_dup=true -> 1 survivor promoted, 1 suppressed, 1 stage_rep.
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'kpa', 0, 1), "
                    "       (%s, 'INF-PROC', 'tendering.notice', 'nanjing-ggzy', 'kpb', 0, 1)",
                    (promo_a, promo_b),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s), "
                    "       (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:nanjing-ggzy\"]'::jsonb, %s, %s)",
                    (promo_a, "sha256:" + "d" * 64, seeded["snp_id"], ids.new("exr"), now, now,
                     promo_b, "sha256:" + "e" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 'tender', 'goods', '跨源重复招标A', '深圳市人民医院', '440305', %s, %s, %s, %s, 'notice_body', false), "
                    "         (%s, 1, 'nanjing-ggzy', 'tender', 'goods', '跨源重复招标B', '南京市第一医院', '320100', %s, %s, %s, %s, 'notice_body', false)",
                    (promo_a, now, now, now, now, promo_b, now, now, now, now),
                )
                c.execute(
                    "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                    "VALUES (%s, '44|goods|promo', 'goods', '44', false, 2, %s)",
                    (promo_cluster_id, promo_a),
                )
                c.execute(
                    "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup) "
                    "VALUES (%s, %s, 'shenzhen-ggzy', 1, 'simhash_near_dup', 0.99, true), "
                    "       (%s, %s, 'nanjing-ggzy', 1, 'simhash_near_dup', 0.99, true)",
                    (promo_cluster_id, promo_a, promo_cluster_id, promo_b),
                )
                c.commit()

            # Total active = 5 (seeded + dup1 + same_stage_sibling + promo_a + promo_b);
            # effective content dups = 2 -> deduped = 3; stage_deduped = 2.
            class DupParityMock(BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):  # noqa: ARG002
                    return

                def do_GET(self):  # noqa: N802
                    if self.path == "/openapi.json":
                        raw = json.dumps({"paths": {"/v1/search": {}}}).encode()
                    elif self.path == "/v1/capabilities":
                        raw = json.dumps({
                            "coverage": {
                                "total_notices": os_raw_total,
                                "by_category": [{"category": "medical_equipment", "notice_count": os_raw_total, "result_notice_count": 1}],
                            }
                        }).encode()
                    elif self.path.startswith("/v1/notices/"):
                        nid = self.path.split("/")[-1]
                        raw = json.dumps({"notice_id": nid, "version": 1}).encode()
                    else:
                        raw = json.dumps({"object_id": "ok", "evidence_id": "ok", "source": {"url": "https://example.gov.cn"}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self):  # noqa: N802
                    n = int(self.headers.get("Content-Length") or "0")
                    body = json.loads(self.rfile.read(n).decode()) if n else {}
                    if self.path == "/v1/search/analytics":
                        out = {
                            "total_notices": analytics_raw_total if body.get("dedup_mode") == "raw" else analytics_auto_total,
                            "total_projects": 2,
                        }
                    elif self.path == "/v1/search":
                        if body.get("group_by") == "project":
                            out = {
                                "total_hits": 2,
                                "facets": {
                                    "notice_types": [{"value": "award", "count": 2}],
                                    "procurement_categories": [{"value": "works", "count": 2}],
                                    "categories": [
                                        {"value": "it_software", "count": 2},
                                        {"value": "medical_equipment", "count": 2},
                                    ],
                                },
                                "hits": [],
                            }
                        else:
                            out = {"total_hits": 2, "hits": [{"ref": {"kind": "notice", "id": seeded["f_id"]}, "summary": {"sme_reserved": False}}]}
                    elif self.path == "/v1/search/watches":
                        raw = json.dumps({"id": "swt_dup", "query": {}}).encode()
                        self.send_response(201)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    elif self.path.endswith("/_count"):
                        qstr_c = json.dumps(body)
                        if '"project_id"' in qstr_c or '"key"' in qstr_c:
                            out = {"count": 0}
                        else:
                            is_stage = "stage_rep" in qstr_c
                            out = {"count": os_stage_total if is_stage else os_raw_total}
                    elif self.path.endswith("/_search") and "docvalue_fields" in body:
                        out = {"hits": {"hits": []}}
                    else:
                        out = {}
                    raw = json.dumps(out).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_PATCH(self):  # noqa: N802
                    raw = json.dumps({"id": "swt_dup", "query": {"regions": ["330000"], "keywords_any": ["CT"], "min_amount_cny": 100000}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_DELETE(self):  # noqa: N802
                    self.send_response(204)
                    self.end_headers()

            os_raw_total = 5
            os_stage_total = 2
            analytics_raw_total = 3
            analytics_auto_total = 2
            srv = ThreadingHTTPServer(("127.0.0.1", 0), DupParityMock)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
                r_ok = check_inv07_parity_replay_and_smoke(
                    dom_db, excluded_sources=set(), opensearch_url=url, gateway_url=url, bearer="tok", cross_surface_samples=1,
                )
                assert r_ok["status"] == "PASS", r_ok
                assert r_ok["metrics"]["pg_active_notices"] == 5
                assert r_ok["metrics"]["pg_effective_content_dups"] == 2
                assert r_ok["metrics"]["pg_deduped_notices"] == 3
                assert r_ok["metrics"]["pg_stage_deduped_notices"] == 2
                assert r_ok["metrics"]["opensearch_active_notices"] == 5
                assert r_ok["metrics"]["opensearch_stage_rep_notices"] == 2
                assert r_ok["metrics"]["gateway_active_notices"] == 3
                assert r_ok["metrics"]["gateway_stage_deduped_notices"] == 2

                analytics_auto_total = 3
                r_bad_auto = check_inv07_parity_replay_and_smoke(
                    dom_db, excluded_sources=set(), opensearch_url=url, gateway_url=url, bearer="tok", cross_surface_samples=1,
                )
                assert r_bad_auto["status"] == "FAIL"
                assert any("PG stage_deduped (2) != Gateway analytics auto (3)" in f for f in r_bad_auto["failures"])

                analytics_auto_total = 2
                analytics_raw_total = 5
                r_bad_raw = check_inv07_parity_replay_and_smoke(
                    dom_db, excluded_sources=set(), opensearch_url=url, gateway_url=url, bearer="tok", cross_surface_samples=1,
                )
                assert r_bad_raw["status"] == "FAIL"
                assert any("PG deduped (3) != Gateway analytics raw (5)" in f for f in r_bad_raw["failures"])

                analytics_raw_total = 3
                os_stage_total = 3
                r_bad_os_stage = check_inv07_parity_replay_and_smoke(
                    dom_db, excluded_sources=set(), opensearch_url=url, gateway_url=url, bearer="tok", cross_surface_samples=1,
                )
                assert r_bad_os_stage["status"] == "FAIL"
                assert any("PG stage_deduped (2) != OpenSearch stage_rep (3)" in f for f in r_bad_os_stage["failures"])
            finally:
                srv.shutdown()
                srv.server_close()
    finally:
        dom_db.close()


def test_inv07_effective_content_dups_groups_by_stage_bucket_not_notice_type(gate_dbs):
    """Cross-notice_type simhash duplicates sharing canonical stage_bucket ('tender' + 'inquiry') count in effective_content_dups."""
    from miaoqia.kernel import db as kdb

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = kdb.Database(gate_dbs["dom"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test-inv07-sb-dup")):
            now = datetime.now(timezone.utc)
            cl_id = ids.new("pcl")
            t_id = ids.new("ntc")
            inq_id = ids.new("ntc")
            with psycopg.connect(gate_dbs["dom"]) as c:
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'kt1', 0, 1), "
                    "       (%s, 'INF-PROC', 'tendering.notice', 'nanjing-ggzy', 'kinq1', 0, 1)",
                    (t_id, inq_id),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s), "
                    "       (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:nanjing-ggzy\"]'::jsonb, %s, %s)",
                    (t_id, "sha256:" + "1" * 64, seeded["snp_id"], ids.new("exr"), now, now,
                     inq_id, "sha256:" + "2" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 'tender', 'goods', '医疗康复设备采购项目', '某单位', '440305', %s, %s, %s, %s, 'notice_body', false), "
                    "         (%s, 1, 'nanjing-ggzy', 'inquiry', 'goods', '医疗康复设备采购项目', '某单位', '440305', %s, %s, %s, %s, 'notice_body', false)",
                    (t_id, now, now, now, now, inq_id, now, now, now, now),
                )
                c.execute(
                    "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                    "VALUES (%s, '44|goods|sbdup', 'goods', '44', false, 2, %s)",
                    (cl_id, t_id),
                )
                c.execute(
                    "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup) "
                    "VALUES (%s, %s, 'shenzhen-ggzy', 1, 'simhash_near_dup', 0.99, false), "
                    "       (%s, %s, 'nanjing-ggzy', 1, 'simhash_near_dup', 0.99, true)",
                    (cl_id, t_id, cl_id, inq_id),
                )
                c.commit()

            r = check_inv07_parity_replay_and_smoke(dom_db, excluded_sources=set())
            assert r["status"] == "PASS", r
            assert r["metrics"]["pg_active_notices"] == 3
            assert r["metrics"]["pg_effective_content_dups"] == 1
            assert r["metrics"]["pg_deduped_notices"] == 2
            assert r["metrics"]["pg_stage_deduped_notices"] == 2
    finally:
        dom_db.close()


def test_wave15c_inv04_rejects_non_idempotent_and_unsplit_org_profiles(gate_dbs):
    from miaoqia.kernel import reqctx
    from miaoqia.runtime_data.invariant_gate import check_inv04_canon_and_org_dossiers

    _seed_clean_corpus(gate_dbs)
    dom_db = db.Database(gate_dbs["dom"], pool_size=1)
    ent_db = db.Database(gate_dbs["ent"], pool_size=1)
    try:
        with psycopg.connect(gate_dbs["ent"]) as ec:
            ec.execute(
                "INSERT INTO ent_public_org_profiles(profile_key, identity_basis, public_org_id, display_name, name_norm, mention_count, first_seen_at, last_seen_at) "
                "VALUES ('name:盖章脏实体', 'name_only', %s, '光采招标(深圳)有限公司(盖章)', '盖章脏实体', 1, now(), now()), "
                "('name:未拆联合体', 'name_only', %s, '中建三局集团有限公司、中铁十一局集团有限公司', '未拆联合体', 1, now(), now())",
                (ids.new("org"), ids.new("org")),
            )
            ec.commit()
        with reqctx.use(reqctx.service("test")):
            res = check_inv04_canon_and_org_dossiers(dom_db, ent_db, excluded_sources=set())
            assert res["status"] == "FAIL"
            bad = res["samples"]["bad_org_profiles"]
            assert any("光采招标(深圳)有限公司(盖章)" in x for x in bad)
            assert any("中建三局集团有限公司、中铁十一局集团有限公司" in x for x in bad)
    finally:
        dom_db.close()
        ent_db.close()


def test_wave18a_inv07_multilot_and_inv04_analytics_guard(gate_dbs):
    from miaoqia.kernel import reqctx
    from miaoqia.runtime_data.invariant_gate import (
        check_inv04_canon_and_org_dossiers,
        check_inv07_parity_replay_and_smoke,
    )

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = db.Database(gate_dbs["dom"], pool_size=1)
    try:
        lot1_id = ids.new("ntc")
        lot2_id = ids.new("ntc")
        mega_pcl = ids.new("pcl")
        mega_pp = ids.new("pp")
        now = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)
        lot1_content = {
            "id": lot1_id,
            "version": 1,
            "info_domain": "INF-PROC",
            "object_type": "tendering.notice",
            "classification": "public",
            "notice_type": "award",
            "observed_at": now.isoformat(),
            "recorded_at": now.isoformat(),
            "award_amount": {"value": "2300000000", "currency": "CNY"},
            "title": {"value": "广州市某水环境工程（南侧厂区EPC）中标公告"},
            "lots": [{"lot_key": "1", "name": {"value": "广州市某水环境工程——南侧厂区EPC"}}],
        }
        lot2_content = {
            "id": lot2_id,
            "version": 1,
            "info_domain": "INF-PROC",
            "object_type": "tendering.notice",
            "classification": "public",
            "notice_type": "award",
            "observed_at": now.isoformat(),
            "recorded_at": now.isoformat(),
            "award_amount": {"value": "3100000000", "currency": "CNY"},
            "title": {"value": "广州市某水环境工程（北侧厂区EPC）中标公告"},
            "lots": [{"lot_key": "1", "name": {"value": "广州市某水环境工程——北侧厂区EPC"}}],
        }
        with psycopg.connect(gate_dbs["dom"]) as c:
            c.execute(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                "VALUES (%s, '44|works|mega', 'works', '44', true, 2, %s)",
                (mega_pcl, lot1_id),
            )
            for fid, skey, title, amt, body in (
                (lot1_id, "k-lot1", "广州市某水环境工程（南侧厂区EPC）中标公告", 2300000000, lot1_content),
                (lot2_id, "k-lot2", "广州市某水环境工程（北侧厂区EPC）中标公告", 3100000000, lot2_content),
            ):
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', %s, 0, 1)",
                    (fid, skey),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (fid, json.dumps(body), "sha256:" + "e" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, "
                    "buyer_name, region_code, award_amount_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 'award', 'works', %s, %s, '广州水务局', '440100', %s, %s, %s, %s, %s, 'notice_body', false)",
                    (fid, title, mega_pp, amt, now, now, now, now),
                )
                c.execute(
                    "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup) "
                    "VALUES (%s, %s, 'shenzhen-ggzy', 1, 'high_entropy_code', 0.99, false)",
                    (mega_pcl, fid),
                )
            c.commit()

        from miaoqia.domain_intelligence.application.award_lines import backfill_award_lines
        with reqctx.use(reqctx.service("test")):
            bf_res = backfill_award_lines(dom_db, excluded_sources=frozenset())
            assert bf_res["error_count"] == 0, bf_res

        mock_mode = {"bad_analytics": False}

        class ParityAndBadAnalyticsMock(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: ARG002
                return

            def do_GET(self):  # noqa: N802
                if self.path == "/openapi.json":
                    raw = json.dumps({"paths": {"/v1/search": {}}}).encode()
                elif self.path == "/v1/capabilities":
                    raw = json.dumps({
                        "coverage": {
                            "total_notices": 3,
                            "by_category": [{"category": "medical_equipment", "notice_count": 3, "result_notice_count": 1}],
                        }
                    }).encode()
                elif self.path.startswith("/v1/notices/"):
                    raw = json.dumps({"notice_id": self.path.split("/")[-1], "version": 1}).encode()
                elif self.path.startswith("/v1/organizations/lookup"):
                    raw = json.dumps({"items": []}).encode()
                else:
                    raw = json.dumps({"object_id": "ok", "evidence_id": "ok", "source": {"url": "https://example.gov.cn"}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode()) if n else {}
                if self.path == "/v1/search/analytics":
                    tp = 4 if mock_mode["bad_analytics"] else 2
                    out = {"total_notices": 3, "total_projects": tp, "top_buyers": [], "top_winners": [], "top_candidates": [], "top_brands": []}
                elif self.path == "/v1/search":
                    if body.get("group_by") == "project":
                        out = {
                            "total_hits": 2,
                            "facets": {
                                "notice_types": [{"value": "award", "count": 2}],
                                "procurement_categories": [{"value": "works", "count": 2}],
                                "categories": [
                                    {"value": "it_software", "count": 2},
                                    {"value": "medical_equipment", "count": 2},
                                ],
                            },
                            "hits": [],
                        }
                    else:
                        out = {"total_hits": 3, "hits": [{"ref": {"kind": "notice", "id": seeded["f_id"]}, "summary": {"sme_reserved": False}}]}
                elif self.path == "/v1/search/watches":
                    raw = json.dumps({"id": "swt_m", "query": {}}).encode()
                    self.send_response(201)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                elif self.path.endswith("/_count"):
                    out = {"count": 3}
                elif self.path.endswith("/_search"):
                    out = {"aggregations": {"top_brands": {"buckets": []}}}
                else:
                    out = {}
                raw = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_PATCH(self):  # noqa: N802
                raw = json.dumps({"id": "swt_m", "query": {"regions": ["330000"], "keywords_any": ["CT"], "min_amount_cny": 100000}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_DELETE(self):  # noqa: N802
                self.send_response(204)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), ParityAndBadAnalyticsMock)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
            with reqctx.use(reqctx.service("test")):
                inv07 = check_inv07_parity_replay_and_smoke(
                    dom_db, excluded_sources=set(), opensearch_url=url, gateway_url=url, bearer="tok", cross_surface_samples=1,
                )
                assert inv07["status"] == "PASS", inv07
                assert inv07["metrics"]["pg_stage_deduped_notices"] == 3
                mock_mode["bad_analytics"] = True
                inv04 = check_inv04_canon_and_org_dossiers(
                    dom_db, None, excluded_sources=set(), opensearch_url=url, gateway_url=url, bearer="tok",
                )
                assert inv04["status"] == "FAIL"
                assert any("total_projects (4) > total_notices (3)" in e for e in inv04["samples"]["gateway_errors"])
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        dom_db.close()


def test_inv01_and_inv07_award_lines_checks(gate_dbs):
    seeded = _seed_clean_corpus(gate_dbs)
    now = datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)
    lid = "awl_" + "0123456789ABCDEFGHJKMNPQRS"
    with psycopg.connect(gate_dbs["dom"]) as dc:
        dc.execute(
            "INSERT INTO dom_award_lines("
            "line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id, lot_key_norm, stage, stage_rank, "
            "is_stage_active, is_project_active, is_budget_active, winner_name, winner_org_id, lot_amount_cny, full_lot_award_cny, pro_rata_amount_cny, "
            "effective_amount_cny, allocation_method, winner_evidence_ref, published_at, observed_at"
            ") VALUES (%s, %s, 1, 'shenzhen-ggzy', 'award', %s, %s, '1', 'award', 2, true, true, false, '迈瑞医疗股份有限公司', %s, 2400000, 2400000, 2400000, 2400000, 'lot_total', %s, %s, %s)",
            (lid, seeded["f_id"], seeded["pp_id"], seeded["pcl_id"], seeded["state"]["org_id"], seeded["ev_win"], now, now),
        )
        dc.execute(
            "INSERT INTO dom_award_brand_lines("
            "line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id, lot_key_norm, stage, stage_rank, "
            "is_stage_active, is_project_active, is_budget_active, brand, attribution_basis, winner_org_ids, "
            "award_amount_cny, effective_amount_cny, brand_evidence_ref, published_at, observed_at"
            ") VALUES (%s, %s, 1, 'shenzhen-ggzy', 'award', %s, %s, '1', 'award', 2, true, true, false, '迈瑞', 'item', %s, 2400000, 2400000, %s, %s, %s)",
            ("abl_" + "0123456789ABCDEFGHJKMNPQRS", seeded["f_id"], seeded["pp_id"], seeded["pcl_id"], [seeded["state"]["org_id"]], seeded["ev_win"], now, now),
        )
        dc.commit()

    dom_db = db.Database(gate_dbs["dom"], pool_timeout=2)
    evd_db = db.Database(gate_dbs["evd"], pool_timeout=2)
    try:
        with reqctx.use(reqctx.service("test")):
            inv01_ok = check_inv01_evidence_integrity(dom_db, evd_db)
            assert inv01_ok["status"] == "PASS"
            assert inv01_ok["metrics"]["orphan_award_line_ev_count"] == 0
            assert inv01_ok["metrics"]["award_lines_scanned"] == 1

            inv07_ok = check_inv07_parity_replay_and_smoke(dom_db, excluded_sources=set())
            assert inv07_ok["status"] == "PASS"
            assert inv07_ok["metrics"]["award_lines_active_notices"] == 1
            assert inv07_ok["metrics"]["award_lines_orphan_clusters"] == 0

            # Now inject an orphan ev_ref AND zero project_active lines -> both must FAIL!
            orphan_ev = "ev_" + "9" * 26
            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute(
                    "UPDATE dom_award_lines SET amount_evidence_ref = %s, is_project_active = false WHERE line_id = %s",
                    (orphan_ev, lid),
                )
                dc.commit()

            inv01_bad = check_inv01_evidence_integrity(dom_db, evd_db)
            assert inv01_bad["status"] == "FAIL"
            assert inv01_bad["metrics"]["orphan_award_line_ev_count"] == 1

            inv07_bad = check_inv07_parity_replay_and_smoke(dom_db, excluded_sources=set())
            assert inv07_bad["status"] == "FAIL"
            assert inv07_bad["metrics"]["award_lines_orphan_clusters"] == 1
    finally:
        dom_db.close()
        evd_db.close()


def test_inv07_mixed_public_and_excluded_cluster_recompute(gate_dbs):
    from miaoqia.domain_intelligence.application.award_lines import (
        recompute_excluded_clusters,
        sync_award_lines_for_notice,
    )

    seeded = _seed_clean_corpus(gate_dbs)
    now = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)
    f_stg = ids.new("ntc")
    f_pub = ids.new("ntc")
    pcl_mix = ids.new("pcl")
    pp_mix = ids.new("pp")
    ev_ref = seeded["ev_win"]
    exr_ref = ids.new("exr")
    pub_fact = {
        "id": f_pub,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "混合集群公共招标公告", "prov": {"evidence_ref": ev_ref}},
        "buyer": {"name_raw": "深圳市人民医院", "prov": {"evidence_ref": ev_ref}},
        "budget": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_ref}},
        "lots": [{"lot_key": "1"}],
        "published_at": {"value": "2026-12-08T02:00:00Z", "prov": {"evidence_ref": ev_ref}},
        "observed_at": "2026-12-08T03:00:00Z",
        "recorded_at": "2026-12-08T03:01:00Z",
    }
    stg_fact = {
        "id": f_stg,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "混合集群暂缓源中标公告", "prov": {"evidence_ref": ev_ref}},
        "buyer": {"name_raw": "深圳市人民医院", "prov": {"evidence_ref": ev_ref}},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "某测试中标公司", "prov": {"evidence_ref": ev_ref}},
                "price": {"value": "900000", "currency": "CNY", "prov": {"evidence_ref": ev_ref}},
            }],
        }],
        "published_at": {"value": "2026-12-08T02:30:00Z", "prov": {"evidence_ref": ev_ref}},
        "observed_at": "2026-12-08T03:00:00Z",
        "recorded_at": "2026-12-08T03:01:00Z",
    }

    with psycopg.connect(gate_dbs["dom"]) as dc:
        seeded_fact = dc.execute(
            "SELECT dv.content FROM dom_fact_versions dv WHERE dv.fact_id = %s AND dv.version = 1",
            (seeded["f_id"],),
        ).fetchone()[0]
        for idx, (fid, sid, ntype, fobj) in enumerate((
            (f_pub, "shenzhen-ggzy", "tender", pub_fact),
            (f_stg, "luzhou-ggzy-tzgg", "award", stg_fact),
        )):
            dc.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                (fid, sid, f"mix-{idx}"),
            )
            dc.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                (fid, json.dumps(fobj), f"sha256:{idx}" + "0" * 63, seeded["snp_id"], exr_ref, json.dumps([f"public:{sid}"]), now, now),
            )
            dc.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, region_code, budget_cny, award_amount_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, %s, %s, 'goods', %s, %s, '深圳市人民医院', '440300', %s, %s, %s, %s, %s, %s, 'notice_body', false)",
                (fid, sid, ntype, fobj["title"]["value"], pp_mix, 1000000 if ntype == "tender" else None, 900000 if ntype == "award" else None, now, now, now, now),
            )
            if idx == 0:
                dc.execute(
                    "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                    "VALUES (%s, 'mix-inv07', 'goods', '44', false, 2, %s)",
                    (pcl_mix, fid),
                )
            dc.execute(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                "VALUES (%s, %s, %s, 2, 'title', 0.9)",
                (pcl_mix, fid, sid),
            )
        dc.commit()

    dom_db = db.Database(gate_dbs["dom"], pool_timeout=2)
    try:
        with reqctx.use(reqctx.service("test")):
            with dom_db.tx() as conn:
                sync_award_lines_for_notice(conn, seeded_fact, source_id="shenzhen-ggzy", cluster_id=seeded["pcl_id"], project_id=seeded["pp_id"], excluded_sources=frozenset())
                sync_award_lines_for_notice(conn, pub_fact, source_id="shenzhen-ggzy", cluster_id=pcl_mix, project_id=pp_mix, excluded_sources=frozenset())
                sync_award_lines_for_notice(conn, stg_fact, source_id="luzhou-ggzy-tzgg", cluster_id=pcl_mix, project_id=pp_mix, excluded_sources=frozenset())

            inv_before = check_inv07_parity_replay_and_smoke(dom_db, excluded_sources={"luzhou-ggzy-tzgg"})
            assert inv_before["status"] == "FAIL"
            assert inv_before["metrics"]["award_lines_orphan_clusters"] == 1

            excl = _resolve_excluded_sources(str(PACKS_DIR), gate_dbs["acq"], allow_default_packs=False)
            assert excl is not None and "luzhou-ggzy-tzgg" in excl
            res = recompute_excluded_clusters(dom_db, excluded_sources=excl)
            assert res["clusters_found"] == 1 and res["error_count"] == 0

            inv_after = check_inv07_parity_replay_and_smoke(dom_db, excluded_sources={"luzhou-ggzy-tzgg"})
            assert inv_after["status"] == "PASS", inv_after
            assert inv_after["metrics"]["award_lines_active_notices"] == inv_after["metrics"]["pg_active_notices"] == 2
            assert inv_after["metrics"]["award_lines_orphan_clusters"] == 0
    finally:
        dom_db.close()


def test_resolve_excluded_sources_merges_staged_and_revoked_from_any_cwd(gate_dbs, tmp_path, monkeypatch):
    with psycopg.connect(gate_dbs["acq"]) as ac:
        ac.execute(
            "INSERT INTO acq_sources(source_id, handler, access) VALUES ('revoked-test-src', 'http', '{}'::jsonb)"
        )
        ac.execute(
            "SELECT acq_rights.public_source_command(%s::jsonb, 'op', 'revoke', %s)",
            (json.dumps({"action": "revoke_public", "source_id": "revoked-test-src", "expected_epoch": 0}), ids.new("evt")),
        )
        ac.commit()

    monkeypatch.chdir(tmp_path)
    with reqctx.use(reqctx.service("test")):
        assert _resolve_excluded_sources("", "", allow_default_packs=False) is None
        for allow_def in (False, True):
            merged = _resolve_excluded_sources("", gate_dbs["acq"], allow_default_packs=allow_def)
            assert merged is not None
            assert {"luzhou-ggzy-tzgg", "scbid-zbxx", "revoked-test-src"} <= merged
            assert "zhejiang-ggzy" not in merged

    # CLI entrypoint must enter reqctx before querying --acq-dsn without caller context
    from miaoqia.runtime_data.award_lines_backfill import main as bf_cli_main

    monkeypatch.setenv("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN", gate_dbs["dom"])
    rc = bf_cli_main(["--recompute-excluded-clusters", "--acq-dsn", gate_dbs["acq"], "--dry-run"])
    assert rc == 0


def test_wave19_inv04_full_scan_inv09_extreme_values_and_stress_gate(gate_dbs):
    from miaoqia.runtime_data.invariant_gate import check_inv09_extreme_values, run_stress_gate

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = db.Database(gate_dbs["dom"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test-w19-gates")):
            # 1. INV-04 full-table scan catches dirty orgs in dom_proc_notices_current, dom_award_lines, and OpenSearch
            with _MockServer(seeded["state"]) as srv:
                seeded["state"]["os_org_composite"] = {
                    "buyer.raw": ["某某局"],
                    "winners.raw": ["贵州智护医疗器械有限公司,评审得分:82.46分"],
                }
                r4_os = check_inv04_canon_and_org_dossiers(dom_db, None, excluded_sources=set(), opensearch_url=srv.url)
                assert r4_os["status"] == "FAIL"
                assert r4_os["metrics"]["bad_os_orgs_count"] == 1
                seeded["state"]["os_org_composite"] = None

            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute("UPDATE dom_proc_notices_current SET buyer_name = '某医院招标地址:合肥市' WHERE fact_id = %s", (seeded["f_id"],))
                dc.commit()
            r4_nc = check_inv04_canon_and_org_dossiers(dom_db, None, excluded_sources=set())
            assert r4_nc["status"] == "FAIL" and r4_nc["metrics"]["bad_nc_orgs_count"] == 1
            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute("UPDATE dom_proc_notices_current SET buyer_name = '深圳市南山区财政局' WHERE fact_id = %s", (seeded["f_id"],))
                dc.commit()

            # 2. INV-09 extreme-value gate catches all 4 classes (dup winner, inflation, header code/noisy lot, search vs dossier)
            bad_ntc = seeded["f_id"]
            seeded["state"]["search_hits"] = [
                {
                    "ref": {"id": bad_ntc},
                    "summary": {"project_id": seeded["pp_id"], "budget_cny": 21860000000.0, "award_amount_cny": 3762500004.10, "primary_evidence_id": seeded["ev_win"]},
                }
            ]
            seeded["state"]["summary_items"] = [{"id": seeded["pp_id"], "budget": None, "notice_count": 1}]
            seeded["state"]["lots_items"] = [{"lot_key": "1", "budget": None}]
            seeded["state"]["notice_details"] = {
                bad_ntc: {
                    "notice_id": bad_ntc,
                    "project_code": {"value": "项目名称"},
                    "max_price": {
                        "raw": "标段一1362.192789万元，标段二1077.723772万元",
                        "value": "1927890000",
                    },
                    "budget": {"value": "100000000"},
                    "award_amount": {"value": "150000000"},
                    "lots": [
                        {
                            "lot_key": "1",
                            "name": {"value": "□允许进口产品参与"},
                            "bid_results": [
                                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "测试建工有限公司"}, "price": {"value": "1881250002.05"}},
                                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "测试建工有限公司"}, "price": {"value": "1881250002.05"}},
                            ],
                        }
                    ],
                }
            }
            with _MockServer(seeded["state"]) as srv:
                r9_bad = check_inv09_extreme_values(
                    dom_db,
                    excluded_sources=set(),
                    gateway_url=srv.url,
                    bearer="tok",
                    slices=(("global", {}),),
                )
                assert r9_bad["status"] == "FAIL"
                bd = r9_bad["metrics"]["violation_breakdown"]
                for k in (
                    "header_project_code",
                    "noisy_lot_name",
                    "duplicate_lot_winner",
                    "multilot_parse_inflation",
                    "award_exceeds_budget",
                    "search_vs_dossier_budget_suppressed",
                ):
                    assert bd.get(k, 0) >= 1, (k, bd)

                # 3. Stress gate passes on healthy mock and keeps watch residue = 0
                sr = run_stress_gate(gateway_url=srv.url, bearer_token="tok", workers=2, total_requests=16)
                assert sr["verdict"] == "PASS", sr
                assert sr["http_503_count"] == 0 and sr["watch_smoke_residue"] == 0
    finally:
        dom_db.close()


def test_r22_r5_inv04_emptied_real_orgs_and_bank_header_allowlist(gate_dbs):
    """P0 #1: INV-04 flags false-emptied real orgs as P0 FAIL while allowing legitimate bank headers."""
    from miaoqia.kernel import db as kdb
    import miaoqia.runtime_data.invariant_gate as ig
    from miaoqia.runtime_data.invariant_gate import _is_false_emptied_real_org, check_inv04_canon_and_org_dossiers

    assert _is_false_emptied_real_org("开户银行：中国工商银行") is False
    assert _is_false_emptied_real_org("评标委员会：张三、李四") is False
    assert _is_false_emptied_real_org("【测试数据】测试有限公司") is False
    assert _is_false_emptied_real_org("广东省分公司") is False
    assert _is_false_emptied_real_org("某某有限公司详见PDF附件") is False
    assert _is_false_emptied_real_org("某某建设有限公司 某超过十二个汉字的自定义键值字段名:合格") is True

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = kdb.Database(gate_dbs["dom"], pool_size=1)
    try:
        with psycopg.connect(gate_dbs["dom"]) as dc:
            row = dc.execute(
                "SELECT content, value_hash, snapshot_ref FROM dom_fact_versions WHERE fact_id = %s AND version = 1",
                (seeded["f_id"],),
            ).fetchone()
            base_content, snp_ref = dict(row[0]), row[2]
            f_bank = ids.new("ntc")
            content_bank = dict(base_content, id=f_bank, contract={"supplier": {"name_raw": "开户银行：中国工商银行"}})
            dc.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'kbank', 0, 1)",
                (f_bank,),
            )
            dc.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, now(), now())",
                (f_bank, json.dumps(content_bank, ensure_ascii=False), "sha256:" + "1" * 64, snp_ref, ids.new("exr")),
            )
            dc.execute(
                "INSERT INTO dom_proc_notices_current("
                "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                ") VALUES (%s, 1, 'shenzhen-ggzy', 'contract', 'goods', '银行头测试合同', '深圳市南山区财政局', '440305', now(), now(), now(), now(), 'notice_body', false)",
                (f_bank,),
            )
            dc.commit()

        with reqctx.use(reqctx.service("test-inv04-empty")):
            r_ok = check_inv04_canon_and_org_dossiers(dom_db, None, excluded_sources=set())
            assert r_ok["metrics"]["emptied_real_orgs_total"] == 0
            assert r_ok["status"] == "PASS"

            f_bad = ids.new("ntc")
            content_bad = dict(
                base_content,
                id=f_bad,
                contract={"supplier": {"name_raw": "某某建设有限公司 某超过十二个汉字的自定义键值字段名:合格"}},
            )
            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', 'kbadempty', 0, 1)",
                    (f_bad,),
                )
                dc.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, now(), now())",
                    (f_bad, json.dumps(content_bad, ensure_ascii=False), "sha256:" + "2" * 64, snp_ref, ids.new("exr")),
                )
                dc.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'shenzhen-ggzy', 'contract', 'goods', '空公司测试合同', '深圳市南山区财政局', '440305', now(), now(), now(), now(), 'notice_body', false)",
                    (f_bad,),
                )
                dc.commit()

            r_bad = check_inv04_canon_and_org_dossiers(dom_db, None, excluded_sources=set())
            assert r_bad["status"] == "FAIL"
            assert r_bad["severity"] == "P0"
            assert r_bad["metrics"]["emptied_real_orgs_total"] == 1
    finally:
        dom_db.close()


def test_r22_r5_inv07_slice_parity_and_strict_all_stress_resources(gate_dbs, monkeypatch):
    """P0 #4, P1 #6, P1 #7: stress resource_peaks, strict_all auto-stress FAIL propagation, INV-07 <40k slice parity."""
    from miaoqia.kernel import db as kdb
    import miaoqia.runtime_data.invariant_gate as ig

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = kdb.Database(gate_dbs["dom"], pool_size=1)
    try:
        # 1. INV-07 < 40k slice mismatch -> FAIL
        seeded["state"]["slice_analytics_projects"] = {"award": 100}
        seeded["state"]["slice_group_project_hits"] = {"award": 105}
        with reqctx.use(reqctx.service("test-inv07-slice")), _MockServer(seeded["state"]) as srv:
            r7_bad = check_inv07_parity_replay_and_smoke(
                dom_db,
                excluded_sources=set(),
                opensearch_url=srv.url,
                gateway_url=srv.url,
                bearer="tok",
                cross_surface_samples=5,
            )
            assert r7_bad["status"] == "FAIL"
            assert any("award" in f for f in r7_bad["failures"])

            # 2. Match exact slices -> PASS + HLL threshold metric + unfiltered facet parity present
            seeded["state"]["slice_group_project_hits"] = {"award": 100}
            r7_ok = check_inv07_parity_replay_and_smoke(
                dom_db,
                excluded_sources=set(),
                opensearch_url=srv.url,
                gateway_url=srv.url,
                bearer="tok",
                cross_surface_samples=5,
            )
            assert r7_ok["status"] == "PASS", r7_ok["failures"]
            assert r7_ok["metrics"]["global_hll_precision_threshold"] == 40_000
            assert r7_ok["metrics"]["project_parity_slices"]["award"] == {
                "search_total_hits": 100,
                "analytics_total_projects": 100,
                "unfiltered_facet_count": 100,
                "exact_mode": True,
                "diff": 0,
                "facet_diff": 0,
            }

            # 2b. Unfiltered facet count drift on <40k slice -> FAIL
            seeded["state"]["search_facets"] = {
                "regions": [],
                "notice_types": [{"value": "award", "count": 107}],
                "procurement_categories": [{"value": "works", "count": 1}],
                "categories": [
                    {"value": "it_software", "count": 1},
                    {"value": "medical_equipment", "count": 1},
                ],
            }
            r7_facet_bad = check_inv07_parity_replay_and_smoke(
                dom_db,
                excluded_sources=set(),
                opensearch_url=srv.url,
                gateway_url=srv.url,
                bearer="tok",
                cross_surface_samples=5,
            )
            assert r7_facet_bad["status"] == "FAIL"
            assert any("unfiltered facet count (107)" in f for f in r7_facet_bad["failures"])
            seeded["state"].pop("search_facets", None)

            # 3. run_stress_gate collects PG + OpenSearch JVM resource_peaks
            sr = ig.run_stress_gate(
                gateway_url=srv.url,
                bearer_token="tok",
                dom_db=dom_db,
                opensearch_url=srv.url,
                workers=2,
                total_requests=8,
            )
            assert sr["verdict"] == "PASS"
            peaks = sr["resource_peaks"]
            assert peaks["samples_collected"] >= 1
            assert peaks["pg_peak_connections"] >= 1
            assert peaks["pg_max_connections"] >= 1
            assert peaks["opensearch_heap_peak_mb"] == 256.0
            assert peaks["opensearch_heap_peak_pct"] == 52.0
            assert peaks["opensearch_oldgen_peak_mb"] == 128.0
            assert "data_api_peak_rss_mb" in peaks
            assert "host_min_mem_available_mb" in peaks
            assert "host_min_swap_free_mb" in peaks

            # 4. strict_all=True runs stress_test automatically and fails overall verdict if stress fails
            monkeypatch.setattr(
                ig,
                "run_stress_gate",
                lambda **_kw: {"verdict": "FAIL", "http_503_count": 2, "resource_peaks": {}},
            )
            full_fail = ig.run_invariant_gate(
                dom_dsn=gate_dbs["dom"],
                evd_dsn=gate_dbs["evd"],
                ent_dsn=gate_dbs["ent"],
                opensearch_url=srv.url,
                gateway_url=srv.url,
                bearer_token="tok",
                strict_all=True,
                cross_surface_samples=5,
            )
            assert full_fail["verdict"] == "FAIL"
            assert "STRESS-TEST" in full_fail["failed_invariants"]
            assert full_fail["stress_test"]["verdict"] == "FAIL"
    finally:
        dom_db.close()


def test_inv09_unavailable_section_is_gw_error_and_linux_rss_fallback(monkeypatch, tmp_path):
    """Unavailable section responses are recorded as gateway_errors, not suppressed budgets; RSS helper resolves systemd & /proc."""
    from miaoqia.kernel import db as kdb
    import miaoqia.runtime_data.invariant_gate as ig

    # 1. Mock INV-09 where /v1/objects/pp_.../sections/summary returns status=unavailable
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(n) if n else b""
            body = json.dumps({
                "hits": [{
                    "ref": {"id": "ntc_01JXYZ00000000000000000001", "version": "1"},
                    "summary": {"project_id": "pp_01JXYZ00000000000000000001", "budget_cny": 1000000.0},
                }],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/v1/notices/"):
                payload = {"id": "ntc_01JXYZ00000000000000000001", "lots": [], "budget": {"value": "1000000", "currency": "CNY"}}
            elif self.path.endswith("/sections/summary"):
                payload = {"status": "unavailable", "reason_code": "public_data_unavailable", "items": []}
            elif self.path.endswith("/sections/lots"):
                payload = {"status": "unavailable", "reason_code": "public_data_unavailable", "items": []}
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class _FakeDom:
        @staticmethod
        def tx():
            raise AssertionError("tx should not be needed when no award_lines")

    # Quick subprocess mock test for _resolve_linux_service_rss_mb
    monkeypatch.setattr(ig.sys, "platform", "linux")
    fake_proc = tmp_path / "proc"
    p_dir = fake_proc / "4321"
    p_dir.mkdir(parents=True)
    (p_dir / "cmdline").write_bytes(b"/opt/miaoqia-data-plane/current/venv/bin/data-api\x00--role\x00data-api\x00")
    (p_dir / "status").write_text("Name:\tdata-api\nVmRSS:\t  131072 kB\n", encoding="utf-8")

    monkeypatch.setattr(ig.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "0\n"})())
    real_path = ig.Path

    def _patched_path(p):
        if p == "/proc":
            return fake_proc
        if str(p) == "/proc/4321/status":
            return p_dir / "status"
        return real_path(p)

    monkeypatch.setattr(ig, "Path", _patched_path)
    assert ig._resolve_linux_service_rss_mb() == 128.0
    monkeypatch.setattr(ig, "Path", real_path)

    # Verify INV-09 records status=unavailable in gateway_errors (not search_vs_dossier_budget_suppressed)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
        fake_db = kdb.Database.__new__(kdb.Database)

        class _RO:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            @staticmethod
            def execute(_sql, _params=None):
                return type("R", (), {"scalar_one": staticmethod(lambda: None), "all": staticmethod(lambda: [])})()

        fake_db.tx = lambda: _RO()
        res9 = ig.check_inv09_extreme_values(
            fake_db,
            excluded_sources=set(),
            gateway_url=url,
            bearer="tok",
            slices=(("global", {}),),
        )
        assert res9["status"] == "FAIL"
        assert res9["metrics"]["gateway_errors_count"] >= 1
        assert res9["metrics"]["violations_count"] == 0
        assert "status=unavailable" in res9["samples"]["gateway_errors"][0]
    finally:
        srv.shutdown()
        srv.server_close()


def test_wave20_inv03_04_05_07_new_gates(gate_dbs):
    """Wave 20 B3: verify bogus 140000, CJK-spaced brands, header code / disq req, and non-monotonic top_winners checks."""
    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = db.Database(gate_dbs["dom"], pool_size=1)
    evd_db = db.Database(gate_dbs["evd"], pool_size=1)
    ent_db = db.Database(gate_dbs["ent"], pool_size=1)
    try:
        with psycopg.connect(gate_dbs["dom"]) as c:
            # Inject national-public-resources bogus 140000 + spaced CJK brand + header project_code + disq req
            fid_w20 = ids.new("ntc")
            rev_w20 = ids.new("exr")
            bad_content = {
                "id": fid_w20,
                "version": 1,
                "info_domain": "INF-PROC",
                "object_type": "tendering.notice",
                "classification": "public",
                "notice_type": "tender",
                "procurement_category": "goods",
                "title": {"value": "杭州市人民医院医疗设备采购公告", "prov": {"evidence_ref": seeded["ev_win"]}},
                "buyer": {"name_raw": "杭州市人民医院", "prov": {"evidence_ref": seeded["ev_win"]}},
                "project_code": {"value": "项目名称"},
                "region": {"code": "140000", "name_raw": "山西省"},
                "lots": [{
                    "lot_key": "1",
                    "requirements": [{"kind": "qualification", "text": {"value": "资格审查不通过，未提供不分包声明"}}],
                }],
            }
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', 'national-public-resources', 'notice:00330100000000000001', 0, 1)",
                (fid_w20,),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:national-public-resources\"]'::jsonb, now(), now())",
                (fid_w20, json.dumps(bad_content, ensure_ascii=False), "sha256:" + "a" * 64, seeded["snp_id"], rev_w20),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current("
                "fact_id, current_version, source_id, notice_type, procurement_category, title, project_code, "
                "buyer_name, brands, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                ") VALUES (%s, 1, 'national-public-resources', 'tender', 'goods', '杭州市人民医院医疗设备采购公告', '项目名称', '杭州市人民医院', ARRAY['迈 瑞'], '140000', now(), now(), now(), now(), 'notice_body', false)",
                (fid_w20,),
            )
            c.commit()

        with reqctx.use(reqctx.service("test-w20-gate")):
            r3 = check_inv03_temporal_and_regions(dom_db, excluded_sources=set())
            assert r3["status"] == "FAIL"
            assert r3["metrics"]["national_bogus_140000_count"] == 1

            r4 = check_inv04_canon_and_org_dossiers(dom_db, ent_db, excluded_sources=set())
            assert r4["status"] == "FAIL"
            assert r4["metrics"]["cjk_spaced_brands_count"] >= 1

            r5 = check_inv05_yield_and_classification(dom_db, excluded_sources=set())
            assert r5["status"] == "FAIL"
            assert r5["metrics"]["header_project_code_count"] == 1
            assert r5["metrics"]["stale_disqualification_req_count"] == 1

            # INV-07 catches non-monotonic top_winners under rank_by=count
            seeded["state"]["top_winners"] = [
                {"value": "公司甲", "notice_count": 5, "project_count": 5, "amount_sum_cny": 100},
                {"value": "公司乙", "notice_count": 10, "project_count": 5, "amount_sum_cny": 100},
            ]
            with _MockServer(seeded["state"]) as srv:
                r7 = check_inv07_parity_replay_and_smoke(
                    dom_db, excluded_sources=set(), opensearch_url=srv.url, gateway_url=srv.url, bearer="tok",
                )
                assert r7["status"] == "FAIL"
                assert any("non-monotonic" in f for f in r7["failures"])
    finally:
        dom_db.close()
        evd_db.close()
        ent_db.close()


def test_wave20_inv05_catches_disqualification_reqs_on_non_tender_notices_real_pg(gate_dbs):
    """P0 #1: INV-05 flags disqualification requirements on candidate/award/plan notices too."""
    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = db.Database(gate_dbs["dom"], pool_size=1)
    try:
        for ntype in ("candidate", "award", "plan"):
            fid = ids.new("ntc")
            rev = ids.new("exr")
            content = {
                "id": fid,
                "version": 1,
                "info_domain": "INF-PROC",
                "object_type": "tendering.notice",
                "classification": "public",
                "notice_type": ntype,
                "procurement_category": "goods",
                "title": {"value": f"测试项目{ntype}公告", "prov": {"evidence_ref": seeded["ev_win"]}},
                "buyer": {"name_raw": "测试采购人", "prov": {"evidence_ref": seeded["ev_win"]}},
                "lots": [{
                    "lot_key": "1",
                    "requirements": [{"kind": "qualification", "text": {"value": "未提供不分包声明"}}],
                }],
            }
            with psycopg.connect(gate_dbs["dom"]) as c:
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'anhui-ggzy-construction', %s, 0, 1)",
                    (fid, f"notice:{ntype}:{fid}"),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:anhui-ggzy-construction\"]'::jsonb, now(), now())",
                    (fid, json.dumps(content, ensure_ascii=False), "sha256:" + "b" * 64, seeded["snp_id"], rev),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, region_code, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 1, 'anhui-ggzy-construction', %s, 'goods', %s, '测试采购人', '340100', now(), now(), now(), now(), 'notice_body', false)",
                    (fid, ntype, f"测试项目{ntype}公告"),
                )
                c.commit()
        with reqctx.use(reqctx.service("test-w20-gate")):
            r5 = check_inv05_yield_and_classification(dom_db, excluded_sources=set())
            assert r5["status"] == "FAIL"
            assert r5["metrics"]["stale_disqualification_req_count"] == 3
    finally:
        dom_db.close()


def test_batch_a_inv07_catches_award_line_project_id_drift_real_pg(gate_dbs):
    """Batch A (M2.3): INV-07 fails P0 on dom_award_lines / dom_award_brand_lines project_id drift and passes once synced."""
    from sqlalchemy import text

    from miaoqia.domain_intelligence.application.award_line_sync import AwardLineProjectSyncService
    from miaoqia.domain_intelligence.application.award_lines import sync_award_lines_for_notice
    from miaoqia.kernel import reqctx
    from miaoqia.runtime_data.invariant_gate import check_inv07_parity_replay_and_smoke

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = db.Database(gate_dbs["dom"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test-batch-a-gate")), dom_db.tx() as conn:
            row = conn.execute(
                text("""
                    SELECT dv.content, c.source_id, df.source_key, c.project_id, c.project_stage
                    FROM dom_proc_notices_current c
                    JOIN dom_facts df ON df.id = c.fact_id
                    JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                    WHERE c.fact_id = :fid
                """),
                {"fid": seeded["f_id"]},
            ).mappings().one()
            import copy as _copy

            fact_content = _copy.deepcopy(row["content"])
            fact_content["lots"][0]["bid_results"][0]["awarded_items"] = [
                {"name": {"value": "监护仪", "prov": {"evidence_ref": seeded["ev_win"]}}, "brand": {"value": "迈瑞", "prov": {"evidence_ref": seeded["ev_win"]}}},
            ]
            sync_award_lines_for_notice(
                conn,
                fact_content,
                source_id=str(row["source_id"]),
                source_key=str(row["source_key"]),
                cluster_id=seeded["pcl_id"],
                project_id=seeded["pp_id"],
                project_stage="awarded",
                excluded_sources=set(),
            )
        with psycopg.connect(gate_dbs["dom"]) as c:
            c.execute("UPDATE dom_award_lines SET project_id = NULL WHERE fact_id = %s", (seeded["f_id"],))
            c.execute("UPDATE dom_award_brand_lines SET project_id = 'pp_01ZZZZZZZZZZZZZZZZZZZZZZ' WHERE fact_id = %s", (seeded["f_id"],))
            c.commit()

        with reqctx.use(reqctx.service("test-batch-a-gate")):
            r7_bad = check_inv07_parity_replay_and_smoke(dom_db, excluded_sources=set())
            assert r7_bad["status"] == "FAIL"
            assert r7_bad["severity"] == "P0"
            assert r7_bad["metrics"]["award_lines_project_id_drift"] == 1
            assert r7_bad["metrics"]["award_brand_lines_project_id_drift"] == 1
            assert any("project_id_drift=1" in f for f in r7_bad["failures"])

            res = AwardLineProjectSyncService.sync_all_drifted_project_metadata(dom_db, batch_size=10)
            assert res["award_lines_updated"] == 1
            assert res["brand_lines_updated"] == 1

            r7_ok = check_inv07_parity_replay_and_smoke(dom_db, excluded_sources=set())
            assert r7_ok["metrics"]["award_lines_project_id_drift"] == 0
            assert r7_ok["metrics"]["award_brand_lines_project_id_drift"] == 0
            assert r7_ok["status"] == "PASS"
    finally:
        dom_db.close()


def test_inv01_covers_dom_notice_search_enrichments_orphans_and_version_drift(gate_dbs):
    """INV-01 scans dom_notice_search_enrichments for orphan ev_*, orphan exr_*, and fact_version drift."""
    seeded = _seed_clean_corpus(gate_dbs)
    fid = seeded["f_id"]
    with psycopg.connect(gate_dbs["dom"]) as dc:
        rev_ref = dc.execute(
            "SELECT revision_ref FROM dom_fact_versions WHERE fact_id = %s AND version = 1",
            (fid,),
        ).fetchone()[0]
        dc.execute(
            """
            INSERT INTO dom_notice_search_enrichments (
                fact_id, fact_version, search_keywords, decision_brief, revision_ref, enrichment_hash
            ) VALUES (%s, 1, %s::jsonb, %s::jsonb, %s, %s)
            """,
            (
                fid,
                json.dumps([{"keyword": "医疗监护仪", "prov": {"evidence_ref": seeded["ev_win"]}}]),
                json.dumps({"summary": "Valid seeded summary", "prov": {"evidence_ref": seeded["ev_win"]}}),
                rev_ref,
                "h1",
            ),
        )
        dc.commit()

    dom_db = db.Database(gate_dbs["dom"], pool_timeout=2)
    evd_db = db.Database(gate_dbs["evd"], pool_timeout=2)
    try:
        with reqctx.use(reqctx.service("test")):
            ok = check_inv01_evidence_integrity(dom_db, evd_db)
            assert ok["status"] == "PASS"
            assert ok["metrics"]["search_enrichments_scanned"] == 1
            assert ok["metrics"]["orphan_enrichment_ev_count"] == 0
            assert ok["metrics"]["orphan_enrichment_revision_count"] == 0
            assert ok["metrics"]["stale_enrichment_version_count"] == 0

            # 1. Orphan ev_* inside dom_notice_search_enrichments -> INV-01 FAIL!
            orphan_ev = "ev_" + "8" * 26
            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute(
                    "UPDATE dom_notice_search_enrichments SET decision_brief = %s::jsonb WHERE fact_id = %s",
                    (json.dumps({"summary": "Orphan ev", "prov": {"evidence_ref": orphan_ev}}), fid),
                )
                dc.commit()
            bad_ev = check_inv01_evidence_integrity(dom_db, evd_db)
            assert bad_ev["status"] == "FAIL"
            assert bad_ev["metrics"]["orphan_enrichment_ev_count"] == 1
            assert orphan_ev in bad_ev["samples"]["orphan_enrichment_evs"]

            # 2. Restore valid ev_*, inject orphan revision_ref exr_* -> INV-01 FAIL!
            orphan_exr = "exr_" + "7" * 26
            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute(
                    "UPDATE dom_notice_search_enrichments SET decision_brief = %s::jsonb, revision_ref = %s WHERE fact_id = %s",
                    (json.dumps({"summary": "Valid ev", "prov": {"evidence_ref": seeded["ev_win"]}}), orphan_exr, fid),
                )
                dc.commit()
            bad_exr = check_inv01_evidence_integrity(dom_db, evd_db)
            assert bad_exr["status"] == "FAIL"
            assert bad_exr["metrics"]["orphan_enrichment_revision_count"] == 1
            assert orphan_exr in bad_exr["samples"]["orphan_enrichment_revs"]

            # 3. Restore valid revision_ref, drift fact_version -> INV-01 FAIL!
            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute(
                    "UPDATE dom_notice_search_enrichments SET revision_ref = %s, fact_version = 9 WHERE fact_id = %s",
                    (rev_ref, fid),
                )
                dc.commit()
            bad_ver = check_inv01_evidence_integrity(dom_db, evd_db)
            assert bad_ver["status"] == "FAIL"
            assert bad_ver["metrics"]["stale_enrichment_version_count"] == 1
            assert fid in bad_ver["samples"]["stale_enrichment_version_fids"]
    finally:
        dom_db.close()
        evd_db.close()


def test_m3_inv02_stuck_award_inv07_cand_dup_and_converge_real_pg(gate_dbs):
    """INV-02 catches stuck announced projects with award members; INV-07 catches candidate dups; CascadeReconciler heals both."""
    seeded = _seed_clean_corpus(gate_dbs)
    now = datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)
    t_fid = ids.new("ntc")
    aw_fid = ids.new("ntc")
    stuck_pp = ids.new("pp")
    pcl_stuck = ids.new("pcl")
    ev_stuck = ids.new("ev")
    snp_t = ids.new("snp")
    snp_aw = ids.new("snp")
    rev_t = ids.new("exr")
    rev_aw = ids.new("exr")
    cand_fid = ids.new("ntc")
    pcl_cand = ids.new("pcl")

    t_prov = {"evidence_ref": ev_stuck, "method": "rule", "confidence": 1.0}
    t_content = {
        "id": t_fid,
        "version": 1,
        "schema_version": "1.2.0",
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "source_id": "shenzhen-ggzy",
        "source_key": f"k:{t_fid}",
        "ordinal": 1,
        "snapshot_ref": snp_t,
        "revision_ref": rev_t,
        "rights_tags": ["public:shenzhen-ggzy"],
        "classification": "public",
        "observed_at": "2026-12-01T08:00:00Z",
        "recorded_at": "2026-12-01T08:00:00Z",
        "published_at": "2026-12-01T08:00:00Z",
        "notice_type": "tender",
        "procurement_category": "goods",
        "title": {"value": "深圳市医疗影像设备采购招标公告", "prov": t_prov},
        "buyer": {"name_raw": "深圳市人民医院", "prov": t_prov},
        "lots": [],
    }
    aw_content = {
        "id": aw_fid,
        "version": 1,
        "schema_version": "1.2.0",
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "source_id": "shenzhen-ggzy",
        "source_key": f"k:{aw_fid}",
        "ordinal": 1,
        "snapshot_ref": snp_aw,
        "revision_ref": rev_aw,
        "rights_tags": ["public:shenzhen-ggzy"],
        "classification": "public",
        "observed_at": "2026-12-05T08:00:00Z",
        "recorded_at": "2026-12-05T08:00:00Z",
        "published_at": "2026-12-05T08:00:00Z",
        "notice_type": "award",
        "procurement_category": "goods",
        "title": {"value": "深圳市医疗影像设备采购中标结果公告", "prov": t_prov},
        "buyer": {"name_raw": "深圳市人民医院", "prov": t_prov},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "深圳迈瑞医疗科技股份有限公司", "prov": t_prov},
                "price": {"value": "1200000", "currency": "CNY", "prov": t_prov},
            }],
        }],
    }
    pp_content = {
        "id": stuck_pp,
        "version": 1,
        "schema_version": "1.2.0",
        "info_domain": "INF-PROC",
        "object_type": "tendering.procurement_project",
        "classification": "public",
        "rights_tags": ["public:shenzhen-ggzy"],
        "observed_at": "2026-12-05T08:00:00Z",
        "recorded_at": "2026-12-05T08:00:00Z",
        "stage": "announced",  # Stale pre-M3.1 stage despite aw_fid member!
        "title": {"value": "深圳市医疗影像设备采购招标公告", "prov": t_prov},
        "buyer": {"name_raw": "深圳市人民医院", "prov": t_prov},
        "notice_refs": [
            {"id": t_fid, "version": 1},
            {"id": aw_fid, "version": 1},
        ],
        "lots": [],
    }
    cand_content = {
        "id": cand_fid,
        "version": 1,
        "schema_version": "1.2.0",
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "source_id": "shenzhen-ggzy",
        "source_key": f"k:{cand_fid}",
        "ordinal": 1,
        "snapshot_ref": seeded["snp_id"],
        "revision_ref": seeded.get("rev_id") or rev_aw,
        "rights_tags": ["public:shenzhen-ggzy"],
        "classification": "public",
        "observed_at": "2026-12-06T08:00:00Z",
        "recorded_at": "2026-12-06T08:00:00Z",
        "published_at": "2026-12-06T08:00:00Z",
        "notice_type": "candidate",
        "procurement_category": "goods",
        "title": {"value": "深圳市检验耗材候选人公示", "prov": t_prov},
        "buyer": {"name_raw": "深圳市中医院", "prov": t_prov},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "candidate",
                "rank": 1,
                "bidder": {"name_raw": "华大基因股份有限公司", "prov": t_prov},
                "price": {"value": "500000", "currency": "CNY", "prov": t_prov},
            }],
        }],
    }

    with psycopg.connect(gate_dbs["evd"]) as ec:
        for seq_idx, (sid, rid, fac) in enumerate(((snp_t, rev_t, t_content), (snp_aw, rev_aw, aw_content)), start=2):
            ec.execute(
                "INSERT INTO evd_snapshots (id, source_id, source_key, seq, normalized_hash, raw_sha256, artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at) "
                "VALUES (%s, 'shenzhen-ggzy', %s, %s, %s, %s, %s, %s, 'text/html', 'doc.html@1.0.0', '[\"public:shenzhen-ggzy\"]'::jsonb, %s)",
                (sid, f"sk:{sid}", seq_idx, "sha256:" + "a" * 64, "sha256:" + "b" * 64, f"raw/{sid}", f"norm/{sid}", now),
            )
            ec.execute(
                "INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings) "
                "VALUES (%s, %s, 'proc.tender-notice@0.5.24', 'INF-PROC', '1.12.6', %s::jsonb, 'ok', '[]'::jsonb)",
                (rid, sid, json.dumps([fac], ensure_ascii=False)),
            )
            ec.execute(
                "INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash) "
                "VALUES (%s, %s, 'doc.html@1.0.0', '{\"block\":0,\"char_start\":0,\"char_end\":4}'::jsonb, %s) ON CONFLICT DO NOTHING",
                (ev_stuck, sid, "sha256:" + "c" * 64),
            )
        ec.commit()

    with psycopg.connect(gate_dbs["dom"]) as dc:
        for fid, ot, src_k, cont, sid, rid in (
            (t_fid, "tendering.notice", t_content["source_key"], t_content, snp_t, rev_t),
            (aw_fid, "tendering.notice", aw_content["source_key"], aw_content, snp_aw, rev_aw),
            (cand_fid, "tendering.notice", cand_content["source_key"], cand_content, seeded["snp_id"], rev_aw),
            (stuck_pp, "tendering.procurement_project", f"pp:{stuck_pp}", pp_content, snp_aw, rev_aw),
        ):
            dc.execute(
                "INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', %s, 'shenzhen-ggzy', %s, 0, 1)",
                (fid, ot, src_k),
            )
            dc.execute(
                "INSERT INTO dom_fact_versions (fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                (fid, json.dumps(cont, ensure_ascii=False), "sha256:" + "e" * 64, sid, rid, now, now),
            )
        for fid, nt, pid, ttl in (
            (t_fid, "tender", stuck_pp, t_content["title"]["value"]),
            (aw_fid, "award", stuck_pp, aw_content["title"]["value"]),
            (cand_fid, "candidate", None, cand_content["title"]["value"]),
        ):
            dc.execute(
                "INSERT INTO dom_proc_notices_current (fact_id, current_version, source_id, notice_type, procurement_category, project_id, project_stage, title, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, 'shenzhen-ggzy', %s, 'goods', %s, %s, %s, %s, %s, %s, %s, 'notice_body', false)",
                (fid, nt, pid, "announced" if pid else "candidate_published", ttl, now, now, now, now),
            )
        dc.execute(
            "INSERT INTO dom_project_clusters (cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
            "VALUES (%s, %s, 'goods', '44', false, 2, %s)",
            (pcl_stuck, f"44|goods|{t_fid}", t_fid),
        )
        dc.execute(
            "INSERT INTO dom_project_clusters (cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
            "VALUES (%s, %s, 'goods', '44', false, 1, %s)",
            (pcl_cand, f"44|goods|{cand_fid}", cand_fid),
        )
        for cid, fid in ((pcl_stuck, t_fid), (pcl_stuck, aw_fid), (pcl_cand, cand_fid)):
            dc.execute(
                "INSERT INTO dom_project_cluster_members (cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup) VALUES (%s, %s, 'shenzhen-ggzy', 1, 'exact_code', 1.0, false)",
                (cid, fid),
            )
            dc.execute(
                "INSERT INTO dom_notice_canonical_keys (fact_id, fact_version, source_id, source_tier, scope, notice_type, stage_bucket, body_sha256, body_simhash, simhash_b0, simhash_b1, simhash_b2, simhash_b3, project_id, is_content_dup, completeness_score, effective_pub_at) "
                "VALUES (%s, 1, 'shenzhen-ggzy', 1, 'goods', %s, %s, 's', 1, 1, 1, 1, 1, %s, false, 80, %s)",
                (fid, "tender" if fid == t_fid else ("award" if fid == aw_fid else "candidate"), "tender" if fid == t_fid else ("award" if fid == aw_fid else "candidate"), stuck_pp if fid in (t_fid, aw_fid) else None, now),
            )
        # Seed stale award lines + duplicate candidate rows on cand_fid
        for dup_idx in range(2):
            dc.execute(
                "INSERT INTO dom_award_lines (line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id, is_content_dup, lot_key_norm, stage, stage_rank, is_stage_active, is_project_active, winner_name, winner_role, effective_amount_cny, allocation_method, published_at, observed_at) "
                "VALUES (%s, %s, 1, 'shenzhen-ggzy', 'candidate', NULL, %s, false, '1', 'candidate', 1, true, true, '华大基因股份有限公司', 'candidate', 500000, 'lot_total', %s, %s)",
                (award_line_id_for(cand_fid, "1", dup_idx, 0, 0), cand_fid, pcl_cand, now, now),
            )
        dc.execute(
            "INSERT INTO dom_award_lines (line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id, is_content_dup, lot_key_norm, stage, stage_rank, is_stage_active, is_project_active, winner_name, winner_role, effective_amount_cny, allocation_method, published_at, observed_at) "
            "VALUES (%s, %s, 1, 'shenzhen-ggzy', 'award', %s, %s, false, '1', 'award', 2, true, true, '深圳迈瑞医疗科技股份有限公司', 'winner', 1200000, 'lot_total', %s, %s)",
            (award_line_id_for(aw_fid, "1", 0, 0, 0), aw_fid, stuck_pp, pcl_stuck, now, now),
        )
        dc.execute(
            "INSERT INTO dom_award_lines (line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id, is_content_dup, lot_key_norm, stage, stage_rank, is_stage_active, is_project_active, winner_name, winner_role, allocation_method, published_at, observed_at) "
            "VALUES (%s, %s, 1, 'shenzhen-ggzy', 'tender', %s, %s, false, '1', 'tender', 0, false, false, NULL, NULL, 'unallocated', %s, %s)",
            (award_line_id_for(t_fid, "1", 0, 0, 0), t_fid, stuck_pp, pcl_stuck, now, now),
        )
        dc.commit()

    dom_db = db.Database(gate_dbs["dom"], pool_timeout=2)
    reader = evidence.extractions(gate_dbs["evd"])
    try:
        with reqctx.use(reqctx.service("test")):
            inv2_bad = check_inv02_clustering_hygiene(dom_db, excluded_sources=set())
            assert inv2_bad["status"] == "FAIL"
            assert inv2_bad["metrics"]["stuck_award_announced_projects"] == 1
            assert stuck_pp in {x["project_id"] for x in inv2_bad["samples"]["stuck_award_announced_projects"]}

            inv7_bad = check_inv07_parity_replay_and_smoke(dom_db, excluded_sources=set())
            assert inv7_bad["status"] == "FAIL"
            assert inv7_bad["metrics"]["candidate_dup_award_lines"] == 1

            conv_report = CascadeReconciler(dom_db, evd_reader=reader, packs_dir=PACKS_DIR).run()
            assert conv_report["stages"]["refresh_projects"]["updated"] >= 1
            assert conv_report["stages"]["backfill_award_lines"]["candidate_dup_facts_detected"] == 1

            inv2_ok = check_inv02_clustering_hygiene(dom_db, excluded_sources=set())
            assert inv2_ok["status"] == "PASS"
            assert inv2_ok["metrics"]["stuck_award_announced_projects"] == 0

            inv7_ok = check_inv07_parity_replay_and_smoke(dom_db, excluded_sources=set())
            assert inv7_ok["metrics"]["candidate_dup_award_lines"] == 0
    finally:
        dom_db.close()


def test_m3_inv10_metamorphic_cross_surface_mock_http(gate_dbs):
    """INV-10 verifies 4-mode analytics identities, zero top_cities duplicates, eligibility hygiene, 3-way detail parity, and sme_reserved:true."""
    seeded = _seed_clean_corpus(gate_dbs)
    now = datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)
    pp_id = seeded["pp_id"]
    ntc_id = seeded["f_id"]

    # Update seeded notice_type in dom_proc_notices_current to include a tender for eligibility check
    t_ntc = ids.new("ntc")
    with psycopg.connect(gate_dbs["dom"]) as dc:
        dc.execute(
            "INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
            "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', %s, 0, 1)",
            (t_ntc, f"k:{t_ntc}"),
        )
        dc.execute(
            "INSERT INTO dom_fact_versions (fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
            "VALUES (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
            (t_ntc, "sha256:" + "f" * 64, seeded["snp_id"], ids.new("exr"), now, now),
        )
        dc.execute(
            "INSERT INTO dom_proc_notices_current (fact_id, current_version, source_id, project_id, notice_type, procurement_category, project_stage, title, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
            "VALUES (%s, 1, 'shenzhen-ggzy', %s, 'tender', 'goods', 'announced', '测试招标公告', %s, %s, %s, %s, 'notice_body', false)",
            (t_ntc, pp_id, now, now, now, now),
        )
        pp_doc = {
            "id": pp_id,
            "version": 1,
            "info_domain": "INF-PROC",
            "object_type": "tendering.procurement_project",
            "classification": "public",
            "rights_tags": ["public:shenzhen-ggzy"],
            "observed_at": "2026-12-08T02:00:00Z",
            "recorded_at": "2026-12-08T02:00:00Z",
            "stage": "awarded",
            "title": {"value": "深圳市医疗器械采购中标公告", "prov": {"evidence_ref": seeded["ev_win"]}},
            "buyer": {"name_raw": "深圳市南山区财政局", "prov": {"evidence_ref": seeded["ev_win"]}},
            "notice_refs": [{"id": ntc_id, "version": 1}],
            "lots": [{"lot_key": "1", "name": {"value": "第一包", "prov": {"evidence_ref": seeded["ev_win"]}}}],
        }
        dc.execute(
            "INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
            "VALUES (%s, 'INF-PROC', 'tendering.procurement_project', 'shenzhen-ggzy', %s, 0, 1)",
            (pp_id, f"pp:{pp_id}"),
        )
        dc.execute(
            "INSERT INTO dom_fact_versions (fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
            "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
            (pp_id, json.dumps(pp_doc, ensure_ascii=False), "sha256:" + "0" * 64, seeded["snp_id"], ids.new("exr"), now, now),
        )
        dc.commit()

    state = {"leak_elig": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}
            if self.path == "/v1/search/analytics":
                resp = {
                    "total_notices": 10,
                    "amount_stats": {"priced_count": 4, "sum_cny": 1000.0},
                    "notice_type_breakdown": [{"value": "tender", "notice_count": 6, "amount_sum_cny": 400.0}, {"value": "award", "notice_count": 4, "amount_sum_cny": 600.0}],
                    "stage_breakdown": [{"value": "announced", "notice_count": 6, "amount_sum_cny": 400.0}, {"value": "awarded", "notice_count": 4, "amount_sum_cny": 600.0}],
                    "trend": [{"bucket_start": "2026-12-01T00:00:00Z", "notice_count": 10, "amount_sum_cny": 1000.0}],
                    "top_cities": [
                        {"value": "440300", "label": "深圳市", "notice_count": 5},
                        {"value": "330100", "label": "杭州市", "notice_count": 3},
                    ],
                }
            elif self.path == "/v1/search":
                req_b = body if isinstance(body, dict) else {}
                if req_b.get("sort") == "published_desc":
                    resp = {
                        "total_hits": 1,
                        "hits": [{"ref": {"id": ntc_id}, "summary": {"project_id": pp_id}}],
                    }
                else:
                    resp = {
                        "total_hits": 1,
                        "hits": [{"ref": {"id": ntc_id}, "summary": {"sme_reserved": True}}],
                    }
            else:
                resp = {}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            from urllib.parse import parse_qs, urlsplit

            parsed = urlsplit(self.path)
            qs = parse_qs(parsed.query)
            if "limit" in qs and int(qs["limit"][0]) > 20:
                raw_err = json.dumps({"status": 400, "detail": "limit must be <= 20"}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw_err)))
                self.end_headers()
                self.wfile.write(raw_err)
                return

            if "/v1/objects/ntc_" in parsed.path:
                raw_err = json.dumps({"status": 400, "detail": "object_id must be pp_/prj_/org_"}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw_err)))
                self.end_headers()
                self.wfile.write(raw_err)
                return

            if "/sections/eligibility" in parsed.path:
                req_txt = "https://ggzy.gz.gov.cn/leaked" if state["leak_elig"] else "具备医疗器械经营许可证"
                items = [{"lot_key": "1", "requirements": [{"kind": "general", "text": {"value": req_txt}}]}]
                resp = {"status": "ok", "items": items}
            elif parsed.path.startswith("/v1/notices/"):
                resp = {
                    "notice_id": t_ntc,
                    "notice": {"lots": [{"lot_key": "1", "requirements": [{"kind": "general", "text": {"value": "具备医疗器械经营许可证"}}]}]},
                }
            elif "/sections/lots" in parsed.path:
                resp = {"status": "ok", "items": [{"lot_key": "1", "winners": [{"bidder": {"name_raw": "迈瑞"}, "price": {"value": "2400000", "currency": "CNY"}}]}]}
            elif "/sections/summary" in parsed.path:
                resp = {"status": "ok", "items": [{"id": pp_id, "notice_count": 2, "winners": [{"bidder": {"name_raw": "迈瑞"}, "price": {"value": "2400000", "currency": "CNY"}}]}]}
            elif "/sections/notice_timeline" in parsed.path:
                cur = (qs.get("cursor") or [""])[0]
                if not cur:
                    resp = {"status": "ok", "items": [{"id": ntc_id}], "next_cursor": "page2_tok"}
                else:
                    resp = {"status": "ok", "items": [{"id": f"{ntc_id}_2"}]}
            else:
                resp = {"status": "ok"}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    dom_db = db.Database(gate_dbs["dom"], pool_timeout=2)
    try:
        gw_url = f"http://127.0.0.1:{srv.server_port}"
        with reqctx.use(reqctx.service("test")):
            ok = check_inv10_metamorphic_cross_surface(dom_db, excluded_sources=set(), gateway_url=gw_url, bearer="tok")
            assert ok["status"] == "PASS", ok

            state["leak_elig"] = True
            bad = check_inv10_metamorphic_cross_surface(dom_db, excluded_sources=set(), gateway_url=gw_url, bearer="tok")
            assert bad["status"] == "FAIL"
            assert bad["metrics"]["eligibility_leaks_count"] == 1
    finally:
        srv.shutdown()
        srv.server_close()
        dom_db.close()


def test_inv07_os_retracted_pp_and_stale_project_id_drift(gate_dbs):
    """INV-07 (P0): fails on retracted pp_ active OS refs or docvalue_fields project_id drift vs PG."""
    from miaoqia.kernel import db as kdb

    seeded = _seed_clean_corpus(gate_dbs)
    ret_pp = ids.new("pp")
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    with psycopg.connect(gate_dbs["dom"]) as dc:
        dc.execute(
            "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
            "VALUES (%s, 'INF-PROC', 'tendering.procurement_project', 'shenzhen-ggzy', 'ret-pp-1', 0, 1)",
            (ret_pp,),
        )
        dc.execute(
            "INSERT INTO dom_fact_retractions(fact_id, fact_version, snapshot_ref, revision_ref, reason_code, retracted_at) "
            "VALUES (%s, 1, %s, %s, 'project_consolidated', %s)",
            (ret_pp, seeded["snp_id"], ids.new("exr"), now),
        )
        dc.commit()

    dom_db = kdb.Database(gate_dbs["dom"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test-inv07-drift")), _MockServer(seeded["state"]) as srv:
            seeded["state"]["os_drift_hits"] = [
                {"_source": {"ref": {"kind": "notice", "id": seeded["f_id"]}}, "fields": {"project_id": [seeded["pp_id"]]}}
            ]
            r_ok = check_inv07_parity_replay_and_smoke(
                dom_db, excluded_sources=set(), opensearch_url=srv.url, gateway_url=srv.url, bearer="tok", cross_surface_samples=1,
            )
            assert r_ok["status"] == "PASS", r_ok["failures"]
            assert r_ok["metrics"]["os_retracted_pp_active"] == 0
            assert r_ok["metrics"]["os_stale_project_id_drift"] == 0

            seeded["state"]["retracted_pp_active_count"] = 2
            r_ret = check_inv07_parity_replay_and_smoke(
                dom_db, excluded_sources=set(), opensearch_url=srv.url, gateway_url=srv.url, bearer="tok", cross_surface_samples=1,
            )
            assert r_ret["status"] == "FAIL"
            assert r_ret["metrics"]["os_retracted_pp_active"] == 4
            assert any("retracted pp_ active" in f for f in r_ret["failures"])

            seeded["state"]["retracted_pp_active_count"] = 0
            seeded["state"]["os_drift_hits"] = [
                {"_source": {"ref": {"kind": "notice", "id": seeded["f_id"]}}, "fields": {"project_id": [ret_pp]}}
            ]
            r_drift = check_inv07_parity_replay_and_smoke(
                dom_db, excluded_sources=set(), opensearch_url=srv.url, gateway_url=srv.url, bearer="tok", cross_surface_samples=1,
            )
            assert r_drift["status"] == "FAIL"
            assert r_drift["metrics"]["os_stale_project_id_drift"] == 1
            assert any("stale project_id drift" in f for f in r_drift["failures"])

            # Rights-withheld pp_* (mixed with an excluded source) missing in OS is allowed and counted cleanly,
            # while an approved live pp_* (even with junk project_code) missing in OS still FAILS.
            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.procurement_project', 'shenzhen-ggzy', 'pp-k1', 0, 1) "
                    "ON CONFLICT (id) DO NOTHING",
                    (seeded["pp_id"],),
                )
                dc.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, '{\"project_code\":{\"value\":\"SZ-2026-001\"}}'::jsonb, %s, '1.3.0', %s, %s, '[\"/project_code\"]'::jsonb, '[\"public:shenzhen-ggzy\", \"public:excluded-src\"]'::jsonb, %s, %s)",
                    (seeded["pp_id"], "sha256:" + "e" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                dc.commit()
            seeded["state"]["os_drift_hits"] = [
                {"_source": {"ref": {"kind": "notice", "id": seeded["f_id"]}}, "fields": {}}
            ]
            r_withheld = check_inv07_parity_replay_and_smoke(
                dom_db, excluded_sources={"excluded-src"}, opensearch_url=srv.url, gateway_url=srv.url, bearer="tok", cross_surface_samples=1,
            )
            assert r_withheld["metrics"]["os_stale_project_id_drift"] == 0
            assert r_withheld["metrics"]["os_rights_withheld_project_id_count"] == 1

            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 2, '{\"project_code\":{\"value\":\"/\"}}'::jsonb, %s, '1.3.0', %s, %s, '[\"/project_code\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (seeded["pp_id"], "sha256:" + "f" * 64, seeded["snp_id"], ids.new("exr"), now, now),
                )
                dc.execute("UPDATE dom_facts SET current_version = 2 WHERE id = %s", (seeded["pp_id"],))
                dc.commit()
            r_missing = check_inv07_parity_replay_and_smoke(
                dom_db, excluded_sources={"excluded-src"}, opensearch_url=srv.url, gateway_url=srv.url, bearer="tok", cross_surface_samples=1,
            )
            assert r_missing["status"] == "FAIL"
            assert r_missing["metrics"]["os_stale_project_id_drift"] == 1

            # Capabilities parity gate: drift vs OpenSearch or empty by_category fails INV-07
            seeded["state"]["os_drift_hits"] = [
                {"_source": {"ref": {"kind": "notice", "id": seeded["f_id"]}}, "fields": {}}
            ]
            seeded["state"]["capabilities_body"] = {
                "coverage": {
                    "total_notices": 99,
                    "by_category": [{"category": "medical_equipment", "notice_count": 99, "result_notice_count": 1}],
                }
            }
            r_cap_drift = check_inv07_parity_replay_and_smoke(
                dom_db, excluded_sources={"excluded-src"}, opensearch_url=srv.url, gateway_url=srv.url, bearer="tok", cross_surface_samples=1,
            )
            assert r_cap_drift["status"] == "FAIL"
            assert r_cap_drift["metrics"]["capabilities_total_notices"] == 99
            assert any("/v1/capabilities total_notices (99) != OpenSearch active (1)" in f for f in r_cap_drift["failures"])

            seeded["state"]["capabilities_body"] = {
                "coverage": {"total_notices": 1, "by_category": []}
            }
            r_cap_cat = check_inv07_parity_replay_and_smoke(
                dom_db, excluded_sources={"excluded-src"}, opensearch_url=srv.url, gateway_url=srv.url, bearer="tok", cross_surface_samples=1,
            )
            assert r_cap_cat["status"] == "FAIL"
            assert any("by_category empty" in f for f in r_cap_cat["failures"])
    finally:
        dom_db.close()


def test_inv10_published_desc_top100_null_project_id_fail_closed(gate_dbs):
    """INV-10 (P0): fails if either PG dom_proc_notices_current or Gateway published_desc top-100 lacks pp_*."""
    from miaoqia.kernel import db as kdb

    seeded = _seed_clean_corpus(gate_dbs)
    dom_db = kdb.Database(gate_dbs["dom"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test-inv10-top100")), _MockServer(seeded["state"]) as srv:
            seeded["state"]["sort_hits"] = [
                {"ref": {"id": seeded["f_id"]}, "summary": {"published_at": "2026-12-08T10:00:00Z"}},
            ]
            r_gw_bad = check_inv10_metamorphic_cross_surface(
                dom_db, excluded_sources=set(), gateway_url=srv.url, bearer="tok",
            )
            assert r_gw_bad["status"] == "FAIL"
            assert r_gw_bad["metrics"]["pg_published_desc_top100_null_project_id"] == 0
            assert r_gw_bad["metrics"]["gw_published_desc_top100_null_project_id"] == 1

            seeded["state"]["sort_hits"] = [
                {"ref": {"id": seeded["f_id"]}, "summary": {"project_id": seeded["pp_id"], "published_at": "2026-12-08T10:00:00Z"}},
            ]
            with psycopg.connect(gate_dbs["dom"]) as dc:
                dc.execute("UPDATE dom_proc_notices_current SET project_id = NULL WHERE fact_id = %s", (seeded["f_id"],))
                dc.commit()
            r_pg_bad = check_inv10_metamorphic_cross_surface(
                dom_db, excluded_sources=set(), gateway_url=srv.url, bearer="tok",
            )
            assert r_pg_bad["status"] == "FAIL"
            assert r_pg_bad["metrics"]["pg_published_desc_top100_null_project_id"] == 1
            assert r_pg_bad["metrics"]["gw_published_desc_top100_null_project_id"] == 0
    finally:
        dom_db.close()


def test_bearer_file_rotation_refreshes_on_401(tmp_path, monkeypatch):
    from miaoqia.runtime_data import invariant_gate

    tok_file = tmp_path / "bearer.txt"
    tok_file.write_text("tok-initial\n", encoding="utf-8")
    assert invariant_gate._current_bearer("fallback", str(tok_file)) == "tok-initial"

    tok_file.write_text("tok-rotated-1\n", encoding="utf-8")
    assert invariant_gate._current_bearer("tok-initial", str(tok_file)) == "tok-rotated-1"

    calls: list[str] = []

    def _fake_http(method, url, *, payload=None, headers=None, timeout=8.0, ssl_context=None):
        auth = (headers or {}).get("Authorization", "")
        calls.append(auth)
        if auth == "Bearer tok-stale":
            tok_file.write_text("tok-rotated-2\n", encoding="utf-8")
            return 401, {"error": "expired"}
        return 200, {"ok": True}

    monkeypatch.setattr(invariant_gate, "http_json", _fake_http)

    # Rotated token on 401 retries once and succeeds.
    tok_file.write_text("tok-stale\n", encoding="utf-8")
    hdrs = {"Authorization": "Bearer tok-stale"}
    st, body = invariant_gate._gw_http_json("GET", "https://example.invalid/x", headers=hdrs, bearer_file=str(tok_file))
    assert (st, body) == (200, {"ok": True})
    assert calls == ["Bearer tok-stale", "Bearer tok-rotated-2"]

    # Unchanged token on 401 does NOT retry and returns 401.
    calls.clear()
    def _static_401(method, url, *, payload=None, headers=None, timeout=8.0, ssl_context=None):
        calls.append((headers or {}).get("Authorization", ""))
        return 401, {"error": "bad"}

    monkeypatch.setattr(invariant_gate, "http_json", _static_401)
    st2, _ = invariant_gate._gw_http_json("GET", "https://example.invalid/x", headers={"Authorization": "Bearer tok-rotated-2"}, bearer_file=str(tok_file))
    assert st2 == 401
    assert calls == ["Bearer tok-rotated-2"]


def test_multilot_conservation_checks_all_lots_and_flags_all_duplicate(gate_dbs):
    from miaoqia.runtime_data.quality_common import find_multilot_award_conservation_violations

    dom_db = db.Database(gate_dbs["dom"])
    try:
        now = datetime.now(timezone.utc)
        snp = ids.new("snp")
        exr = ids.new("exr")
        pp_ok = ids.new("pp")
        pp_dup = ids.new("pp")
        ok_doc = {
            "stage": "awarded",
            "rights_tags": ["public:shenzhen-ggzy"],
            "award_amount": {"value": "15192000", "currency": "CNY"},
            "lots": [
                {"lot_key": "seg:1", "award_amount": {"value": "2182000", "currency": "CNY"}},
                {"lot_key": "seg:2", "award_amount": {"value": "4180000", "currency": "CNY"}},
                {"lot_key": "seg:3", "award_amount": {"value": "4300000", "currency": "CNY"}},
                {"lot_key": "all", "award_amount": {"value": "4530000", "currency": "CNY"}},
            ],
        }
        dup_doc = {
            "stage": "awarded",
            "rights_tags": ["public:shenzhen-ggzy"],
            "award_amount": {"value": "12000000", "currency": "CNY"},
            "lots": [
                {"lot_key": "seg:1", "award_amount": {"value": "2000000", "currency": "CNY"}},
                {"lot_key": "seg:2", "award_amount": {"value": "4000000", "currency": "CNY"}},
                {"lot_key": "all", "award_amount": {"value": "6000000", "currency": "CNY"}},
            ],
        }
        with psycopg.connect(gate_dbs["dom"]) as dc:
            for pid, doc, sk in ((pp_ok, ok_doc, "ok"), (pp_dup, dup_doc, "dup")):
                dc.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.procurement_project', 'shenzhen-ggzy', %s, 0, 1)",
                    (pid, sk),
                )
                dc.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.4.0', %s, %s, '[\"/stage\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (pid, json.dumps(doc), "sha256:" + "a" * 64, snp, exr, now, now),
                )
            dc.commit()
        with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
            vs = find_multilot_award_conservation_violations(conn, excluded_sources=set(), limit=20)
        assert len(vs) == 1
        assert vs[0]["project_id"] == pp_dup
        assert vs[0]["kind"] == "all_lot_duplicates_named_lots"
    finally:
        dom_db.close()


def test_expected_summary_effective_amount_precedence():
    from miaoqia.runtime_data.invariant_gate import _expected_summary_effective_amount_cny

    assert (
        _expected_summary_effective_amount_cny(
            {
                "budget": {"value": "6548294.85", "currency": "CNY"},
                "candidate_rank1_amount_cny": 5821859.72,
            },
            "candidate_published",
        )
        == 6548294.85
    )
    assert (
        _expected_summary_effective_amount_cny(
            {
                "max_price": {"value": 897390000, "currency": "CNY"},
                "candidate_rank1_amount_cny": 870826500,
            },
            "candidate_published",
        )
        == 897390000.0
    )
    assert (
        _expected_summary_effective_amount_cny(
            {"candidate_rank1_amount_cny": 5821859.72},
            "candidate_published",
        )
        == 5821859.72
    )
    assert (
        _expected_summary_effective_amount_cny(
            {
                "award_amount": {"value": "1200000.00", "currency": "CNY"},
                "budget": {"value": "1500000.00", "currency": "CNY"},
            },
            "awarded",
        )
        == 1200000.0
    )
    assert (
        _expected_summary_effective_amount_cny(
            {
                "budget": {"value": "2000000.00", "currency": "CNY"},
                "max_price": {"value": "1900000.00", "currency": "CNY"},
            },
            "announced",
        )
        == 2000000.0
    )
    # prefer_max_price for works when budget > max_price * 1.15
    assert (
        _expected_summary_effective_amount_cny(
            {
                "procurement_category": "works",
                "budget": {"value": "20000000", "currency": "CNY"},
                "max_price": {"value": "15000000", "currency": "CNY"},
            },
            "announced",
        )
        == 15000000.0
    )
    # sub-1000 noise budget suppressed
    assert (
        _expected_summary_effective_amount_cny(
            {"budget": {"value": "500", "currency": "CNY"}},
            "announced",
        )
        is None
    )


def test_inv10_notice_eligibility_skips_lot_items_but_checks_requirements():
    from miaoqia.runtime_data.invariant_gate import _iter_eligibility_texts, _notice_requirement_items
    from miaoqia.sdk.canon import is_non_eligibility_slot_text

    lots = [
        {
            "lot_key": "1",
            "items": [{"name": {"value": "中厚钢板"}}, {"name": {"value": "蝶阀"}}],
            "requirements": [{"text": {"value": "交安护栏"}}],
        }
    ]
    texts = _iter_eligibility_texts(_notice_requirement_items(lots))
    leaks = [t for t in texts if is_non_eligibility_slot_text(t)]
    assert leaks == ["交安护栏"]
    assert "中厚钢板" not in texts
    assert "蝶阀" not in texts


def test_find_project_stage_award_line_conflicts_refined_clauses(gate_dbs):
    from miaoqia.domain_intelligence.domain.award_lines import award_line_id_for
    from miaoqia.runtime_data.quality_common import find_project_stage_award_line_conflicts

    dom_db = db.Database(gate_dbs["dom"])
    try:
        now = datetime.now(timezone.utc)
        pp_intent = ids.new("pp")
        pp_stuck = ids.new("pp")
        pp_partial = ids.new("pp")
        with psycopg.connect(gate_dbs["dom"]) as dc:
            for pid, sk, stage, lots, al_rows in [
                (
                    pp_intent,
                    "sk_intent",
                    "intent",
                    [{"lot_key": "1", "status": "open"}],
                    [("award", "award", "1", 2)],
                ),
                (
                    pp_stuck,
                    "sk_stuck",
                    "announced",
                    [{"lot_key": "1", "status": "awarded"}],
                    [("award", "award", "1", 2)],
                ),
                (
                    pp_partial,
                    "sk_partial",
                    "announced",
                    [{"lot_key": "seg:1", "status": "awarded"}, {"lot_key": "seg:2", "status": "open"}],
                    [("award", "award", "seg:1", 2), ("tender", "tender", "seg:2", 0)],
                ),
            ]:
                doc = {"stage": stage, "title": {"value": "测试项目"}, "lots": lots}
                snp = ids.new("snp")
                exr = ids.new("exr")
                dc.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.procurement_project', 'shenzhen-ggzy', %s, 0, 1)",
                    (pid, sk),
                )
                dc.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.4.0', %s, %s, '[\"/stage\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (pid, json.dumps(doc), "sha256:" + "b" * 64, snp, exr, now, now),
                )
                for stg, nt, lk, srk in al_rows:
                    fid = ids.new("ntc")
                    cid = ids.new("pcl")
                    lid = award_line_id_for(fid, lk, 0, 0, 0)
                    dc.execute(
                        "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                        "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', %s, 0, 1)",
                        (fid, f"ntc_{sk}_{lk}_{nt}"),
                    )
                    dc.execute(
                        "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                        "VALUES (%s, %s, 'goods', '44', false, 1, %s)",
                        (cid, f"44|goods|{fid}", fid),
                    )
                    dc.execute(
                        "INSERT INTO dom_award_lines("
                        "line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id, "
                        "lot_key_norm, stage, stage_rank, is_stage_active, is_project_active, allocation_method, rights_tags, published_at, observed_at"
                        ") VALUES (%s, %s, 1, 'shenzhen-ggzy', %s, %s, %s, %s, %s, %s, true, true, 'unallocated', ARRAY['public:shenzhen-ggzy'], %s, %s)",
                        (lid, fid, nt, pid, cid, lk, stg, srk, now, now),
                    )
            dc.commit()
        with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
            hits = {r["project_id"] for r in find_project_stage_award_line_conflicts(conn, limit=50)}
        assert pp_intent in hits
        assert pp_stuck in hits
        assert pp_partial not in hits

        # Batch F [P0-1]: lots=[] with stage='announced' and active award/contract is ALWAYS a conflict even if tc_cnt > 0.
        pp_empty_lots = ids.new("pp")
        pp_empty_lots_with_tc = ids.new("pp")
        with psycopg.connect(gate_dbs["dom"]) as dc:
            for pid, sk, al_rows in [
                (pp_empty_lots, "sk_empty_no_tc", [("award", "award", "1", 2)]),
                (pp_empty_lots_with_tc, "sk_empty_with_tc", [("award", "award", "1", 2), ("tender", "tender", "2", 0)]),
            ]:
                doc = {"stage": "announced", "title": {"value": "空标段测试项目"}, "lots": []}
                dc.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.procurement_project', 'shenzhen-ggzy', %s, 0, 1)",
                    (pid, sk),
                )
                dc.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.4.0', %s, %s, '[\"/stage\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (pid, json.dumps(doc), "sha256:" + "c" * 64, ids.new("snp"), ids.new("exr"), now, now),
                )
                for stg, nt, lk, srk in al_rows:
                    fid = ids.new("ntc")
                    cid = ids.new("pcl")
                    lid = award_line_id_for(fid, lk, 0, 0, 0)
                    dc.execute(
                        "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                        "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', %s, 0, 1)",
                        (fid, f"ntc_{sk}_{lk}_{nt}"),
                    )
                    dc.execute(
                        "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                        "VALUES (%s, %s, 'goods', '44', false, 1, %s)",
                        (cid, f"44|goods|{fid}", fid),
                    )
                    dc.execute(
                        "INSERT INTO dom_award_lines("
                        "line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id, "
                        "lot_key_norm, stage, stage_rank, is_stage_active, is_project_active, allocation_method, rights_tags, published_at, observed_at"
                        ") VALUES (%s, %s, 1, 'shenzhen-ggzy', %s, %s, %s, %s, %s, %s, true, true, 'unallocated', ARRAY['public:shenzhen-ggzy'], %s, %s)",
                        (lid, fid, nt, pid, cid, lk, stg, srk, now, now),
                    )
            dc.commit()
        with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
            hits2 = {r["project_id"] for r in find_project_stage_award_line_conflicts(conn, limit=50)}
        assert pp_empty_lots in hits2
        assert pp_empty_lots_with_tc in hits2
    finally:
        dom_db.close()


def test_inv09_same_notice_award_conservation(gate_dbs):
    """Batch F [P0-2]: INV-09 must catch any active award notice whose summed effective_amount_cny exceeds notice_award * 1.05."""
    from miaoqia.runtime_data.invariant_gate import check_inv09_extreme_values

    dom_db = db.Database(gate_dbs["dom"], pool_size=2)
    try:
        now = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)
        bad_fid = ids.new("ntc")
        ok_fid = ids.new("ntc")
        with psycopg.connect(gate_dbs["dom"]) as dc:
            for fid, sk, aw_val, line_vals in [
                (bad_fid, "cons_bad", "800000", [("1", "800000", 0), ("2", "800000", 1)]),
                (ok_fid, "cons_ok", "800000", [("1", "800000", 0)]),
            ]:
                cid = ids.new("pcl")
                doc = {
                    "notice_type": "award",
                    "classification": "public",
                    "title": {"value": "守恒测试公告"},
                    "award_amount": {"value": aw_val, "currency": "CNY"},
                    "published_at": {"value": now.isoformat().replace("+00:00", "Z")},
                    "observed_at": now.isoformat().replace("+00:00", "Z"),
                    "recorded_at": now.isoformat().replace("+00:00", "Z"),
                }
                dc.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', %s, 0, 1)",
                    (fid, sk),
                )
                dc.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.4.0', %s, %s, '[\"/award_amount\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (fid, json.dumps(doc), "sha256:" + "d" * 64, ids.new("snp"), ids.new("exr"), now, now),
                )
                dc.execute(
                    "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                    "VALUES (%s, %s, 'goods', '44', false, 1, %s)",
                    (cid, f"44|goods|{fid}", fid),
                )
                for lk, val, br_i in line_vals:
                    lid = award_line_id_for(fid, lk, br_i, 0, 0)
                    dc.execute(
                        "INSERT INTO dom_award_lines("
                        "line_id, fact_id, fact_version, source_id, notice_type, cluster_id, "
                        "lot_key_norm, stage, stage_rank, is_stage_active, is_project_active, "
                        "effective_amount_cny, allocation_method, rights_tags, published_at, observed_at"
                        ") VALUES (%s, %s, 1, 'shenzhen-ggzy', 'award', %s, %s, 'award', 2, true, true, %s, 'lot_total', ARRAY['public:shenzhen-ggzy'], %s, %s)",
                        (lid, fid, cid, lk, val, now, now),
                    )
            dc.commit()

        class _NoOpGW(BaseHTTPRequestHandler):
            def do_POST(self):
                body = b'{"items": [], "total": 0}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                body = b'{}'
                self.send_response(404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _NoOpGW)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with reqctx.use(reqctx.service("test")):
                res = check_inv09_extreme_values(
                    dom_db,
                    excluded_sources=set(),
                    gateway_url=f"http://127.0.0.1:{srv.server_address[1]}",
                    bearer="test",
                )
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)
        assert res["status"] == "FAIL"
        bad_hits = [v for v in res["samples"]["violations"] if v["kind"] == "same_notice_award_conservation"]
        assert [v["fact_id"] for v in bad_hits] == [bad_fid]
    finally:
        dom_db.close()


def test_w41_inv06_direct_read_403_gate(tmp_path):
    """W4-1: INV-06 must probe direct-read gateway routes for forbidden sources and fail on any non-403 leak."""
    from miaoqia.runtime_data.invariant_gate import check_inv06_rights_access_and_watches

    pack_dir = tmp_path / "information_domains" / "procurement"
    pack_dir.mkdir(parents=True)
    (pack_dir / "sources.yaml").write_text(
        "sources:\n  - source_id: staged-src\n    admission: staged\n",
        encoding="utf-8",
    )

    class _FakeResult:
        def __init__(self, row):
            self._row = row

        def first(self):
            return self._row

        def all(self):
            return []

    class _FakeConn:
        def execute(self, stmt, params=None):
            s = str(stmt)
            if "FROM dom_proc_notices_current" in s:
                return _FakeResult(("ntc_01W41000000000000000000001", "pp_01W41000000000000000000001", "ev_01W41000000000000000000001"))
            return _FakeResult(None)

    class _FakeTx:
        def __enter__(self):
            return _FakeConn()

        def __exit__(self, *args):
            return False

    class _FakeDB:
        def tx(self):
            return _FakeTx()

    state = {"leak": False}

    class _GWHandler(BaseHTTPRequestHandler):
        def _send(self, code, payload):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if state["leak"] and self.path.startswith("/v1/notices/"):
                self._send(200, {"notice_id": "leaked"})
            else:
                self._send(403, {"code": "source_rights_denied"})

        def do_POST(self):
            if self.path == "/v1/evidence/resolve":
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length)
                self._send(200, {"items": [{"evidence_id": "ev_01W41000000000000000000001", "status": "forbidden", "reason_code": "source_rights_denied"}]})
            else:
                self._send(404, {})

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _GWHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        gw_url = f"http://127.0.0.1:{srv.server_address[1]}"
        res_ok = check_inv06_rights_access_and_watches(packs_dir=tmp_path, dom_db=_FakeDB(), gateway_url=gw_url, bearer="tok")
        assert res_ok["status"] == "PASS"
        assert res_ok["metrics"]["direct_read_probed_sources"] == 1
        assert res_ok["metrics"]["direct_read_403_leaks"] == 0

        state["leak"] = True
        res_bad = check_inv06_rights_access_and_watches(packs_dir=tmp_path, dom_db=_FakeDB(), gateway_url=gw_url, bearer="tok")
        assert res_bad["status"] == "FAIL"
        assert res_bad["metrics"]["direct_read_403_leaks"] == 1
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_w45b_reopened_or_terminated_winner_leaks_partial_multilot(gate_dbs):
    from miaoqia.runtime_data.quality_common import find_reopened_or_terminated_winner_leaks

    dom_db = db.Database(gate_dbs["dom"])
    try:
        now = datetime.now(timezone.utc)
        p_single = ids.new("pp")
        p_open_win = ids.new("pp")
        p_term = ids.new("pp")
        p_partial = ids.new("pp")
        with psycopg.connect(gate_dbs["dom"]) as dc:
            for pid, sk, stage, lots in [
                (p_single, "w45b_s", "announced", [{"lot_key": "1", "status": "awarded", "winners": [{"bidder": {"name_raw": "甲"}}]}]),
                (p_open_win, "w45b_o", "announced", [{"lot_key": "1", "status": "open", "winners": [{"bidder": {"name_raw": "甲"}}]}, {"lot_key": "2", "status": "open"}]),
                (p_term, "w45b_t", "awarded", [{"lot_key": "1", "status": "terminated", "award_amount": {"value": "100", "currency": "CNY"}}]),
                (p_partial, "w45b_p", "announced", [{"lot_key": "1", "status": "awarded", "winners": [{"bidder": {"name_raw": "甲"}}]}, {"lot_key": "2", "status": "open"}]),
            ]:
                doc = {"classification": "public", "stage": stage, "title": {"value": "测试"}, "lots": lots}
                dc.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.procurement_project', 'shenzhen-ggzy', %s, 0, 1)",
                    (pid, sk),
                )
                dc.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.4.0', %s, %s, '[\"/stage\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (pid, json.dumps(doc), "sha256:" + "d" * 64, ids.new("snp"), ids.new("exr"), now, now),
                )
            dc.commit()
        with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
            hits = {r["project_id"] for r in find_reopened_or_terminated_winner_leaks(conn, limit=50)}
        assert p_single in hits
        assert p_open_win in hits
        assert p_term in hits
        assert p_partial not in hits
    finally:
        dom_db.close()


def test_e1_pure_sql_conservation_laws_positive_and_negative(gate_dbs, tmp_path):
    """Pure-SQL LAW-01..13 pass on clean corpus and catch injected violations via --laws-only."""
    from miaoqia.kernel import reqctx
    from miaoqia.runtime_data.invariant_gate import check_conservation_laws, main as cli_main

    _seed_clean_corpus(gate_dbs)
    dom_db = db.Database(gate_dbs["dom"], pool_size=1)
    try:
        with reqctx.use(reqctx.service("test")):
            clean = check_conservation_laws(dom_db, excluded_sources={"staged-src"})
        assert [r["id"] for r in clean] == [f"LAW-{i:02d}" for i in range(1, 14)]
        assert all(r["status"] == "PASS" for r in clean), clean

        # Inject synthetic ::w: (LAW-03), cross-lot award+contract overlap (LAW-01),
        # umbrella + partial sub-contract (LAW-12), missing pro_rata on priced award (LAW-13),
        # candidate 2-fact duplicate on same lot (LAW-11), and boq:* phantom (LAW-10).
        now = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        cid = ids.new("pcl")
        f_aw = ids.new("ntc")
        f_ct = ids.new("ntc")
        f_c1 = ids.new("ntc")
        f_c2 = ids.new("ntc")
        with psycopg.connect(gate_dbs["dom"]) as c:
            c.execute(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, cluster_stage) "
                "VALUES (%s, %s, 'goods', '33', false, 4, 'contracted')",
                (cid, f"law-{cid}"),
            )
            for fid, sk, nt, lk, stg, sid, fl_v, pr_v in [
                (f_aw, "law_aw", "award", "1::w:bad", "award", "shenzhen-ggzy", 1000, 1000),
                (f_ct, "law_ct", "contract", "1", "contract", "shenzhen-ggzy", 400, 400),
                (f_c1, "law_c1", "candidate", "1", "candidate", "shenzhen-ggzy", None, None),
                (f_c2, "law_c2", "candidate", "1", "candidate", "ccgp-central", None, None),
            ]:
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                    (fid, sid, sk),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, '{}'::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                    (fid, "sha256:" + "a" * 64, ids.new("snp"), ids.new("exr"), json.dumps([f"public:{sid}"]), now, now),
                )
                c.execute(
                    "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, is_content_dup, confidence) "
                    "VALUES (%s, %s, %s, 1, 'title', false, 0.9)",
                    (cid, fid, sid),
                )
                is_proj_act = stg in ("award", "contract")
                c.execute(
                    "INSERT INTO dom_award_lines("
                    "line_id, fact_id, fact_version, source_id, notice_type, cluster_id, is_content_dup, "
                    "lot_key_norm, stage, stage_rank, is_stage_active, is_project_active, is_budget_active, "
                    "winner_name, full_lot_award_cny, pro_rata_amount_cny, effective_amount_cny, allocation_method, "
                    "published_at, observed_at, rights_tags"
                    ") VALUES (%s, %s, 1, %s, %s, %s, false, %s, %s, 2, true, %s, false, '甲公司', %s, %s, %s, 'lot_total', %s, %s, %s::text[])",
                    (f"awl_{ids.new('ntc')[4:]}", fid, sid, nt, cid, lk, stg, is_proj_act, fl_v, pr_v, fl_v, now, now, [f"public:{sid}"]),
                )
            # LAW-13 missing pro_rata_amount_cny when full_lot_award_cny > 0 and effective_amount_cny > 0
            c.execute(
                "INSERT INTO dom_award_lines("
                "line_id, fact_id, fact_version, source_id, notice_type, cluster_id, is_content_dup, "
                "lot_key_norm, stage, stage_rank, is_stage_active, is_project_active, is_budget_active, "
                "winner_name, full_lot_award_cny, pro_rata_amount_cny, effective_amount_cny, allocation_method, "
                "published_at, observed_at, rights_tags"
                ") VALUES (%s, %s, 1, 'shenzhen-ggzy', 'award', %s, false, '2', 'award', 2, true, true, false, '乙公司', 5000, NULL, 5000, 'lot_total', %s, %s, ARRAY['public:shenzhen-ggzy']::text[])",
                (f"awl_{ids.new('ntc')[4:]}", f_aw, cid, now, now),
            )
            # LAW-10 boq:* phantom row
            c.execute(
                "INSERT INTO dom_award_lines("
                "line_id, fact_id, fact_version, source_id, notice_type, cluster_id, is_content_dup, "
                "lot_key_norm, stage, stage_rank, is_stage_active, is_project_active, is_budget_active, "
                "allocation_method, published_at, observed_at, rights_tags"
                ") VALUES (%s, %s, 1, 'boq:bad', 'award', %s, false, '1', 'award', 2, false, false, false, 'unallocated', %s, %s, ARRAY[]::text[])",
                (f"awl_{ids.new('ntc')[4:]}", f_aw, cid, now, now),
            )
            c.commit()

        json_out = tmp_path / "laws.json"
        rc = cli_main([
            "--dom-dsn", gate_dbs["dom"],
            "--packs", str(PACKS_DIR),
            "--laws-only",
            "--json-out", str(json_out),
        ])
        assert rc == 1
        rep = json.loads(json_out.read_text(encoding="utf-8"))
        assert rep["verdict"] == "FAIL"
        failed = set(rep["failed_invariants"])
        assert {"LAW-03", "LAW-10", "LAW-11", "LAW-12", "LAW-13"} <= failed, failed
    finally:
        dom_db.close()




def test_law14_overlay_dom_parity_pass_and_fail(gate_dbs, tmp_path):
    dom_db = db.Database(gate_dbs["dom"])
    evd_db = db.Database(gate_dbs["evd"])
    try:
        now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        snp_ok = ids.new("snp")
        snp_drop = ids.new("snp")
        rev_ok = ids.new("exr")
        rev_rule = ids.new("exr")
        fid_ok = ids.new("ntc")
        fid_drop = ids.new("ntc")

        with psycopg.connect(gate_dbs["evd"]) as ec:
            h_ok = "sha256:" + "a" * 64
            h_dr = "sha256:" + "b" * 64
            for sid, skey, hv in ((snp_ok, "k_ok", h_ok), (snp_drop, "k_drop", h_dr)):
                ec.execute(
                    "INSERT INTO evd_snapshots (id, source_id, source_key, seq, normalized_hash, raw_sha256, artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at) "
                    "VALUES (%s, 'shenzhen-ggzy', %s, 1, %s, %s, 'a1', 'd1', 'text/html', 'doc.html@1.0.0', '[\"public:shenzhen-ggzy\"]'::jsonb, %s)",
                    (sid, skey, hv, hv, now),
                )
            ec.execute(
                "INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings) "
                "VALUES (%s, %s, 'proc.overlay-v3.abc123456789@3.0.0', 'INF-PROC', '1.0.0', '[]'::jsonb, 'ok', '[]'::jsonb)",
                (rev_ok, snp_ok),
            )
            ec.execute(
                "INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings) "
                "VALUES (%s, %s, 'proc.tender-notice@0.5.29', 'INF-PROC', '1.0.0', '[]'::jsonb, 'ok', '[]'::jsonb)",
                (rev_rule, snp_drop),
            )
            ovl_ok = {
                "full_notice_fact": {
                    "notice_type": "award",
                    "lots": [
                        {"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲科技有限公司"}, "awarded_items": [{"name": {"value": "彩超"}}]}]},
                        {"lot_key": "2", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "乙科技有限公司"}}, {"stage": "award", "is_winner": False, "bidder": {"name_raw": "未中标丙公司"}}]},
                    ],
                }
            }
            ovl_drop = {
                "full_notice_fact": {
                    "notice_type": "award",
                    "lots": [
                        {"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲科技有限公司"}, "awarded_items": [{"name": {"value": "呼吸机"}}]}]},
                        {"lot_key": "2", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "丁科技有限公司"}}]},
                    ],
                }
            }
            ec.execute(
                "INSERT INTO evd_enrichment_overlays (overlay_id, snapshot_id, base_rule_revision_id, pack_id, micro_schema_kind, prompt_ver, model, reasoning_effort, overlay_facts, evidence_refs, invariant_repairs, ambiguous_flags, input_tokens, output_tokens, reasoning_tokens, latency_ms, status) "
                "VALUES (%s, %s, %s, 'INF-PROC', 'full_notice_enrichment', 'full@3.0.0', 'gpt-6.1-terra', 'medium', %s::jsonb, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, 10, 10, 0, 10, 'active')",
                (ids.new("ovl"), snp_ok, rev_ok, json.dumps(ovl_ok, ensure_ascii=False)),
            )
            ec.execute(
                "INSERT INTO evd_snapshot_heads (snapshot_id, rule_revision_id, effective_revision_id, gap_class, ambiguous_flags) "
                "VALUES (%s, %s, %s, 'none', '[]'::jsonb)",
                (snp_ok, rev_ok, rev_ok),
            )
            ec.execute(
                "INSERT INTO evd_enrichment_overlays (overlay_id, snapshot_id, base_rule_revision_id, pack_id, micro_schema_kind, prompt_ver, model, reasoning_effort, overlay_facts, evidence_refs, invariant_repairs, ambiguous_flags, input_tokens, output_tokens, reasoning_tokens, latency_ms, status) "
                "VALUES (%s, %s, %s, 'INF-PROC', 'full_notice_enrichment', 'full@3.0.0', 'gpt-6.1-terra', 'medium', %s::jsonb, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, 10, 10, 0, 10, 'active')",
                (ids.new("ovl"), snp_drop, rev_rule, json.dumps(ovl_drop, ensure_ascii=False)),
            )
            ec.execute(
                "INSERT INTO evd_snapshot_heads (snapshot_id, rule_revision_id, effective_revision_id, gap_class, ambiguous_flags) "
                "VALUES (%s, %s, %s, 'none', '[]'::jsonb)",
                (snp_drop, rev_rule, rev_rule),
            )
            ec.commit()

        with psycopg.connect(gate_dbs["dom"]) as c:
            dom_ok = {
                "notice_type": "award",
                "lots": [
                    {"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲科技有限公司"}, "awarded_items": [{"name": {"value": "彩超"}}]}]},
                    {"lot_key": "2", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "乙科技有限公司"}}]},
                ],
            }
            dom_drop = {
                "notice_type": "award",
                "lots": [
                    {"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲科技有限公司"}}]},
                ],
            }
            for fid, skey, sid, rev, content in (
                (fid_ok, "k_ok", snp_ok, rev_ok, dom_ok),
                (fid_drop, "k_drop", snp_drop, rev_rule, dom_drop),
            ):
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'shenzhen-ggzy', %s, 0, 1)",
                    (fid, skey),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/lots\"]'::jsonb, '[\"public:shenzhen-ggzy\"]'::jsonb, %s, %s)",
                    (fid, json.dumps(content, ensure_ascii=False), "sha256:" + "c" * 64, sid, rev, now, now),
                )
            c.commit()

        json_out = tmp_path / "law14_fail.json"
        rc = cli_main([
            "--dom-dsn", gate_dbs["dom"],
            "--evd-dsn", gate_dbs["evd"],
            "--packs", str(PACKS_DIR),
            "--laws-only",
            "--json-out", str(json_out),
        ])
        assert rc == 1
        rep = json.loads(json_out.read_text(encoding="utf-8"))
        law14 = next(lw for lw in rep["conservation_laws"] if lw["id"] == "LAW-14")
        assert law14["status"] == "FAIL"
        assert law14["metrics"]["violations"] == 4
        assert law14["metrics"]["stale_overlay_head_count"] == 1
        assert law14["metrics"]["silent_multilot_drop_count"] == 1
        assert law14["metrics"]["silent_awarded_items_drop_count"] == 1
        assert law14["metrics"]["silent_award_winner_drop_count"] == 1
    finally:
        dom_db.close()
        evd_db.close()
