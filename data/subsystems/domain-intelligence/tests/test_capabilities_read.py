"""Tests for DomainCapabilitiesReader and /internal/v1/data/capabilities."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import text

from miaoqia.domain_intelligence.application.capabilities import DomainCapabilitiesReader
from miaoqia.domain_intelligence.application.read_transport import routes
from miaoqia.kernel import ids, reqctx
from test_facts import plane  # noqa: F401
from test_read_transport import Facts


class _StubRights:
    def __init__(self, payload=None, *, exc: Exception | None = None):
        self.payload = payload
        self.exc = exc
        self.calls: list[list[str]] = []

    def health(self, active_sources, *, deadline=None):
        self.calls.append(list(active_sources))
        if self.exc is not None:
            raise self.exc
        return dict(self.payload or {})


def _write_pack_catalog(tmp_path: Path) -> Path:
    proc = tmp_path / "information_domains" / "procurement"
    disc = proc / "discovery"
    disc.mkdir(parents=True)
    (proc / "sources.yaml").write_text(
        """
sources:
  - source_id: anhui-ggzy
    admission: active
  - source_id: zhejiang-gp
    admission: active
  - source_id: staged-portal
    admission: staged
""",
        encoding="utf-8",
    )
    (disc / "portals.yaml").write_text(
        """
portals:
  - portal_id: p1
    status: deferred_access_review
    probes:
      blocker_reason: login_required
  - portal_id: p2
    status: deferred_access_review
    probes:
      blocker_reason: captcha_gate
  - portal_id: p3
    status: decommissioned
""",
        encoding="utf-8",
    )
    return tmp_path


def test_capabilities_reader_real_pg_excludes_retracted_and_aggregates(plane, tmp_path):
    _, dom_db, _, _, _ = plane
    packs_dir = _write_pack_catalog(tmp_path)

    now = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    f_active = ids.new("ntc")
    f_retracted = ids.new("ntc")
    pp1 = ids.new("pp")

    ctx = reqctx.Context(reqctx.Principal("svc:data", "service"), "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", "cell-01", "interactive")
    with reqctx.use(ctx), dom_db.tx() as conn:
        for idx, fid in enumerate((f_active, f_retracted), start=1):
            conn.execute(
                text(
                    "INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version, created_at) "
                    "VALUES (:id, 'INF-PROC', 'procurement_notice', :src, :skey, :ord, 1, :ts)"
                ),
                {"id": fid, "src": "anhui-ggzy" if idx == 1 else "zhejiang-gp", "skey": f"k-{idx}", "ord": 1, "ts": now},
            )
            conn.execute(
                text(
                    "INSERT INTO dom_fact_versions "
                    "(fact_id, version, content, value_hash, snapshot_ref, revision_ref, schema_version, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (:id, 1, '{}'::jsonb, :vhash, :snp, :rev, '1', '[\"title\"]'::jsonb, '[\"public:anhui-ggzy\"]'::jsonb, :ts, :ts)"
                ),
                {"id": fid, "vhash": f"sha256:{str(idx) * 64}", "snp": ids.new("snp"), "rev": ids.new("exr"), "ts": now},
            )
        conn.execute(
            text(
                """
                INSERT INTO dom_proc_notices_current (
                    fact_id, current_version, source_id, notice_type, trading_system, method,
                    procurement_category, title, project_code, project_id, buyer_name, winner_names,
                    categories, region_code, budget_cny, award_amount_cny, published_at, bid_submission_at,
                    observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated, brands
                ) VALUES
                (
                    :fa, 1, 'anhui-ggzy', 'award', 'government_procurement', 'open_tender',
                    'goods', 'Active Notice', 'PRJ-001', :pp, 'Buyer A', ARRAY['Winner A'],
                    ARRAY['medical_equipment'], '340100', 1000.00, 900.00, :pub1, :sub1,
                    :obs1, :obs1, :obs1, 'notice_body', false, ARRAY['迈瑞']
                ),
                (
                    :fr, 1, 'zhejiang-gp', 'tender', 'construction_bidding', 'open_tender',
                    'works', 'Retracted Notice', 'PRJ-002', NULL, 'Buyer B', '{}',
                    '{}', '330100', 2000.00, NULL, :pub2, NULL,
                    :obs2, :obs2, :obs2, 'notice_body', false, '{}'
                )
                """
            ),
            {
                "fa": f_active,
                "fr": f_retracted,
                "pp": pp1,
                "pub1": now - timedelta(days=2),
                "sub1": now + timedelta(days=5),
                "obs1": datetime.now(timezone.utc) - timedelta(days=1),
                "pub2": now - timedelta(days=30),
                "obs2": now - timedelta(days=30),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO dom_fact_retractions (fact_id, fact_version, snapshot_ref, revision_ref, reason_code, retracted_at)
                VALUES (:fr, 1, :snp, :rev, 'manual_retraction', :ts)
                """
            ),
            {"fr": f_retracted, "snp": ids.new("snp"), "rev": ids.new("exr"), "ts": now},
        )
        conn.execute(
            text(
                """
                INSERT INTO dom_award_lines (
                    line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id,
                    stage, stage_rank, allocation_method, published_at, observed_at
                ) VALUES
                (:l1, :fa, 1, 'anhui-ggzy', 'award', :pp, 'pcl_01JAAAAAAAAAAAAAAAAAAAAAAA',
                 'award', 2, 'consortium_pro_rata', :ts, :ts),
                (:l2, :fr, 1, 'zhejiang-gp', 'tender', NULL, 'pcl_01JAAAAAAAAAAAAAAAAAAAAAAB',
                 'tender', 0, 'budget_estimate', :ts, :ts)
                """
            ),
            {"l1": "awl_01JAAAAAAAAAAAAAAAAAAAAAAA", "l2": "awl_01JAAAAAAAAAAAAAAAAAAAAAAB", "fa": f_active, "fr": f_retracted, "pp": pp1, "ts": now},
        )

    rights = _StubRights(
        {
            "fetch_succeeded_7d": 2,
            "currently_healthy": 1,
            "degraded": 1,
            "unavailable": 0,
            "revoked": 0,
            "health_status": "ok",
        }
    )
    reader = DomainCapabilitiesReader(dom_db, rights=rights, packs_dir=packs_dir, ttl_seconds=45.0)
    with reqctx.use(ctx):
        out = reader.read()

    assert out["sources"]["configured_active"] == 2
    assert out["sources"]["staged"] == 1
    assert out["sources"]["deferred_access_review"] == 2
    assert out["sources"]["decommissioned"] == 1
    assert out["sources"]["deferred_blocker_reasons"] == {"captcha_gate": 1, "login_required": 1}
    assert out["sources"]["fetch_succeeded_7d"] == 2
    assert out["sources"]["notices_produced_7d"] == 1
    assert out["sources"]["currently_healthy"] == 1
    assert out["sources"]["health_status"] == "ok"
    assert rights.calls == [["anhui-ggzy", "zhejiang-gp"]]

    cov = out["coverage"]
    assert cov["total_notices"] == 1
    assert cov["total_projects"] == 1
    assert cov["fill_rates"]["buyer_name"] == 1.0
    assert cov["fill_rates"]["brands"] == 1.0
    assert [t["track"] for t in cov["by_track"]] == ["government_procurement"]
    assert [p["province_code"] for p in cov["by_province"]] == ["340000"]
    # Retracted award line must be excluded from allocation_method_mix
    assert cov["allocation_method_mix"] == {"consortium_pro_rata": 1}

    # Degraded rights backend must still return domain stats transparently with health_status="unavailable"
    with reqctx.use(ctx):
        degraded = DomainCapabilitiesReader(
            dom_db,
            rights=_StubRights(exc=RuntimeError("acq down")),
            packs_dir=packs_dir,
            ttl_seconds=45.0,
        ).read()
    assert degraded["sources"]["health_status"] == "unavailable"
    assert degraded["coverage"]["total_notices"] == 1


