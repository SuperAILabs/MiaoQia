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
    f_revived = ids.new("ntc")
    f_retracted = ids.new("ntc")
    f_revoked = ids.new("ntc")
    f_staged = ids.new("ntc")
    pp1 = ids.new("pp")
    pp2 = ids.new("pp")
    pp_revoked = ids.new("pp")

    ctx = reqctx.Context(reqctx.Principal("svc:data", "service"), "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", "cell-01", "interactive")
    with reqctx.use(ctx), dom_db.tx() as conn:
        for idx, (fid, src, cur_ver) in enumerate(
            (
                (f_active, "anhui-ggzy", 1),
                (f_revived, "anhui-ggzy", 2),
                (f_retracted, "zhejiang-gp", 1),
                (f_revoked, "zhejiang-gp", 1),
                (f_staged, "staged-portal", 1),
            ),
            start=1,
        ):
            conn.execute(
                text(
                    "INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version, created_at) "
                    "VALUES (:id, 'INF-PROC', 'procurement_notice', :src, :skey, :ord, :ver, :ts)"
                ),
                {"id": fid, "src": src, "skey": f"k-{idx}", "ord": 1, "ver": cur_ver, "ts": now},
            )
            for ver in range(1, cur_ver + 1):
                conn.execute(
                    text(
                        "INSERT INTO dom_fact_versions "
                        "(fact_id, version, content, value_hash, snapshot_ref, revision_ref, schema_version, changed_fields, rights_tags, observed_at, recorded_at) "
                        "VALUES (:id, :ver, '{}'::jsonb, :vhash, :snp, :rev, '1', '[\"title\"]'::jsonb, :rtags, :ts, :ts)"
                    ),
                    {
                        "id": fid,
                        "ver": ver,
                        "vhash": f"sha256:{str((idx * 10 + ver) % 10) * 64}",
                        "snp": ids.new("snp"),
                        "rev": ids.new("exr"),
                        "rtags": f'["public:{src}"]',
                        "ts": now,
                    },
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
                    'goods', 'Active Notice', 'PRJ-001', :pp1, 'Buyer A', ARRAY['Winner A'],
                    ARRAY['medical_equipment'], '340100', 1000.00, 900.00, :pub1, :sub1,
                    :obs1, :obs1, :obs1, 'notice_body', false, ARRAY['迈瑞']
                ),
                (
                    :fv, 2, 'anhui-ggzy', 'tender', 'government_procurement', 'open_tender',
                    'goods', 'Revived Notice', 'PRJ-002', :pp2, 'Buyer V', '{}',
                    ARRAY['medical_equipment'], '340100', 500.00, NULL, :pub_revived, NULL,
                    :obs_old, :obs_old, :obs_old, 'notice_body', false, '{}'
                ),
                (
                    :fr, 1, 'zhejiang-gp', 'tender', 'construction_bidding', 'open_tender',
                    'works', 'Retracted Notice', 'PRJ-003', NULL, 'Buyer B', '{}',
                    '{}', '330100', 2000.00, NULL, :pub2, NULL,
                    :obs2, :obs2, :obs2, 'notice_body', false, '{}'
                ),
                (
                    :fk, 1, 'zhejiang-gp', 'award', 'construction_bidding', 'open_tender',
                    'works', 'Revoked Notice', 'PRJ-004', :pp_rev, 'Buyer R', ARRAY['Winner R'],
                    ARRAY['it_software'], '330100', 3000.00, 2900.00, :pub1, NULL,
                    :obs1, :obs1, :obs1, 'notice_body', false, '{}'
                ),
                (
                    :fs, 1, 'staged-portal', 'award', 'construction_bidding', 'open_tender',
                    'works', 'Staged Notice', 'PRJ-005', NULL, 'Buyer S', ARRAY['Winner S'],
                    ARRAY['it_software'], '310000', 4000.00, 3900.00, :pub1, NULL,
                    :obs1, :obs1, :obs1, 'notice_body', false, '{}'
                )
                """
            ),
            {
                "fa": f_active,
                "fv": f_revived,
                "fr": f_retracted,
                "fk": f_revoked,
                "fs": f_staged,
                "pp1": pp1,
                "pp2": pp2,
                "pp_rev": pp_revoked,
                "pub1": now - timedelta(days=2),
                "pub_revived": now - timedelta(days=10),
                "sub1": now + timedelta(days=5),
                "obs1": datetime.now(timezone.utc) - timedelta(days=1),
                "obs_old": now - timedelta(days=20),
                "pub2": now - timedelta(days=30),
                "obs2": now - timedelta(days=30),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO dom_fact_retractions (fact_id, fact_version, snapshot_ref, revision_ref, reason_code, retracted_at)
                VALUES
                (:fr, 1, :snp1, :rev1, 'manual_retraction', :ts),
                (:fv, 1, :snp2, :rev2, 'superseded_retraction', :ts)
                """
            ),
            {
                "fr": f_retracted,
                "fv": f_revived,
                "snp1": ids.new("snp"),
                "rev1": ids.new("exr"),
                "snp2": ids.new("snp"),
                "rev2": ids.new("exr"),
                "ts": now,
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO dom_award_lines (
                    line_id, fact_id, fact_version, source_id, notice_type, project_id, cluster_id,
                    stage, stage_rank, allocation_method, published_at, observed_at
                ) VALUES
                (:l1, :fa, 1, 'anhui-ggzy', 'award', :pp1, 'pcl_01JAAAAAAAAAAAAAAAAAAAAAAA',
                 'award', 2, 'consortium_pro_rata', :ts, :ts),
                (:l2, :fr, 1, 'zhejiang-gp', 'tender', NULL, 'pcl_01JAAAAAAAAAAAAAAAAAAAAAAB',
                 'tender', 0, 'budget_estimate', :ts, :ts),
                (:l3, :fk, 1, 'zhejiang-gp', 'award', :pp_rev, 'pcl_01JAAAAAAAAAAAAAAAAAAAAAAC',
                 'award', 2, 'explicit_line_price', :ts, :ts),
                (:l4, :fs, 1, 'staged-portal', 'award', NULL, 'pcl_01JAAAAAAAAAAAAAAAAAAAAAAD',
                 'award', 2, 'explicit_line_price', :ts, :ts)
                """
            ),
            {
                "l1": "awl_01JAAAAAAAAAAAAAAAAAAAAAAA",
                "l2": "awl_01JAAAAAAAAAAAAAAAAAAAAAAB",
                "l3": "awl_01JAAAAAAAAAAAAAAAAAAAAAAC",
                "l4": "awl_01JAAAAAAAAAAAAAAAAAAAAAAD",
                "fa": f_active,
                "fr": f_retracted,
                "fk": f_revoked,
                "fs": f_staged,
                "pp1": pp1,
                "pp_rev": pp_revoked,
                "ts": now,
            },
        )

    rights = _StubRights(
        {
            "fetch_succeeded_7d": 1,
            "currently_healthy": 1,
            "degraded": 0,
            "unavailable": 0,
            "revoked": 1,
            "health_status": "ok",
            "approved_source_ids": ["anhui-ggzy"],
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
    assert out["sources"]["fetch_succeeded_7d"] == 1
    assert out["sources"]["notices_produced_7d"] == 1
    assert out["sources"]["currently_healthy"] == 1
    assert out["sources"]["revoked"] == 1
    assert out["sources"]["health_status"] == "ok"
    assert rights.calls == [["anhui-ggzy", "zhejiang-gp"]]

    cov = out["coverage"]
    # zhejiang-gp is revoked and staged-portal is staged; f_revived (v2 > retracted v1) stays included.
    assert cov["total_notices"] == 2
    assert cov["total_projects"] == 2
    assert cov["fill_rates"]["buyer_name"] == 1.0
    assert cov["fill_rates"]["brands"] == 0.5
    assert [t["track"] for t in cov["by_track"]] == ["government_procurement"]
    assert [p["province_code"] for p in cov["by_province"]] == ["340000"]
    assert len(cov["by_category"]) == 1
    assert cov["by_category"][0]["category"] == "medical_equipment"
    assert cov["by_category"][0]["notice_count"] == 2
    assert cov["by_category"][0]["result_notice_count"] == 1
    assert cov["by_category"][0]["dense_window_start"].startswith("2026-12-15")
    # Retracted, revoked, and staged award lines must all be excluded from allocation_method_mix
    assert cov["allocation_method_mix"] == {"consortium_pro_rata": 1}

    # Degraded or malformed rights backend fails closed (revoked sources must never leak).
    with reqctx.use(ctx):
        degraded = DomainCapabilitiesReader(
            dom_db,
            rights=_StubRights(exc=RuntimeError("acq down")),
            packs_dir=packs_dir,
            ttl_seconds=45.0,
        ).read()
    assert degraded["sources"]["health_status"] == "unavailable"
    assert degraded["coverage"]["total_notices"] == 0
    assert degraded["coverage"]["total_projects"] == 0
    assert degraded["coverage"]["allocation_method_mix"] == {}

    class _MissingApprovedRights:
        def health(self, active_ids, *, deadline=None):
            return {"fetch_succeeded_7d": len(active_ids), "health_status": "ok"}

    with reqctx.use(ctx):
        missing_approved = DomainCapabilitiesReader(
            dom_db,
            rights=_MissingApprovedRights(),
            packs_dir=packs_dir,
            ttl_seconds=45.0,
        ).read()
    assert missing_approved["coverage"]["total_notices"] == 0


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

    def _counting_coverage(approved_ids, *, deadline=None):
        nonlocal sql_calls
        sql_calls += 1
        return orig_read_coverage(approved_ids, deadline=deadline)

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


def test_capabilities_reader_invalidates_coverage_cache_on_dynamic_revocation(plane, tmp_path):
    _, dom_db, _, _, _ = plane
    packs_dir = _write_pack_catalog(tmp_path)

    class _DynamicRevokeRights:
        def __init__(self):
            self.approved = ["anhui-ggzy", "zhejiang-gp"]

        def health(self, active_sources, *, deadline=None):
            return {
                "fetch_succeeded_7d": len(self.approved),
                "currently_healthy": len(self.approved),
                "degraded": 0,
                "unavailable": 0,
                "revoked": 2 - len(self.approved),
                "health_status": "ok",
                "approved_source_ids": list(self.approved),
            }

    rights = _DynamicRevokeRights()
    reader = DomainCapabilitiesReader(
        dom_db, rights=rights, packs_dir=packs_dir, ttl_seconds=45.0, coverage_ttl_seconds=300.0
    )
    sql_calls = 0
    orig_read_coverage = reader._read_coverage

    def _counting_coverage(approved_ids, *, deadline=None):
        nonlocal sql_calls
        sql_calls += 1
        return orig_read_coverage(approved_ids, deadline=deadline)

    reader._read_coverage = _counting_coverage

    ctx = reqctx.Context(reqctx.Principal("svc:data", "service"), "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", "cell-01", "interactive")
    with reqctx.use(ctx):
        reader.read()
        assert sql_calls == 1

        # Same approved_ids on health refresh -> coverage cache stays warm
        with reader._lock:
            reader._health_expires = 0.0
            reader._cache_expires = 0.0
        reader.read()
        assert sql_calls == 1

        # Revoking one source alters approved_source_ids -> coverage must refresh before 300s TTL expires
        rights.approved = ["anhui-ggzy"]
        with reader._lock:
            reader._health_expires = 0.0
            reader._cache_expires = 0.0
        after_revoke = reader.read()
        assert sql_calls == 2
        assert after_revoke["sources"]["revoked"] == 1


def test_capabilities_reader_dynamic_health_status_and_placeholder_region_exclusion(plane, tmp_path):
    from datetime import datetime, timezone
    from sqlalchemy import text

    _, dom_db, _, _, _ = plane
    packs_dir = _write_pack_catalog(tmp_path)
    ctx = reqctx.Context(reqctx.Principal("svc:data", "service"), "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", "cell-01", "interactive")

    # Seed valid + placeholder ('000000', '100000') region notices directly via owner-like test helper.
    with reqctx.use(ctx), dom_db.tx() as conn:
        t0 = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
        for idx, reg in enumerate(("330100", "000000", "100000")):
            fid = ids.new("ntc")
            conn.execute(
                text("""
                    INSERT INTO dom_facts (
                        id, info_domain, object_type, source_id, source_key,
                        ordinal, current_version, created_at
                    ) VALUES (
                        :fid, 'INF-PROC', 'tendering.notice', 'anhui-ggzy', :sk,
                        0, 1, :t0
                    )
                """),
                {"fid": fid, "sk": f"anhui-ggzy:r30-reg-{idx}", "t0": t0},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_versions (
                        fact_id, version, content, value_hash, schema_version,
                        snapshot_ref, revision_ref, changed_fields, rights_tags,
                        observed_at, recorded_at, derivation_key
                    ) VALUES (
                        :fid, 1, '{}'::jsonb, 'sha256:' || repeat('0', 64), '0.1.0',
                        :snp, :rev, '["title"]'::jsonb, '["public:anhui-ggzy"]'::jsonb,
                        :t0, :t0, 'base'
                    )
                """),
                {"fid": fid, "snp": ids.new("snp"), "rev": ids.new("exr"), "t0": t0},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_proc_notices_current (
                        fact_id, current_version, source_id, notice_type, title,
                        region_code, categories, published_at, observed_at, recorded_at,
                        first_observed_at, published_at_source, published_at_estimated, buyer_name
                    ) VALUES (
                        :fid, 1, 'anhui-ggzy', 'tender', '测试公告',
                        :reg, ARRAY['medical_equipment']::text[], :t0, :t0, :t0,
                        :t0, 'notice_body', false, '测试采购人'
                    )
                """),
                {"fid": fid, "reg": reg, "t0": t0},
            )

    class _FixedHealthRights:
        def __init__(self, healthy, degraded, unavailable):
            self.payload = {
                "fetch_succeeded_7d": healthy,
                "currently_healthy": healthy,
                "degraded": degraded,
                "unavailable": unavailable,
                "revoked": 0,
                "health_status": "ok",
                "approved_source_ids": ["anhui-ggzy"],
            }

        def health(self, active_sources, *, deadline=None):
            return dict(self.payload)

    with reqctx.use(ctx):
        out_unavail = DomainCapabilitiesReader(dom_db, rights=_FixedHealthRights(0, 0, 5), packs_dir=packs_dir).read()
        out_deg = DomainCapabilitiesReader(dom_db, rights=_FixedHealthRights(3, 0, 22), packs_dir=packs_dir).read()
        out_ok = DomainCapabilitiesReader(dom_db, rights=_FixedHealthRights(25, 1, 1), packs_dir=packs_dir).read()

    assert out_unavail["sources"]["health_status"] == "unavailable"
    assert out_deg["sources"]["health_status"] == "degraded"
    assert out_ok["sources"]["health_status"] == "ok"
    provinces = [p["province_code"] for p in out_ok["coverage"]["by_province"]]
    assert "330000" in provinces
    assert "000000" not in provinces
    assert "100000" not in provinces


def test_capabilities_unavailable_uses_short_retry_ttl(plane, tmp_path):
    _, dom_db, _, _, _ = plane
    packs_dir = _write_pack_catalog(tmp_path)
    ctx = reqctx.Context(reqctx.Principal("svc:data", "service"), "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", "cell-01", "interactive")

    class _FlakyRights:
        def __init__(self):
            self.calls = 0

        def health(self, active_sources, *, deadline=None):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient acq blip")
            return {
                "fetch_succeeded_7d": len(active_sources),
                "currently_healthy": len(active_sources),
                "degraded": 0,
                "unavailable": 0,
                "revoked": 0,
                "health_status": "ok",
                "approved_source_ids": list(active_sources),
            }

    reader = DomainCapabilitiesReader(dom_db, rights=_FlakyRights(), packs_dir=packs_dir, ttl_seconds=45.0, coverage_ttl_seconds=300.0)
    with reqctx.use(ctx):
        out = reader.read()
    assert out["sources"]["health_status"] == "unavailable"
    assert out["coverage"]["total_notices"] == 0
    # Must NOT cache unavailable/empty response for 45s or 300s.
    import time
    assert reader._health_expires - time.monotonic() <= 5.5
    assert reader._coverage_expires - time.monotonic() <= 5.5
    assert reader._cache_expires - time.monotonic() <= 5.5

