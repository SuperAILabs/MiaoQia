"""Tests for Wave W3-C (collapsed_project_notice_count dedup, terminal notice_refs, capabilities)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import text

from miaoqia.domain_intelligence.application.capabilities import DomainCapabilitiesReader
from miaoqia.domain_intelligence.application.queries import Queries
from miaoqia.domain_intelligence.domain.notice_projection import collapsed_project_notice_count
from miaoqia.kernel import db, ids, reqctx

DOM_MIGRATIONS = str(
    Path(__file__).resolve().parents[1] / "src/miaoqia/domain_intelligence/migrations"
)


def test_w3c_collapsed_project_notice_count_dedups_member_ids():
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    members = [
        {"id": "ntc_01A", "notice_type": "tender", "title": "某医院CT采购项目", "published_at": t0},
        {"id": "ntc_01A", "notice_type": "tender", "title": "完全不同的重复ID标题", "published_at": t0},
        {"id": "ntc_01B", "notice_type": "award", "title": "某医院CT采购结果公告", "published_at": t0},
    ]
    assert collapsed_project_notice_count(members) == 2


def test_w3c_filter_eligible_project_links_keeps_terminal_notice_refs():
    n_id = ids.new("ntc")
    p_id = ids.new("pp")
    m_id = ids.new("ntc")
    notices = [{"id": n_id, "version": 1, "rights_tags": ["public:ccgp"]}]
    rows = [
        (
            n_id,
            p_id,
            {
                "classification": "public",
                "rights_tags": ["public:ccgp"],
                "stage": "awarded",
                "notice_refs": [{"id": m_id, "version": 1}],
            },
        )
    ]
    eligible, member_refs = Queries._filter_eligible_project_links(notices, rows)
    assert n_id in eligible
    assert (m_id, 1) in member_refs


class _StubRights:
    def health(self, active_ids, *, deadline=None):
        return {
            "fetch_succeeded_7d": 48,
            "currently_healthy": 48,
            "degraded": 2,
            "unavailable": 0,
            "revoked": 0,
            "health_status": "ok",
            "degraded_reasons": {"slow_origin": 2, "zero_ignored": 0},
        }


def test_w3c_capabilities_read_health_preserves_dict_degraded_reasons():
    reader = DomainCapabilitiesReader(dom_db=None, rights=_StubRights(), packs_dir=None)
    health, approved = reader._read_health(["ccgp", "zfcg"])
    assert health["degraded_reasons"] == {"slow_origin": 2}
    assert approved == ()


def test_w3c_capabilities_category_count_distinct_fact_id(pg_factory):
    dsns = pg_factory()
    db.migrate(dsns["owner"], DOM_MIGRATIONS)
    dom_db = db.Database(dsns["owner"])
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    fid = ids.new("ntc")
    with reqctx.use(reqctx.Context(reqctx.Principal("dom", "service"), "system", "cell", "batch")), dom_db.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version, created_at)
                VALUES (:fid, 'INF-PROC', 'tendering.notice', 'ccgp', :sk, 0, 1, :t0)
            """),
            {"fid": fid, "sk": f"w3c-{fid}", "t0": t0},
        )
        conn.execute(
            text("""
                INSERT INTO dom_fact_versions (
                    fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref,
                    changed_fields, rights_tags, observed_at, recorded_at, derivation_key
                ) VALUES (
                    :fid, 1, '{}'::jsonb, 'sha256:' || repeat('0', 64), '0.1.0', :snp, :rev,
                    '["title"]'::jsonb, '["public:ccgp"]'::jsonb, :t0, :t0, 'base'
                )
            """),
            {"fid": fid, "snp": ids.new("snp"), "rev": ids.new("exr"), "t0": t0},
        )
        conn.execute(
            text("""
                INSERT INTO dom_proc_notices_current (
                    fact_id, current_version, source_id, notice_type, title,
                    categories, published_at, published_at_source, published_at_estimated,
                    first_observed_at, observed_at, recorded_at
                ) VALUES (
                    :fid, 1, 'ccgp', 'award', 'Dup cat test',
                    ARRAY['medical_equipment', 'medical_equipment']::text[],
                    :t0, 'notice_body', false, :t0, :t0, :t0
                )
            """),
            {"fid": fid, "t0": t0},
        )
    reader = DomainCapabilitiesReader(dom_db=dom_db, rights=None, packs_dir=None)
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        cov, _ = reader._read_coverage(("ccgp",))
    cat_map = {r["category"]: r for r in cov["by_category"]}
    assert cat_map["medical_equipment"]["notice_count"] == 1
    assert cat_map["medical_equipment"]["result_notice_count"] == 1
    dom_db.close()