def test_read_transport_get_capabilities_route():
    stub_payload = {
        "generated_at": "2026-12-17T00:00:00Z",
        "sources": {
            "configured_active": 3,
            "staged": 1,
            "deferred_access_review": 0,
            "decommissioned": 0,
            "fetch_succeeded_7d": 3,
            "notices_produced_7d": 2,
            "currently_healthy": 3,
            "degraded": 0,
            "unavailable": 0,
            "revoked": 0,
            "health_status": "ok",
        },
        "coverage": {
            "total_notices": 10,
            "total_projects": 8,
            "by_track": [],
            "by_province": [],
            "fill_rates": {"buyer_name": 0.9},
        },
    }

    class _StubCaps:
        def read(self, *, deadline=None):
            return dict(stub_payload)

    class _Rights:
        def resolve(self, *args, **kwargs):
            return {"allowed": True, "display": "full_text", "redistribution": False, "reason_code": "", "receipt": "rcpt_1"}

        def confirm(self, *args, **kwargs):
            return {"allowed": True}

    route_map = routes(
        Facts(),
        _Rights(),
        admit=lambda *a, **k: None,
        evidence_groups=lambda *a, **k: [],
        capabilities=_StubCaps(),
    )
    result = route_map["/internal/v1/data/capabilities"]
    op, handler = result
    assert op == "data.get_capabilities"
    res = handler({}, None)
    assert res.payload["sources"]["configured_active"] == 3
    assert res.payload["coverage"]["total_notices"] == 10


def test_capabilities_reader_two_tier_cache_refreshes_health_without_dom_sql(plane, tmp_path):
    _, dom_db, _, _, _ = plane
    packs_dir = _write_pack_catalog(tmp_path)

    class _CountingHealthRights:
        def __init__(self):
            self.calls = 0

        def health(self, active_sources, *, deadline=None):
            self.calls += 1
            return {
                "fetch_succeeded_7d": 2,
                "currently_healthy": self.calls,
                "degraded": 0,
                "unavailable": 0,
                "revoked": 0,
                "health_status": "ok",
            }

    rights = _CountingHealthRights()
    reader = DomainCapabilitiesReader(
        dom_db, rights=rights, packs_dir=packs_dir, ttl_seconds=45.0, coverage_ttl_seconds=300.0
    )
    sql_calls = 0
    orig_read_coverage = reader._read_coverage

    def _counting_coverage(*, deadline=None):
        nonlocal sql_calls
        sql_calls += 1
        return orig_read_coverage(deadline=deadline)

    reader._read_coverage = _counting_coverage

    ctx = reqctx.Context(reqctx.Principal("svc:data", "service"), "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", "cell-01", "interactive")
    with reqctx.use(ctx):
        first = reader.read()
        assert first["sources"]["currently_healthy"] == 1
        assert rights.calls == 1
        assert sql_calls == 1

        # Expire only health tier while keeping 300s coverage cache fresh.
        with reader._lock:
            reader._health_expires = 0.0
            reader._cache_expires = 0.0

        second = reader.read()
        assert second["sources"]["currently_healthy"] == 2
        assert rights.calls == 2
        assert sql_calls == 1
        assert second["coverage"] == first["coverage"]
