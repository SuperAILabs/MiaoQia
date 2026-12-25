from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from miaoqia.acquisition.api import SourceInput
from miaoqia.domain_intelligence.api import FactRead, Page
from miaoqia.domain_intelligence.application.read_transport import ReadAuthorization, admitted_display, routes
from miaoqia.kernel import reqctx
from miaoqia.kernel.internal_http import Problem
from test_facts import plane  # noqa: F401


GROUP = SourceInput("fixture", ("public:fixture",))
INPUTS = [GROUP.dto()]


class Facts:
    def __init__(self):
        self.calls = []

    def prepare_read(self, select, *, deadline):
        return select(self), INPUTS

    def prepare_facts_batch_bundle(self, items, *, deadline=None):
        loaded = [({"id": fid, "version": ver}, INPUTS) for fid, ver in items if ver == 2]
        return loaded, set(), set(), {}

    def resolve_facts_batch_extras(
        self,
        items,
        *,
        approved_sources=frozenset(),
        need_project_links=True,
        need_clusters=True,
        deadline=None,
    ):
        return {}, {}

    def get_fact(self, fact_id, basis, *, version=None, deadline=None):
        self.calls.append(("get", fact_id, basis, version))
        return FactRead(basis, {"id": fact_id, "version": version or 2})

    def get_fact_history(self, fact_id, basis, *, after=0, limit=50, deadline=None):
        self.calls.append(("history", fact_id, basis, after, limit))
        return Page(basis, ({"version": 1},), "next")

    def query_facts(self, info_domain, object_type, basis, *, after="", limit=50, deadline=None):
        self.calls.append(("query", info_domain, object_type, basis, after, limit))
        return Page(basis, ({"fact_id": "ntc_1"},), None)

    def bid_result_units(self, fact_id, basis, *, version=None, deadline=None):
        self.calls.append(("bid", fact_id, basis, version))
        return Page(basis, ({"key": "lot-1"},), None)

    def fact_units(self, fact_id, basis, *, version=None, deadline=None):
        self.calls.append(("fact_units", fact_id, basis, version))
        return Page(basis, ({"key": "lot-1"},), None)

    def org_summary_meta_from_award_lines(self, org_ids, *, allowed_sources, uscc=None, owner_brands=(), org_name=None, recorded_cutoff=None, deadline=None):
        return {"has_rows": False, "latest_recorded_at": None, "uscc_evidence_ref": None, "channel_source_latest": {}}

    def org_later_count_from_award_lines(self, org_ids, *, section, allowed_sources, recorded_cutoff, deadline=None):
        return 0

    def org_won_history_lines(self, org_ids, *, allowed_sources, limit=200, recorded_cutoff=None, deadline=None):
        return []

    def org_procured_history_lines(self, org_ids, *, allowed_sources, limit=200, recorded_cutoff=None, deadline=None):
        return []

    def org_supplied_brands_from_award_lines(self, org_ids, *, owner_brands, org_name=None, allowed_sources, recorded_cutoff=None, deadline=None):
        return {"direct_rows": [], "channel_rows": []}

    def org_statistics_from_award_lines(self, org_ids, *, allowed_sources, recorded_cutoff=None, deadline=None):
        return {
            "distinct_notice_count": 0,
            "award_count": 0,
            "buyer_count": 0,
            "candidate_count": 0,
            "supplier_count": 0,
            "total_award_cny": 0.0,
            "solo_award_cny": 0.0,
            "consortium_award_cny": 0.0,
            "consortium_award_pro_rata_cny": 0.0,
            "consortium_attribution_mode": "full_contract_value",
            "total_budget_cny": 0.0,
            "roles_breakdown": {},
            "top_regions": [],
            "top_categories": [],
        }

    def org_award_and_buyer_counts_batch(self, org_id_groups, *, allowed_sources, deadline=None):
        return {cid: (0, 0) for cid in org_id_groups}

    def org_award_and_buyer_counts_by_sources(self, org_id_groups, *, allowed_sources_by_cid, deadline=None):
        out = {}
        by_src = {}
        for cid, oids in org_id_groups.items():
            by_src.setdefault(allowed_sources_by_cid[cid], {})[cid] = oids
        for srcs, grp in by_src.items():
            out.update(self.org_award_and_buyer_counts_batch(grp, allowed_sources=srcs, deadline=deadline))
        return out

    def project_links_batch(self, items, *, approved_sources=None, deadline=None):
        return {}

    def notice_temporal_for_fact(self, fact, *, deadline=None):
        return None

    def project_link_sources_batch(self, items, *, deadline=None):
        return set()

    def related_project_candidates(self, fact, basis, *, deadline=None):
        return []

    def prepare_facts_batch_with_preloaded(self, items, *, current_only=False, deadline=None):
        loaded, bundle_sibs, bundle_pls, bundled_temps = self.prepare_facts_batch_bundle(items, deadline=deadline)
        return loaded, bundle_sibs, bundle_pls, bundled_temps, None

    def evidence_context(self, source_id, source_key, *, deadline=None):
        return None

    def brand_matches_summary(self, terms, *, limit=5, deadline=None):
        return []

    def search_award_items_candidate_sources(self, **kwargs):
        return {"source-1"}

    def search_award_items(self, **kwargs):
        return {
            "total_quotes": 0,
            "comparable_quotes": 0,
            "distinct_project_count": 0,
            "matched_source_count": 0,
            "quote_source_breakdown": {},
            "unit_distribution": {},
            "date_bounds": {},
            "region_bounds": [],
            "price_groups": [],
            "items": [],
            "has_more": False,
        }


class Evidence:
    def resolve(self, evidence_ref, *, deadline=None):
        return type("Evidence", (), {"id": evidence_ref, "display_level": "full_text",
            "snapshot_ref": "s1", "source_id": GROUP.source_id, "source_key": "k",
            "observed_at": datetime(2026, 1, 1, tzinfo=timezone.utc), "locator": {"block": 0}, "snippet": "text", "context": "text",
            "derivation": None})()


def _routes():
    facts, evidence, finals = Facts(), Evidence(), []

    def admit(operation, inputs, deadline):
        finals.append(("admit", operation, inputs))
        if operation == "data.resolve_evidence":
            _recording_auth([]).prepare(operation, inputs, deadline)
        return lambda remaining: finals.append(("confirm", operation, remaining))

    return routes(facts, evidence, admit=admit, evidence_groups=lambda ref, deadline: INPUTS), facts, finals


def test_all_five_routes_prepare_and_finalize():
    handlers, facts, finals = _routes()
    basis = {"view": "current", "recorded_cutoff": None}
    requests = [
        ("/internal/v1/data/get-fact", {"fact_id": "ntc_1", "basis": basis, "version": 1}),
        ("/internal/v1/data/get-facts-batch", {"basis": basis, "items": [{"fact_id": "ntc_1", "version": 1}]}),
        ("/internal/v1/data/fact-history", {"fact_id": "ntc_1", "basis": basis, "after": 0, "limit": 10}),
        ("/internal/v1/data/query-facts", {"info_domain": "procurement", "object_type": "notice", "basis": basis, "after": "cursor", "limit": 10}),
        ("/internal/v1/data/bid-result-units", {"fact_id": "ntc_1", "basis": basis, "version": None}),
        ("/internal/v1/data/fact-units", {"fact_id": "ntc_1", "basis": basis, "version": None}),
        ("/internal/v1/data/resolve-evidence", {"evidence_ref": "ev_1"}),
        ("/internal/v1/data/search-award-items", {"brand": "迈瑞"}),
    ]
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        for path, body in requests:
            op, fn = handlers[path]
            response = fn(body, 10.0)
            assert response.payload is not None
            response.before_send(9.0)
            assert any(v == ("admit", op, []) or v[0] == "admit" for v in finals)
            assert finals[-1][0] == "confirm"
    expected_ops = [op for _, (op, _) in handlers.items()]
    seen_ops = []
    for kind, op, _ in finals:
        if kind == "admit" and op not in seen_ops:
            seen_ops.append(op)
    assert seen_ops == expected_ops


def test_get_facts_batch_validation_and_multi_source_admission():
    handlers, _, finals = _routes()
    basis = {"view": "current", "recorded_cutoff": None}
    fn = handlers["/internal/v1/data/get-facts-batch"][1]
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        # Fake head always has version=2 when called without explicit version; request version=2 to verify match.
        resp = fn({"basis": basis, "items": [{"fact_id": "ntc_1", "version": 2}, {"fact_id": "ntc_2", "version": 2}]}, 10.0)
        assert [item["id"] for item in resp.payload["items"]] == ["ntc_1", "ntc_2"]
        resp.before_send(9.0)
        assert finals[-2][:2] == ("admit", "data.get_facts_batch")
        assert finals[-1][:2] == ("confirm", "data.get_facts_batch")

        # Fallback head check must omit stale versions (head returns version=2 while requested version=1).
        stale_resp = fn({"basis": basis, "items": [{"fact_id": "ntc_3", "version": 1}]}, 10.0)
        assert stale_resp.payload["items"] == []
        stale_resp.before_send(9.0)

        for bad in (
            {"basis": {"view": "known_at", "recorded_cutoff": "2026-01-01T00:00:00Z"}, "items": [{"fact_id": "ntc_1", "version": 1}]},
            {"basis": basis, "items": []},
            {"basis": basis, "items": [{"fact_id": "ntc_1", "version": 1}, {"fact_id": "ntc_1", "version": 2}]},
            {"basis": basis, "items": [{"fact_id": f"ntc_{i}", "version": 1} for i in range(65)]},
        ):
            with pytest.raises((ValueError, TypeError)):
                fn(bad, 10.0)


def test_query_facts_accepts_empty_cursor_for_first_page():
    handlers, facts, _ = _routes()
    basis = {"view": "current", "recorded_cutoff": None}
    body = {"info_domain": "INF-PROC", "object_type": "tendering.notice", "basis": basis, "after": "", "limit": 100}
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        handlers["/internal/v1/data/query-facts"][1](body, 10.0)
        for missing in ("info_domain", "object_type"):
            with pytest.raises(ValueError):
                handlers["/internal/v1/data/query-facts"][1](dict(body, **{missing: ""}), 10.0)
    assert facts.calls[-1][4] == ""


@pytest.mark.parametrize("body", [
    {"fact_id": "ntc_1", "basis": {"view": "current", "recorded_cutoff": None}, "version": 1, "extra": 1},
    {"fact_id": "bad_1", "basis": {"view": "current", "recorded_cutoff": None}, "version": 1},
    {"fact_id": "ntc_1", "basis": {"view": "current", "recorded_cutoff": "2026-01-01T00:00:00Z"}, "version": 1},
])
def test_route_dtos_are_closed_and_basis_is_strict(body):
    handlers, _, _ = _routes()
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        with pytest.raises((ValueError, TypeError)):
            handlers["/internal/v1/data/get-fact"][1](body, 10.0)


def test_read_authorization_requires_active_user_and_confirms_same_request():
    calls = []
    class Identity:
        def resolve(self, *, deadline): calls.append(("identity", deadline))
    class Rights:
        def resolve(self, request, *, deadline): calls.append(("resolve", request, deadline)); return {"allowed": True, "display": "full_text", "receipt": "r"}
        def status(self, *, deadline): calls.append(("status", deadline))
        def confirm(self, request, *, deadline): calls.append(("confirm", request, deadline)); return {"allowed": True, "display": "full_text"}
    auth = ReadAuthorization(Rights(), Identity())
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        confirm = auth.prepare("data.get_fact", INPUTS, 10.0)
        confirm(9.0)
    assert ("confirm", {"operation": "fact_read", "inputs": INPUTS, "receipt": "r"}, 9.0) in calls
    assert sum(1 for c in calls if c[0] == "identity") == 2
    assert sum(1 for c in calls if c[0] == "status") == 2
    assert sum(1 for c in calls if c[0] == "resolve") == 1
    assert sum(1 for c in calls if c[0] == "confirm") == 1
    with reqctx.use(reqctx.Context(reqctx.Principal("svc", "service"), "tenant", "cell", "interactive")):
        with pytest.raises(PermissionError):
            auth.prepare("data.get_fact", [], 10.0)


def test_known_at_basis_requires_timezone_and_preserves_cutoff():
    handlers, facts, _ = _routes()
    cutoff = "2026-01-01T00:00:00Z"
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        handlers["/internal/v1/data/get-fact"][1]({"fact_id": "ntc_1", "basis": {"view": "known_at", "recorded_cutoff": cutoff}, "version": None}, 10.0)
    assert facts.calls[-1][2].recorded_cutoff == datetime(2026, 1, 1, tzinfo=timezone.utc)


def _recording_auth(calls):
    class Identity:
        def resolve(self, *, deadline): calls.append(("identity", deadline))
    class Rights:
        def resolve(self, request, *, deadline): calls.append(("resolve", request, deadline)); return {"allowed": True, "display": "full_text", "receipt": "r"}
        def status(self, *, deadline): calls.append(("status", deadline))
        def confirm(self, request, *, deadline): calls.append(("confirm", request, deadline)); return {"allowed": True, "display": "full_text"}
    return ReadAuthorization(Rights(), Identity())


@pytest.mark.parametrize("purpose, principal", [("monitoring", "svc:detection"), ("simulation", "svc:learning")])
def test_read_authorization_service_purpose_skips_identity_but_confirms_rights(purpose, principal):
    calls = []
    auth = _recording_auth(calls)
    with reqctx.use(reqctx.Context(reqctx.Principal(principal, "service"), "tenant", "cell", purpose)):
        confirm = auth.prepare("data.bid_result_units", INPUTS, 10.0)
        confirm(9.0)
        auth.prepare("data.bid_result_units", [], 10.0)(9.0)
    assert not any(c[0] == "identity" for c in calls)
    assert ("confirm", {"operation": "fact_read", "inputs": INPUTS, "receipt": "r"}, 9.0) in calls


@pytest.mark.parametrize("context", [
    reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "monitoring"),
    reqctx.Context(reqctx.Principal("svc:learning", "service"), "tenant", "cell", "interactive"),
    reqctx.Context(reqctx.Principal("svc:detection", "service_account"), "tenant", "cell", "monitoring"),
    reqctx.Context(reqctx.Principal("detection", "service"), "tenant", "cell", "monitoring"),
    reqctx.Context(reqctx.Principal("svc:detection", "service"), "", "", "monitoring"),
    reqctx.Context(reqctx.Principal("svc:detection", "service"), "tenant", "cell", "research"),
])
def test_read_authorization_rejects_principal_purpose_mismatch_before_any_call(context):
    calls = []
    auth = _recording_auth(calls)
    with reqctx.use(context):
        with pytest.raises(PermissionError):
            auth.prepare("data.bid_result_units", INPUTS, 10.0)
    assert calls == []


def test_read_authorization_maps_routes_to_closed_rights_operations():
    calls = []
    auth = _recording_auth(calls)
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        auth.prepare("data.resolve_evidence", INPUTS, 10.0)
        with pytest.raises(ValueError):
            auth.prepare("data.unknown", INPUTS, 10.0)
    assert [c[1]["operation"] for c in calls if c[0] == "resolve"] == ["evidence_resolve"]


def test_admitted_display_is_exact_and_fails_closed():
    import contextvars

    auth = _recording_auth([])
    user = reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")

    def admitted():
        with reqctx.use(user):
            auth.prepare("data.resolve_evidence", INPUTS, 10.0)
        assert admitted_display((GROUP,), "interactive") == "full_text"
        assert admitted_display((), "interactive") == "none"
        assert admitted_display((SourceInput("other", GROUP.tags),), "interactive") == "none"

    contextvars.Context().run(admitted)
    assert contextvars.Context().run(admitted_display, (GROUP,), "interactive") == "none"


def test_missing_display_rejects_an_allowed_evidence_decision(monkeypatch):
    import contextvars

    auth = _recording_auth([])
    monkeypatch.setattr(auth.rights, "resolve", lambda *args, **kw: {"allowed": True, "receipt": "r"})
    user = reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")

    def verify():
        with reqctx.use(user), pytest.raises(Problem) as rejected:
            auth.prepare("data.resolve_evidence", INPUTS, 10.0)
        assert rejected.value.status == 503
        assert admitted_display((GROUP,), "interactive") == "none"

    contextvars.Context().run(verify)


def test_get_facts_batch_attaches_optional_project_links():
    class BatchFacts(Facts):
        def resolve_facts_batch_extras(
            self,
            items,
            *,
            approved_sources=frozenset(),
            need_project_links=True,
            need_clusters=True,
            deadline=None,
        ):
            links = {
                f["id"]: {"project_id": "pp_00000000000000000000000001", "stage": "awarded", "notice_count": 3}
                for f in items
                if f["id"].startswith("ntc_")
            }
            return links, {}

    facts, evidence = BatchFacts(), Evidence()
    admit = lambda op, inputs, deadline: (lambda remaining: None)
    handlers = routes(facts, evidence, admit=admit, evidence_groups=lambda ref, deadline: INPUTS)
    _, fn = handlers["/internal/v1/data/get-facts-batch"]
    basis = {"view": "current", "recorded_cutoff": None}
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        res = fn({"basis": basis, "items": [{"fact_id": "ntc_00000000000000000000000001", "version": 2}]}, 10.0)
    assert res.payload["project_links"] == {
        "ntc_00000000000000000000000001": {"project_id": "pp_00000000000000000000000001", "stage": "awarded", "notice_count": 3},
    }


def test_resolve_evidence_attaches_context_metadata():
    class FactsWithEvidence(Facts):
        def evidence_context(self, source_id, source_key, *, deadline=None):
            assert source_id == GROUP.source_id and source_key == "https://example.invalid/n1"
            return {
                "object_id": "pp_00000000000000000000000001",
                "notice_id": "ntc_00000000000000000000000001",
                "region_code": "420100",
                "source_title": "武汉市政工程招标公告",
            }

    class UrlEvidence(Evidence):
        def resolve(self, evidence_ref, *, deadline=None):
            ev = super().resolve(evidence_ref, deadline=deadline)
            ev.source_key = "https://example.invalid/n1"
            return ev

    def admit(operation, inputs, deadline):
        _recording_auth([]).prepare(operation, inputs, deadline)
        return lambda remaining: None
    handlers = routes(FactsWithEvidence(), UrlEvidence(), admit=admit, evidence_groups=lambda ref, deadline: INPUTS)
    _, fn = handlers["/internal/v1/data/resolve-evidence"]
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        res = fn({"evidence_ref": "ev_00000000000000000000000001"}, 10.0)
    ev = res.payload["evidence"]
    assert ev["object_id"] == "pp_00000000000000000000000001"
    assert ev["notice_id"] == "ntc_00000000000000000000000001"
    assert ev["region_code"] == "420100"
    assert ev["source_title"] == "武汉市政工程招标公告"
    assert ev["source_url"] == "https://example.invalid/n1"


def test_w45b_resolve_evidence_emits_record_key_and_value_only_on_full_text():
    from miaoqia.evidence.api import ResolvedEvidence

    now = datetime(2026, 12, 23, 2, 0, tzinfo=timezone.utc)

    class FactsMinimal(Facts):
        def evidence_context(self, source_id, source_key, *, deadline=None):
            return {}

    class RichEvidence:
        def __init__(self, level: str):
            self.level = level

        def resolve(self, evidence_ref, *, deadline=None):
            return ResolvedEvidence(
                id=evidence_ref,
                display_level=self.level,
                snapshot_ref="snp_00000000000000000000000001",
                source_id="fixture",
                source_key="https://example.invalid/n1",
                observed_at=now,
                locator={"block": 1, "char_start": 7, "char_end": 15},
                snippet="1800000元",
                context="预算金额：1800000元" if self.level == "full_text" else None,
                source_url="https://example.invalid/n1",
                record_key="预算金额",
                record_value="1800000元" if self.level == "full_text" else None,
            )

    def _admit_level(lvl: str):
        class _Id:
            def resolve(self, *, deadline):
                return None

        class _Rights:
            def resolve(self, request, *, deadline):
                return {"allowed": True, "display": lvl, "receipt": "r"}

            def status(self, *, deadline):
                return None

            def confirm(self, request, *, deadline):
                return {"allowed": True, "display": lvl}

        def _admit(operation, inputs, deadline):
            ReadAuthorization(_Rights(), _Id()).prepare(operation, inputs, deadline)
            return lambda remaining: None

        return _admit

    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        h_full = routes(FactsMinimal(), RichEvidence("full_text"), admit=_admit_level("full_text"), evidence_groups=lambda ref, deadline: INPUTS)
        _, fn_full = h_full["/internal/v1/data/resolve-evidence"]
        ev_full = fn_full({"evidence_ref": "ev_00000000000000000000000001"}, 10.0).payload["evidence"]
        assert ev_full["record_key"] == "预算金额"
        assert ev_full["record_value"] == "1800000元"

        h_ex = routes(FactsMinimal(), RichEvidence("excerpt"), admit=_admit_level("excerpt"), evidence_groups=lambda ref, deadline: INPUTS)
        _, fn_ex = h_ex["/internal/v1/data/resolve-evidence"]
        ev_ex = fn_ex({"evidence_ref": "ev_00000000000000000000000001"}, 10.0).payload["evidence"]
        assert ev_ex["record_key"] == "预算金额"
        assert "record_value" not in ev_ex


def test_get_fact_and_batch_attach_notice_temporals():
    class TemporalFacts(Facts):
        def notice_temporal_for_fact(self, fact, *, deadline=None):
            return {
                "published_at": "2026-11-17T16:00:00Z",
                "published_at_source": "portal_list",
                "published_at_estimated": False,
                "first_observed_at": "2026-11-18T08:00:00Z",
            }

        def prepare_facts_batch_bundle(self, items, *, deadline=None):
            loaded = [({"id": fid, "version": ver}, INPUTS) for fid, ver in items]
            temporals = {
                f["id"]: {
                    "published_at": "2026-11-17T16:00:00Z",
                    "published_at_source": "portal_list",
                    "published_at_estimated": False,
                    "first_observed_at": "2026-11-18T08:00:00Z",
                }
                for f, _ in loaded
                if f["id"].startswith("ntc_")
            }
            return loaded, set(), set(), temporals

    facts, evidence = TemporalFacts(), Evidence()
    admit = lambda op, inputs, deadline: (lambda remaining: None)
    handlers = routes(facts, evidence, admit=admit, evidence_groups=lambda ref, deadline: INPUTS)
    basis = {"view": "current", "recorded_cutoff": None}
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        single_res = handlers["/internal/v1/data/get-fact"][1](
            {"fact_id": "ntc_00000000000000000000000001", "basis": basis, "version": None}, 10.0,
        )
        batch_res = handlers["/internal/v1/data/get-facts-batch"][1](
            {"basis": basis, "items": [{"fact_id": "ntc_00000000000000000000000001", "version": 2}]}, 10.0,
        )
    expected = {
        "published_at": "2026-11-17T16:00:00Z",
        "published_at_source": "portal_list",
        "published_at_estimated": False,
        "first_observed_at": "2026-11-18T08:00:00Z",
    }
    assert single_res.payload["notice_temporal"] == expected
    assert batch_res.payload["notice_temporals"] == {"ntc_00000000000000000000000001": expected}


def test_get_facts_batch_approved_sources_validation():
    handlers, _, _ = _routes()
    basis = {"view": "current", "recorded_cutoff": None}
    fn = handlers["/internal/v1/data/get-facts-batch"][1]
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        ok_resp = fn(
            {
                "basis": basis,
                "items": [{"fact_id": "ntc_1", "version": 2}],
                "approved_sources": ["synthetic-fixture"],
            },
            10.0,
        )
        assert len(ok_resp.payload["items"]) == 1
        ok_resp.before_send(9.0)

        for bad in (
            {"basis": basis, "items": [{"fact_id": "ntc_1", "version": 2}], "approved_sources": "not-a-list"},
            {"basis": basis, "items": [{"fact_id": "ntc_1", "version": 2}], "approved_sources": ["Invalid Source!"]},
            {"basis": basis, "items": [{"fact_id": "ntc_1", "version": 2}], "approved_sources": ["synthetic-fixture"] * 257},
            {"basis": basis, "items": [{"fact_id": "ntc_1", "version": 2}], "unknown_key": 1},
        ):
            with pytest.raises(ValueError):
                fn(bad, 10.0)


@dataclass(frozen=True)
class _FakeOrgProfile:
    profile_key: str
    identity_basis: str
    display_name: str
    name_norm: str
    uscc: str | None
    source_coverage: str
    mention_count: int
    award_count: int
    buyer_count: int
    first_seen_at: datetime
    last_seen_at: datetime
    linked_org_id: str | None
    public_org_id: str

    @property
    def canonical_org_id(self) -> str:
        return self.linked_org_id or self.public_org_id


@dataclass(frozen=True)
class _FakeOrgMention:
    fact_id: str
    fact_version: int
    source_id: str
    role: str
    name_raw: str
    name_norm: str
    uscc: str | None
    evidence_ref: str
    field_path: str
    observed_at: datetime
    recorded_at: datetime
    source_coverage: str = "public_procurement_notice"


class _FakeOrgProfiles:
    def __init__(self, profiles, sources_by_key, mentions_by_key, aliases_by_key=None):
        self._profiles = list(profiles)
        self._sources = dict(sources_by_key)
        self._mentions = dict(mentions_by_key)
        self._aliases = dict(aliases_by_key or {})

    def get_profile_by_id(self, org_id, *, deadline=None):
        for p in self._profiles:
            if p.linked_org_id == org_id or p.public_org_id == org_id:
                return p
        return None

    def profile_sources(self, profile, *, deadline=None):
        return set(self._sources.get(profile.profile_key, set()))

    def profile_mentions(self, profile, *, allowed_sources, roles=None, recorded_cutoff=None, limit=200, deadline=None):
        ms = [m for m in self._mentions.get(profile.profile_key, []) if m.source_id in allowed_sources]
        if roles:
            ms = [m for m in ms if m.role in roles]
        later = 0
        if recorded_cutoff is not None:
            later = len({m.fact_id for m in ms if m.recorded_at > recorded_cutoff})
            ms = [m for m in ms if m.recorded_at <= recorded_cutoff]
        return ms[:limit], later

    def org_aliases(self, profile, *, deadline=None):
        return list(self._aliases.get(profile.profile_key, []))

    def role_fact_ids(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
        return {
            m.fact_id
            for m in self._mentions.get(profile.profile_key, [])
            if m.role == role and m.source_id in allowed_sources
        }

    def lookup_profiles(self, *, query=None, name=None, uscc=None, limit=20, deadline=None):
        out = []
        for p in self._profiles:
            if uscc and p.uscc != uscc:
                continue
            q = (name or query or "").strip()
            if q and not uscc and q not in p.display_name and q not in self._aliases.get(p.profile_key, []):
                continue
            out.append((p, set(self._sources.get(p.profile_key, set()))))
        return out[:limit]

    def get_profile_with_sibling(self, org_id, *, deadline=None):
        profile = self.get_profile_by_id(org_id, deadline=deadline)
        if profile is None:
            return None, None, set(), set()
        return profile, None, self.profile_sources(profile, deadline=deadline), set()

    def lookup_profiles_with_siblings(self, *, query=None, name=None, uscc=None, limit=20, deadline=None):
        return self.lookup_profiles(query=query, name=name, uscc=uscc, limit=limit, deadline=deadline), {}

    def count_role_facts(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
        return len(self.role_fact_ids(profile, role=role, allowed_sources=allowed_sources, include_name_only=include_name_only, deadline=deadline))

    def profiles_roles_batch(self, profiles, *, allowed_sources, deadline=None):
        out = {}
        for p in profiles:
            roles = set()
            for r in ("buyer", "winner", "agency", "manufacturer", "candidate", "supplier", "project_owner", "consortium_member"):
                if self.role_fact_ids(p, role=r, allowed_sources=allowed_sources, deadline=deadline):
                    roles.add(r)
            out[p.profile_key] = roles
        return out


class _OrgFacts(Facts):
    """Test stub implementing the B2 dom_award_lines query contract over in-memory org mentions + fact_meta."""

    def __init__(self, fact_meta, org_profiles=None):
        super().__init__()
        self._fact_meta = dict(fact_meta)
        self._org_profiles = org_profiles

    @staticmethod
    def _parse_lot_br(field_path: str) -> tuple[int | None, int | None]:
        parts = [p for p in str(field_path or "").split("/") if p]
        if len(parts) >= 4 and parts[0] == "lots" and parts[2] == "bid_results":
            try:
                return int(parts[1]), int(parts[3])
            except ValueError:
                return None, None
        return None, None

    @staticmethod
    def _parse_pub_dt(val) -> datetime | None:
        if isinstance(val, datetime):
            return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
        if isinstance(val, str) and val:
            try:
                return datetime.fromisoformat(val.replace("Z", "+00:00"))
            except ValueError:
                return None
        return None

    def _matched_mentions(self, org_ids, *, allowed_sources, recorded_cutoff=None):
        oid_set = {o for o in org_ids if isinstance(o, str) and o}
        if not oid_set or not allowed_sources or self._org_profiles is None:
            return []
        matched_keys = set()
        for p in self._org_profiles._profiles:
            if p.linked_org_id in oid_set or p.public_org_id in oid_set:
                matched_keys.add(p.profile_key)
        rows = []
        seen_slot = set()
        later = 0
        for pk in matched_keys:
            for m in self._org_profiles._mentions.get(pk, []):
                if m.source_id not in allowed_sources:
                    continue
                meta = self._fact_meta.get(m.fact_id)
                if meta is None or meta.get("source_id") not in allowed_sources:
                    continue
                rec_at = meta.get("recorded_at") or m.recorded_at
                if recorded_cutoff is not None and rec_at > recorded_cutoff:
                    later += 1
                    continue
                slot = (m.fact_id, m.role, m.field_path)
                if slot in seen_slot:
                    continue
                seen_slot.add(slot)
                rows.append((m, meta, rec_at))
        return rows

    def _effective_role_and_meta(self, m, dto: dict) -> tuple[str, dict | None, int | None, int | None]:
        lot_idx, br_idx = self._parse_lot_br(m.field_path)
        br_map = dto.get("_bid_results_meta") or {}
        br_meta = br_map.get(f"{lot_idx}:{br_idx}") if lot_idx is not None and br_idx is not None else None
        role = m.role
        if isinstance(br_meta, dict):
            if br_meta.get("stage") == "candidate" or br_meta.get("is_winner") is False:
                role = "candidate"
        return role, br_meta if isinstance(br_meta, dict) else None, lot_idx, br_idx

    def _won_clusters(self, org_ids, *, allowed_sources, recorded_cutoff=None):
        matched = self._matched_mentions(org_ids, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff)
        by_fact: dict[str, dict] = {}
        for m, meta, rec_at in matched:
            dto = meta.get("dto") or {}
            role, br_meta, lot_idx, _ = self._effective_role_and_meta(m, dto)
            if role not in ("winner", "consortium_member", "supplier"):
                continue
            nt = dto.get("notice_type") or ("contract" if role == "supplier" else "award")
            if nt not in ("award", "contract", "single_source"):
                continue
            rec = by_fact.get(m.fact_id)
            if rec is None:
                rec = {
                    "fact_id": m.fact_id,
                    "fact_version": m.fact_version,
                    "source_id": m.source_id,
                    "role": role,
                    "notice_type": nt,
                    "dto": dto,
                    "evidence_ref": m.evidence_ref,
                    "observed_at": m.observed_at,
                    "recorded_at": rec_at,
                    "published_at": self._parse_pub_dt(dto.get("published_at")) or m.observed_at,
                    "lots": {},
                    "is_consortium": False,
                    "is_cons_lead": False,
                    "cons_member_count": 0,
                }
                by_fact[m.fact_id] = rec
            if br_meta is not None:
                if br_meta.get("is_consortium"):
                    rec["is_consortium"] = True
                    if role == "winner":
                        rec["is_cons_lead"] = True
                    rec["cons_member_count"] = max(rec["cons_member_count"], int(br_meta.get("consortium_member_count") or 0))
                l_key = lot_idx if lot_idx is not None else len(rec["lots"])
                if l_key not in rec["lots"]:
                    p_val = br_meta.get("price_cny")
                    if p_val is None:
                        p_val = br_meta.get("lot_award_cny")
                    rec["lots"][l_key] = float(p_val) if p_val is not None else None
            elif role == "consortium_member":
                rec["is_consortium"] = True
            if role == "winner" and br_meta is None and rec["role"] == "consortium_member":
                rec["role"] = "winner"

        # Compute per-notice won amount
        for rec in by_fact.values():
            dto = rec["dto"]
            lot_vals = [v for v in rec["lots"].values() if v is not None]
            if rec["lots"] and lot_vals:
                amt = sum(lot_vals)
            else:
                raw_amt = dto.get("award_amount_cny")
                if raw_amt is None:
                    raw_amt = dto.get("effective_amount_cny")
                if raw_amt is None:
                    raw_amt = dto.get("_contract_amount_cny")
                amt = float(raw_amt) if raw_amt is not None else None
            rec["award_amount_cny"] = amt
            rec["ckey"] = dto.get("procurement_project_id") or dto.get("cluster_id") or rec["fact_id"]
            if dto.get("region") and dto.get("_core_title"):
                rec["soft_key"] = (dto.get("region"), dto.get("_core_title"))
            else:
                rec["soft_key"] = None

        # Cluster + procurement_project_id + standalone soft-key dedup (mirrors dom_award_lines / read_transport contract)
        def _rank(r):
            dto = r["dto"]
            return (
                1 if r["award_amount_cny"] is not None else 0,
                1 if not dto.get("is_content_dup") else 0,
                -(int(dto.get("source_tier") or 5)),
                int(dto.get("completeness_score") or 0),
                1 if r["notice_type"] == "award" else 0,
                r["published_at"].timestamp(),
                r["fact_id"],
            )

        best_by_ckey: dict[str, dict] = {}
        for r in by_fact.values():
            prev = best_by_ckey.get(r["ckey"])
            if prev is None or _rank(r) > _rank(prev):
                best_by_ckey[r["ckey"]] = r

        deduped = list(best_by_ckey.values())
        best_by_soft: dict[tuple, dict] = {}
        final_rows: list[dict] = []
        for r in deduped:
            sk = r["soft_key"]
            if sk is None:
                final_rows.append(r)
                continue
            prev = best_by_soft.get(sk)
            if prev is None:
                best_by_soft[sk] = r
            else:
                a1 = prev["award_amount_cny"] or 0.0
                a2 = r["award_amount_cny"] or 0.0
                if max(a1, a2) == 0.0 or abs(a1 - a2) / max(a1, a2) <= 0.01:
                    if _rank(r) > _rank(prev):
                        best_by_soft[sk] = r
                else:
                    final_rows.append(r)
        final_rows.extend(best_by_soft.values())
        final_rows.sort(key=lambda r: (r["published_at"], r["observed_at"], r["fact_id"]), reverse=True)
        return final_rows

    def org_summary_meta_from_award_lines(self, org_ids, *, allowed_sources, uscc=None, owner_brands=(), org_name=None, recorded_cutoff=None, deadline=None):
        matched = self._matched_mentions(org_ids, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff)
        if not matched:
            return {"has_rows": False, "latest_recorded_at": None, "uscc_evidence_ref": None, "channel_source_latest": {}}
        clean_uscc = uscc.strip().upper() if isinstance(uscc, str) and uscc.strip() else None
        latest_rec = max(rec_at for _, _, rec_at in matched)
        uscc_ev = None
        if clean_uscc:
            for _, meta, _ in matched:
                ev_map = (meta.get("dto") or {}).get("_uscc_evidence_refs") or {}
                if isinstance(ev_map.get(clean_uscc), str):
                    uscc_ev = ev_map[clean_uscc]
                    break
        return {"has_rows": True, "latest_recorded_at": latest_rec, "uscc_evidence_ref": uscc_ev, "channel_source_latest": {}}

    def org_later_count_from_award_lines(self, org_ids, *, section, allowed_sources, recorded_cutoff, deadline=None):
        oid_set = {o for o in org_ids if isinstance(o, str) and o}
        if not oid_set or not allowed_sources or self._org_profiles is None:
            return 0
        matched_keys = {
            p.profile_key for p in self._org_profiles._profiles
            if p.linked_org_id in oid_set or p.public_org_id in oid_set
        }
        later_fids = set()
        for pk in matched_keys:
            for m in self._org_profiles._mentions.get(pk, []):
                if m.source_id not in allowed_sources:
                    continue
                meta = self._fact_meta.get(m.fact_id)
                if meta is None or meta.get("source_id") not in allowed_sources:
                    continue
                rec_at = meta.get("recorded_at") or m.recorded_at
                if rec_at > recorded_cutoff:
                    later_fids.add(m.fact_id)
        return len(later_fids)

    def org_won_history_lines(self, org_ids, *, allowed_sources, limit=200, recorded_cutoff=None, deadline=None):
        rows = self._won_clusters(org_ids, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff)
        out = []
        for r in rows[:limit]:
            dto = r["dto"]
            item = {
                "notice_id": r["fact_id"],
                "notice_version": r["fact_version"],
                "role": r["role"],
                "title": dto.get("title") or r["fact_id"],
                "notice_type": r["notice_type"],
                "source_id": r["source_id"],
                "evidence_ref": r["evidence_ref"],
                "observed_at": r["observed_at"].isoformat().replace("+00:00", "Z"),
                "published_at": r["published_at"].isoformat().replace("+00:00", "Z"),
                "is_consortium": r["is_consortium"],
            }
            if dto.get("procurement_project_id"):
                item["procurement_project_id"] = dto["procurement_project_id"]
            if dto.get("region"):
                item["region"] = dto["region"]
            if r["award_amount_cny"] is not None:
                aw = round(float(r["award_amount_cny"]), 2)
                item["award_amount_cny"] = aw
                item["effective_amount_cny"] = aw
            if r["is_consortium"]:
                item["consortium_role"] = "lead" if r["is_cons_lead"] else "member"
                if r["cons_member_count"]:
                    item["consortium_member_count"] = r["cons_member_count"]
            if dto.get("categories"):
                item["categories"] = list(dto["categories"])
            out.append(item)
        return out

    def org_procured_history_lines(self, org_ids, *, allowed_sources, limit=200, recorded_cutoff=None, deadline=None):
        matched = self._matched_mentions(org_ids, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff)
        seen = {}
        for m, meta, _ in matched:
            if m.role not in ("buyer", "project_owner"):
                continue
            dto = meta.get("dto") or {}
            ckey = dto.get("cluster_id") or m.fact_id
            if ckey not in seen:
                seen[ckey] = {
                    "notice_id": m.fact_id,
                    "notice_version": m.fact_version,
                    "role": m.role,
                    "title": dto.get("title") or m.fact_id,
                    "notice_type": dto.get("notice_type") or "tender",
                    "source_id": m.source_id,
                    "evidence_ref": m.evidence_ref,
                    "observed_at": m.observed_at.isoformat().replace("+00:00", "Z"),
                }
        return list(seen.values())[:limit]

    def org_supplied_brands_from_award_lines(self, org_ids, *, owner_brands, org_name=None, allowed_sources, recorded_cutoff=None, deadline=None):
        matched = self._matched_mentions(org_ids, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff)
        direct_rows = []
        direct_fids: set[str] = set()
        seen_fb = set()
        tender_brands: dict[str, list[str]] = {}
        if hasattr(self, "project_tender_brands_batch") and matched:
            pp_ids = sorted({
                (meta.get("dto") or {}).get("procurement_project_id")
                for _, meta, _ in matched
                if isinstance((meta.get("dto") or {}).get("procurement_project_id"), str)
            })
            if pp_ids:
                tender_brands = self.project_tender_brands_batch(
                    pp_ids, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff, deadline=deadline
                )

        # Group matched win mentions by fact_id
        by_fact_wins: dict[str, list] = {}
        for m, meta, _ in matched:
            dto = meta.get("dto") or {}
            role, br_meta, lot_idx, br_idx = self._effective_role_and_meta(m, dto)
            if role not in ("winner", "consortium_member", "supplier"):
                continue
            nt = dto.get("notice_type") or ("contract" if role == "supplier" else "award")
            if nt not in ("award", "contract", "single_source"):
                continue
            by_fact_wins.setdefault(m.fact_id, []).append((m, dto, br_meta))

        for fid, entries in by_fact_wins.items():
            pub_dt = self._parse_pub_dt(entries[0][1].get("published_at")) or entries[0][0].observed_at
            dto = entries[0][1]
            cats = list(dto.get("categories") or ())
            ev_ref = entries[0][0].evidence_ref
            per_bidder_brands: list[str] = []
            any_explicit = False
            for _, _, br_meta in entries:
                if isinstance(br_meta, dict) and br_meta.get("brands"):
                    any_explicit = True
                    per_bidder_brands.extend(br_meta["brands"])
            if not any_explicit and any(isinstance((bm or {}).get("brands"), list) for bm in (dto.get("_bid_results_meta") or {}).values()):
                # Multi-winner isolation: other bidder won explicit brands, this winner won none
                brands_for_org: list[str] = []
            elif per_bidder_brands:
                brands_for_org = per_bidder_brands
            elif dto.get("brands"):
                brands_for_org = list(dto["brands"])
            elif dto.get("procurement_project_id") in tender_brands:
                brands_for_org = list(tender_brands[dto["procurement_project_id"]])
            elif owner_brands:
                brands_for_org = list(owner_brands)
            else:
                brands_for_org = []

            for b in brands_for_org:
                if (fid, b) in seen_fb:
                    continue
                seen_fb.add((fid, b))
                direct_rows.append({
                    "brand": b,
                    "fact_id": fid,
                    "source_id": entries[0][0].source_id,
                    "published_at": pub_dt,
                    "evidence_ref": ev_ref,
                    "categories": cats,
                })
                direct_fids.add(fid)

        channel_rows = []
        if owner_brands and recorded_cutoff is None and hasattr(self, "brand_channel_summary"):
            channel_rows = self.brand_channel_summary(
                list(owner_brands), exclude_fact_ids=sorted(direct_fids), deadline=deadline
            )
        return {"direct_rows": direct_rows, "channel_rows": channel_rows}

    def org_statistics_from_award_lines(self, org_ids, *, allowed_sources, recorded_cutoff=None, deadline=None):
        matched = self._matched_mentions(org_ids, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff)
        won = self._won_clusters(org_ids, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff)
        distinct_fids = {m.fact_id for m, _, _ in matched}
        cand_clusters = set()
        buyer_clusters = set()
        buyer_budgets: dict[str, float] = {}
        reg_cnt: dict[str, int] = {}
        cat_cnt: dict[str, int] = {}
        for m, meta, _ in matched:
            dto = meta.get("dto") or {}
            role, _, _, _ = self._effective_role_and_meta(m, dto)
            ckey = dto.get("procurement_project_id") or dto.get("cluster_id") or m.fact_id
            if role == "candidate":
                cand_clusters.add(dto.get("cluster_id") or m.fact_id)
            elif role in ("buyer", "project_owner"):
                bkey = dto.get("cluster_id") or m.fact_id
                buyer_clusters.add(bkey)
                if dto.get("budget_cny") is not None and ckey not in buyer_budgets:
                    buyer_budgets[ckey] = float(dto["budget_cny"])
            if dto.get("region"):
                reg_cnt[dto["region"]] = reg_cnt.get(dto["region"], 0) + 1
            for c in dto.get("categories") or ():
                cat_cnt[c] = cat_cnt.get(c, 0) + 1

        solo_amt = 0.0
        cons_amt = 0.0
        cons_pr_amt = 0.0
        win_cl = 0
        sup_cl = 0
        for r in won:
            amt = float(r["award_amount_cny"] or 0.0)
            if r["is_consortium"]:
                cons_amt += amt
                cnt_m = max(int(r["cons_member_count"] or 0), 2)
                cons_pr_amt += amt / cnt_m
            else:
                solo_amt += amt
            if r["role"] == "supplier":
                sup_cl += 1
            else:
                win_cl += 1
        roles_bd: dict[str, int] = {}
        if win_cl > 0:
            roles_bd["winner"] = win_cl
        if buyer_clusters:
            roles_bd["buyer"] = len(buyer_clusters)
        if cand_clusters:
            roles_bd["candidate"] = len(cand_clusters)
        if sup_cl > 0:
            roles_bd["supplier"] = sup_cl
        return {
            "distinct_notice_count": len(distinct_fids),
            "award_count": len(won),
            "buyer_count": len(buyer_clusters),
            "candidate_count": len(cand_clusters),
            "supplier_count": sup_cl,
            "total_award_cny": round(solo_amt + cons_amt, 2),
            "solo_award_cny": round(solo_amt, 2),
            "consortium_award_cny": round(cons_amt, 2),
            "consortium_award_pro_rata_cny": round(cons_pr_amt, 2),
            "consortium_attribution_mode": "full_contract_value",
            "total_budget_cny": round(sum(buyer_budgets.values()), 2),
            "roles_breakdown": roles_bd,
            "top_regions": [k for k, _ in sorted(reg_cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:10]],
            "top_categories": [k for k, _ in sorted(cat_cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:10]],
        }

    def org_award_and_buyer_counts_batch(self, org_id_groups, *, allowed_sources, deadline=None):
        out = {}
        for cid, oids in org_id_groups.items():
            st = self.org_statistics_from_award_lines(oids, allowed_sources=allowed_sources, deadline=deadline)
            out[cid] = (st["award_count"], st["buyer_count"])
        return out


def test_org_dossier_and_lookup_routes_fail_closed_and_polish_fixes():
    org_pub_id = "org_01JAAAAAAAAAAAAAAAAAAAAA01"
    linked_id = "org_01JAAAAAAAAAAAAAAAAAAAAA02"
    revoked_only_id = "org_01JAAAAAAAAAAAAAAAAAAAAA03"
    t_early = datetime(2026, 10, 1, 2, 0, tzinfo=timezone.utc)
    t_mid = datetime(2026, 10, 10, 2, 0, tzinfo=timezone.utc)
    t_late = datetime(2026, 10, 20, 2, 0, tzinfo=timezone.utc)

    p1 = _FakeOrgProfile(
        profile_key="uscc:91330881MA28F1234X",
        identity_basis="uscc",
        display_name="高容量医疗器械有限公司",
        name_norm="高容量医疗器械有限公司",
        uscc="91330881MA28F1234X",
        source_coverage="public_procurement_notice",
        mention_count=250,
        award_count=210,
        buyer_count=0,
        first_seen_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
        last_seen_at=t_late,
        linked_org_id=linked_id,
        public_org_id=org_pub_id,
    )
    p2 = _FakeOrgProfile(
        profile_key="name:已下线来源机构",
        identity_basis="name_only",
        display_name="已下线来源机构",
        name_norm="已下线来源机构",
        uscc=None,
        source_coverage="public_procurement_notice",
        mention_count=1,
        award_count=0,
        buyer_count=1,
        first_seen_at=t_early,
        last_seen_at=t_early,
        linked_org_id=None,
        public_org_id=revoked_only_id,
    )

    # Notice n1 has earlier observed_at but LATER published_at than n2, verifying sort-before-slice (Fix B)!
    n1 = "ntc_01JAAAAAAAAAAAAAAAAAAAA101"
    n2 = "ntc_01JAAAAAAAAAAAAAAAAAAAA102"
    n3_revoked = "ntc_01JAAAAAAAAAAAAAAAAAAAA103"
    ev1 = "ev_01JAAAAAAAAAAAAAAAAAAAA101"
    ev2 = "ev_01JAAAAAAAAAAAAAAAAAAAA102"

    mentions_p1 = [
        _FakeOrgMention(n2, 1, "src-ok", "winner", p1.display_name, p1.name_norm, p1.uscc, ev2, "/lots/0/bid_results/0/bidder", t_late, t_late),
        _FakeOrgMention(n1, 1, "src-ok", "winner", p1.display_name, p1.name_norm, p1.uscc, ev1, "/lots/0/bid_results/0/bidder", t_early, t_early),
        _FakeOrgMention(n3_revoked, 1, "src-revoked", "winner", p1.display_name, p1.name_norm, p1.uscc, ev1, "/lots/0/bid_results/0/bidder", t_mid, t_mid),
    ]
    mentions_p2 = [
        _FakeOrgMention(n3_revoked, 1, "src-revoked", "buyer", p2.display_name, p2.name_norm, None, ev1, "/buyer", t_early, t_early),
    ]
    fact_meta = {
        n1: {
            "source_id": "src-ok",
            "recorded_at": t_early,
            "dto": {
                "title": "较早抓取但晚发布的公告",
                "notice_type": "award",
                "published_at": "2026-10-25T08:00:00Z",
                "region": "330100",
                "award_amount_cny": 100.0,
                "categories": ["CAT-B"],
                "brands": ["Mindray"],
            },
        },
        n2: {
            "source_id": "src-ok",
            "recorded_at": t_late,
            "dto": {
                "title": "较晚抓取但早发布的公告",
                "notice_type": "award",
                "published_at": "2026-10-05T08:00:00Z",
                "region": "330100",
                "award_amount_cny": 200.0,
                "categories": ["CAT-A"],
                "brands": ["Mindray"],
            },
        },
        n3_revoked: {
            "source_id": "src-revoked",
            "recorded_at": t_mid,
            "dto": {
                "title": "撤销来源公告",
                "notice_type": "award",
                "published_at": "2026-10-15T08:00:00Z",
                "categories": ["CAT-REVOKED"],
                "brands": ["RevokedBrand"],
            },
        },
    }

    org_profiles = _FakeOrgProfiles(
        [p1, p2],
        {"uscc:91330881MA28F1234X": {"src-ok", "src-revoked"}, "name:已下线来源机构": {"src-revoked"}},
        {"uscc:91330881MA28F1234X": mentions_p1, "name:已下线来源机构": mentions_p2},
        {"uscc:91330881MA28F1234X": ["高容量医械"]},
    )

    denied_sources = {"src-revoked"}
    confirm_should_fail = False
    confirmed_ops = []

    def admit(op, inputs, deadline):
        for inp in inputs:
            if inp["source_id"] in denied_sources:
                raise PermissionError(f"denied {inp['source_id']}")

        def confirm(rem):
            if confirm_should_fail:
                raise PermissionError("revoked before send")
            confirmed_ops.append(op)

        return confirm

    class _RegistryOrg:
        org_id = linked_id
        version = 3
        name = "高容量医疗器械有限公司"
        recorded_at = t_late
        identifier = type("Id", (), {"namespace": "cn-uscc", "value": "91330881MA28F1234X"})()
        fields = [
            type("F", (), {"evidence_ref": "ev_reg_name"})(),
            type("F", (), {"evidence_ref": "ev_reg_uscc"})(),
        ]
        source = type("S", (), {"source_id": "registry-samr"})()

    class _RegBinder:
        def __call__(self, authorize, deadline):
            class Reader:
                def get_entity(self, oid, *, recorded_cutoff=None, require_current=True):
                    if oid != linked_id:
                        raise LookupError(oid)
                    confirm = authorize(reqctx.current(), "get_entity", (SourceInput("registry-samr", ("public:registry-samr",)),))
                    assert confirm() is True
                    return type("ReadRes", (), {"organization": _RegistryOrg()})()

            return Reader()

    facts_obj = _OrgFacts(fact_meta, org_profiles)
    handlers = routes(
        facts_obj,
        Evidence(),
        admit=admit,
        evidence_groups=lambda ref, deadline: INPUTS,
        bind_public_organizations=_RegBinder(),
        org_profiles=org_profiles,
    )
    get_dossier = handlers["/internal/v1/data/get-organization-dossier"][1]
    lookup_orgs = handlers["/internal/v1/data/lookup-organizations"][1]
    basis = {"view": "current", "recorded_cutoff": None}

    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        # 1. Fix A: requesting public_org_id still resolves linked_org_id's confirmed registration!
        reg_resp = get_dossier({"org_id": org_pub_id, "basis": basis, "section": "registration"}, 10.0)
        reg_resp.before_send(9.0)
        assert reg_resp.payload["org_id"] == linked_id
        assert reg_resp.payload["requested_org_id"] == org_pub_id
        assert reg_resp.payload["registry_confirmed"] is True
        assert reg_resp.payload["registration"]["source_id"] == "registry-samr"

        # 2. Fix B: won_history sorts by published_at DESC BEFORE applying limit=1!
        hist_resp = get_dossier({"org_id": linked_id, "basis": basis, "section": "won_history", "limit": 1}, 10.0)
        hist_resp.before_send(9.0)
        assert len(hist_resp.payload["history_items"]) == 1
        assert hist_resp.payload["history_items"][0]["notice_id"] == n1  # published 10-25 > 10-05
        assert all(it["source_id"] == "src-ok" for it in hist_resp.payload["history_items"])

        # 3. Fix C: supplied_brands unions categories from all merged notices for the same brand!
        brands_resp = get_dossier({"org_id": linked_id, "basis": basis, "section": "supplied_brands"}, 10.0)
        brands_resp.before_send(9.0)
        assert len(brands_resp.payload["supplied_brands"]) == 1  # RevokedBrand excluded
        b_item = brands_p = brands_resp.payload["supplied_brands"][0]
        assert b_item["brand"] == "Mindray" and b_item["notice_count"] == 2
        assert b_item["categories"] == ["CAT-A", "CAT-B"]

        # 4. Revoked-only org fails closed to None (404), not stale profile metadata.
        revoked_resp = get_dossier({"org_id": revoked_only_id, "basis": basis, "section": "summary"}, 10.0)
        assert revoked_resp.payload is None

        # 5. known_at cutoff returns later_count for approved sources only.
        cutoff_resp = get_dossier({
            "org_id": linked_id,
            "basis": {"view": "known_at", "recorded_cutoff": "2026-10-12T00:00:00Z"},
            "section": "won_history",
        }, 10.0)
        assert [it["notice_id"] for it in cutoff_resp.payload["history_items"]] == [n1]
        assert cutoff_resp.payload["later_count"] == 1

        # 6. Wave 18A.4: statistics.award_count reconciles 1:1 with deduped won_history items (3 confirmed wins) while mention_count preserves >=200 aggregate.
        denied_sources.clear()
        facts_obj._fact_meta[n3_revoked]["dto"]["brands"] = ["Brand2"]
        stats_resp = get_dossier({"org_id": linked_id, "basis": basis, "section": "statistics"}, 10.0)
        assert stats_resp.payload["statistics"]["mention_count"] == 250
        assert stats_resp.payload["statistics"]["award_count"] == 3
        won_all = get_dossier({"org_id": linked_id, "basis": basis, "section": "won_history"}, 10.0)
        assert stats_resp.payload["statistics"]["award_count"] == len(won_all.payload["history_items"])
        assert stats_resp.payload["aliases"] == ["高容量医械"]

        # 7. lookup_organizations excludes revoked-only profiles & strips denied source tags.
        denied_sources.add("src-revoked")
        look_resp = lookup_orgs({"query": "高容量", "limit": 10}, 10.0)
        look_resp.before_send(9.0)
        assert len(look_resp.payload["items"]) == 1
        assert look_resp.payload["items"][0]["org_id"] == linked_id
        assert look_resp.payload["items"][0]["rights_tags"] == ["public:src-ok"]
        assert lookup_orgs({"query": "已下线"}, 10.0).payload == {"items": []}

        with pytest.raises(ValueError):
            lookup_orgs({"limit": 10}, 10.0)

        # 8. Mid-request revocation raises PermissionError inside before_send.
        confirm_should_fail = True
        pending = get_dossier({"org_id": linked_id, "basis": basis, "section": "summary"}, 10.0)
        with pytest.raises(PermissionError):
            pending.before_send(9.0)


def test_org_lookup_and_dossier_unambiguous_consolidation_and_fail_closed():
    """Unambiguous USCC+name pairs merge cleanly via 1 batched admit, yet NEVER leak revoked USCCs."""
    t0 = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    uscc_val = "91440101123456789K"
    shared = "中通服咨询设计研究院有限公司"
    u_id = "org_01JCCCCCCCCCCCCCCCCCCCCC01"
    n_id = "org_01JCCCCCCCCCCCCCCCCCCCCC02"

    p_u = _FakeOrgProfile(
        profile_key=f"uscc:{uscc_val}",
        identity_basis="uscc",
        display_name=shared,
        name_norm=shared,
        uscc=uscc_val,
        source_coverage="public_procurement_notice",
        mention_count=10,
        award_count=8,
        buyer_count=0,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=None,
        public_org_id=u_id,
    )
    p_n = _FakeOrgProfile(
        profile_key=f"name:{shared}",
        identity_basis="name_only",
        display_name=shared,
        name_norm=shared,
        uscc=None,
        source_coverage="public_procurement_notice",
        mention_count=3,
        award_count=2,
        buyer_count=0,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=None,
        public_org_id=n_id,
    )
    n_u = "ntc_01JCCCCCCCCCCCCCCCCCCC01"
    n_n = "ntc_01JCCCCCCCCCCCCCCCCCCC02"
    ev = "ev_01JCCCCCCCCCCCCCCCCCCC01"

    class _SiblingReader(_FakeOrgProfiles):
        def get_profile_with_sibling(self, org_id, *, deadline=None):
            prof = self.get_profile_by_id(org_id, deadline=deadline)
            if prof is None:
                return None, None, set(), set()
            sib = p_n if prof.profile_key == p_u.profile_key else p_u
            return prof, sib, set(self._sources[prof.profile_key]), set(self._sources[sib.profile_key])

        def lookup_profiles_with_siblings(self, *, query=None, name=None, uscc=None, limit=20, deadline=None):
            base = self.lookup_profiles(query=query, name=name, uscc=uscc, limit=limit, deadline=deadline)
            sibs = {
                p_u.profile_key: (p_n, set(self._sources[p_n.profile_key])),
                p_n.profile_key: (p_u, set(self._sources[p_u.profile_key])),
            }
            return base, sibs

        def profile_mentions(self, profile, *, allowed_sources, roles=None, recorded_cutoff=None, limit=200, include_name_only=False, deadline=None):
            ms = list(self._mentions.get(profile.profile_key, []))
            if include_name_only and profile.profile_key == p_u.profile_key:
                ms = ms + list(self._mentions.get(p_n.profile_key, []))
            ms = [m for m in ms if m.source_id in allowed_sources]
            if roles:
                ms = [m for m in ms if m.role in roles]
            return ms[:limit], 0

    reader = _SiblingReader(
        [p_u, p_n],
        {p_u.profile_key: {"src-u"}, p_n.profile_key: {"src-n1", "src-n2"}},
        {
            p_u.profile_key: [_FakeOrgMention(n_u, 1, "src-u", "winner", shared, shared, uscc_val, ev, "/lots/0/bid_results/0/bidder", t0, t0)],
            p_n.profile_key: [_FakeOrgMention(n_n, 1, "src-n1", "winner", shared, shared, None, ev, "/lots/0/bid_results/0/bidder", t0, t0)],
        },
        {},
    )
    facts_obj = _OrgFacts({
        n_u: {"source_id": "src-u", "recorded_at": t0, "dto": {"title": "USCC中标", "notice_type": "award"}},
        n_n: {"source_id": "src-n1", "recorded_at": t0, "dto": {"title": "无USCC中标", "notice_type": "award"}},
    }, reader)

    admit_calls = []
    denied = set()

    def admit(op, inputs, deadline):
        admit_calls.append((op, [i["source_id"] for i in inputs]))
        for i in inputs:
            if i["source_id"] in denied:
                raise PermissionError(f"denied {i['source_id']}")
        return lambda rem: None

    handlers = routes(
        facts_obj,
        Evidence(),
        admit=admit,
        evidence_groups=lambda ref, deadline: INPUTS,
        org_profiles=reader,
    )
    lookup_orgs = handlers["/internal/v1/data/lookup-organizations"][1]
    get_dossier = handlers["/internal/v1/data/get-organization-dossier"][1]
    basis = {"view": "current", "recorded_cutoff": None}

    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        # 1. Batch admit merges 3 sources in ONE call (plus initial empty check = 2 calls total) and merges to 1 card!
        admit_calls.clear()
        look = lookup_orgs({"query": "中通服", "limit": 10}, 10.0)
        look.before_send(9.0)
        assert len(admit_calls) == 2 and sorted(admit_calls[1][1]) == ["src-n1", "src-n2", "src-u"]
        assert len(look.payload["items"]) == 1
        assert look.payload["items"][0]["org_id"] == u_id
        assert look.payload["items"][0]["uscc"] == uscc_val
        assert look.payload["items"][0]["mention_count"] == 13
        assert look.payload["items"][0]["award_count"] == 2

        # 2. Querying old name_only ID n_id promotes cleanly to u_id and includes both mentions!
        hist = get_dossier({"org_id": n_id, "basis": basis, "section": "won_history"}, 10.0)
        assert hist.payload["org_id"] == u_id
        assert hist.payload["requested_org_id"] == n_id
        assert {it["notice_id"] for it in hist.payload["history_items"]} == {n_u, n_n}

        # 3. Fail-closed check: if src-u is revoked, USCC MUST NOT leak via lookup or n_id dossier!
        denied.add("src-u")
        look_revoked = lookup_orgs({"query": "中通服", "limit": 10}, 10.0)
        assert len(look_revoked.payload["items"]) == 1
        assert look_revoked.payload["items"][0]["org_id"] == n_id
        assert "uscc" not in look_revoked.payload["items"][0]
        assert get_dossier({"org_id": u_id, "basis": basis, "section": "summary"}, 10.0).payload is None
        hist_revoked = get_dossier({"org_id": n_id, "basis": basis, "section": "won_history"}, 10.0)
        assert hist_revoked.payload["org_id"] == n_id
        assert "uscc" not in hist_revoked.payload
        assert [it["notice_id"] for it in hist_revoked.payload["history_items"]] == [n_n]


def test_wave14b_org_dossier_dedups_cross_portal_cluster_mirrors():
    """Wave 14B: org dossier won_history & statistics collapse cross-portal cluster mirrors 1x while preserving fail-closed revocation."""
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    org_id = "org_01JDDDDDDDDDDDDDDDDDDDDD01"
    uscc_val = "91510000123456789X"
    name = "四川路桥建设集团股份有限公司"
    pk = f"uscc:{uscc_val}"
    n_prov = "ntc_01JDDDDDDDDDDDDDDDDDDD01"
    n_nat = "ntc_01JDDDDDDDDDDDDDDDDDDD02"
    n_distinct = "ntc_01JDDDDDDDDDDDDDDDDDDD03"
    ev = "ev_01JDDDDDDDDDDDDDDDDDDDD01"

    profile = _FakeOrgProfile(
        profile_key=pk,
        identity_basis="uscc",
        display_name=name,
        name_norm=name,
        uscc=uscc_val,
        source_coverage="public_procurement_notice",
        mention_count=3,
        award_count=3,
        buyer_count=0,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=None,
        public_org_id=org_id,
    )
    mentions = [
        _FakeOrgMention(n_prov, 1, "sichuan-ggzy-construction", "winner", name, name, uscc_val, ev, "/lots/0/bid_results/0/bidder", t0, t0),
        _FakeOrgMention(n_nat, 1, "national-public-resources", "winner", name, name, uscc_val, ev, "/lots/0/bid_results/0/bidder", t0, t0),
        _FakeOrgMention(n_distinct, 1, "sichuan-ggzy-construction", "winner", name, name, uscc_val, ev, "/lots/0/bid_results/0/bidder", t0, t0),
    ]
    facts_obj = _OrgFacts({
        n_prov: {
            "source_id": "sichuan-ggzy-construction",
            "recorded_at": t0,
            "dto": {
                "title": "茂县排水工程中标结果公告",
                "notice_type": "award",
                "published_at": "2026-12-01T08:00:00Z",
                "region": "513223",
                "award_amount_cny": 1000000.0,
                "categories": ["works"],
                "cluster_id": "pcl_01JEEEEEEEEEEEEEEEEEEEEE01",
                "source_tier": 2,
                "is_content_dup": False,
                "completeness_score": 90,
            },
        },
        n_nat: {
            "source_id": "national-public-resources",
            "recorded_at": t0,
            "dto": {
                "title": "茂县排水工程中标结果公告",
                "notice_type": "award",
                "published_at": "2026-12-01T08:00:00Z",
                "region": "513223",
                "award_amount_cny": 1000000.0,
                "categories": ["works"],
                "cluster_id": "pcl_01JEEEEEEEEEEEEEEEEEEEEE01",
                "source_tier": 4,
                "is_content_dup": False,
                "completeness_score": 70,
            },
        },
        n_distinct: {
            "source_id": "sichuan-ggzy-construction",
            "recorded_at": t0,
            "dto": {
                "title": "成都市道路改造工程中标结果公告",
                "notice_type": "award",
                "published_at": "2026-12-01T09:00:00Z",
                "region": "510100",
                "award_amount_cny": 500000.0,
                "categories": ["works"],
                "cluster_id": "pcl_01JEEEEEEEEEEEEEEEEEEEEE02",
                "source_tier": 2,
                "is_content_dup": False,
                "completeness_score": 90,
            },
        },
    })
    reader = _FakeOrgProfiles(
        [profile],
        {pk: {"sichuan-ggzy-construction", "national-public-resources"}},
        {pk: mentions},
        {},
    )
    facts_obj._org_profiles = reader
    denied: set[str] = set()

    def admit(op, inputs, deadline):
        for i in inputs:
            if i["source_id"] in denied:
                raise PermissionError(f"denied {i['source_id']}")
        return lambda rem: None

    handlers = routes(
        facts_obj,
        Evidence(),
        admit=admit,
        evidence_groups=lambda ref, deadline: INPUTS,
        org_profiles=reader,
    )
    get_dossier = handlers["/internal/v1/data/get-organization-dossier"][1]
    basis = {"view": "current", "recorded_cutoff": None}

    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        # 1. Cross-portal mirror pair collapses to provincial Tier-2 primary + distinct project = 2 items (1.5M CNY, not 2.5M)
        hist = get_dossier({"org_id": org_id, "basis": basis, "section": "won_history"}, 10.0)
        ids_out = [it["notice_id"] for it in hist.payload["history_items"]]
        assert ids_out == [n_distinct, n_prov]

        stats = get_dossier({"org_id": org_id, "basis": basis, "section": "statistics"}, 10.0)
        st = stats.payload["statistics"]
        assert st["award_count"] == 2
        assert st["total_award_cny"] == 1500000.0
        assert st["roles_breakdown"]["winner"] == 2
        assert st["distinct_notice_count"] == 3

        # 2. Revoking provincial source still keeps the national mirror visible (1 item, 1.0M) with no leaked source!
        denied.add("sichuan-ggzy-construction")
        hist_nat = get_dossier({"org_id": org_id, "basis": basis, "section": "won_history"}, 10.0)
        assert [it["notice_id"] for it in hist_nat.payload["history_items"]] == [n_nat]
        assert hist_nat.payload["rights_tags"] == ["public:national-public-resources"]
        st_nat = get_dossier({"org_id": org_id, "basis": basis, "section": "statistics"}, 10.0).payload["statistics"]
        assert st_nat["award_count"] == 1
        assert st_nat["total_award_cny"] == 1000000.0

        # 3. Revoking both sources fails closed to None!
        denied.add("national-public-resources")
        assert get_dossier({"org_id": org_id, "basis": basis, "section": "summary"}, 10.0).payload is None
        hist_none = get_dossier({"org_id": org_id, "basis": basis, "section": "won_history"}, 10.0)
        assert hist_none.payload is None


def test_wave14b_queries_org_mention_facts_batch_attaches_cluster_meta(plane):
    """Wave 14B: real-PG org_mention_facts_batch attaches cluster_id, source_tier, is_content_dup, completeness_score."""
    from pathlib import Path
    import dataclasses
    from miaoqia import domain_intelligence
    from miaoqia.domain_intelligence.application.clusters import cluster_notice
    from miaoqia.evidence.replay import corpus_artifact

    corpus_dir = Path(__file__).resolve().parents[4] / "packs/information_domains/procurement/corpus/official-building-award-20261026"
    art_a = dataclasses.replace(
        corpus_artifact(corpus_dir),
        source_id="sichuan-ggzy-construction",
        source_key="w14b-omb-1",
        rights_tags=("public:sichuan-ggzy-construction",),
    )
    art_b = dataclasses.replace(
        corpus_artifact(corpus_dir),
        source_id="national-public-resources",
        source_key="w14b-omb-2",
        rights_tags=("public:national-public-resources",),
    )
    with reqctx.use(reqctx.service("evidence-worker")), plane[0].tx() as conn:
        ra = plane[2].ingest(conn, art_a).revisions[0]
        rb = plane[2].ingest(conn, art_b).revisions[0]
    rev_a = plane[3].extractions.revision(ra)
    rev_b = plane[3].extractions.revision(rb)
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        [fa] = plane[3].materialize(conn, rev_a)
        [fb] = plane[3].materialize(conn, rev_b)
        ca = cluster_notice(conn, fa, source_id="sichuan-ggzy-construction")
        cb = cluster_notice(conn, fb, source_id="national-public-resources")
    assert ca["cluster_id"] == cb["cluster_id"]

    q = domain_intelligence.queries(plane[1], allowed=lambda tags, purpose: True)
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="org_dossier")):
        batch = q.org_mention_facts_batch(
            [(fa["id"], fa["version"]), (fb["id"], fb["version"])],
            allowed_sources={"sichuan-ggzy-construction", "national-public-resources"},
        )
    assert batch[fa["id"]]["cluster_id"] == ca["cluster_id"]
    assert batch[fb["id"]]["cluster_id"] == ca["cluster_id"]
    assert int(batch[fa["id"]]["source_tier"]) < int(batch[fb["id"]]["source_tier"])
    assert "is_content_dup" in batch[fa["id"]]
    assert "completeness_score" in batch[fa["id"]]


def test_wave14c_get_fact_include_related_cross_scope_and_fail_closed(plane):
    """Wave 14C Step 3A: get_fact(include_related=True) resolves main<->ancillary closures, respects known_at & revokes fail-closed."""
    from datetime import datetime
    from pathlib import Path
    import copy
    import dataclasses
    import time
    from sqlalchemy import text
    from miaoqia import domain_intelligence, evidence
    from miaoqia.evidence.replay import corpus_artifact
    from miaoqia.kernel import ids

    corpus_dir = Path(__file__).resolve().parents[4] / "packs/information_domains/procurement/corpus/official-building-tender-20261026"
    art_main = dataclasses.replace(
        corpus_artifact(corpus_dir),
        source_id="sichuan-ggzy-construction",
        source_key="w14c-rel-main",
        rights_tags=("public:sichuan-ggzy-construction",),
    )
    art_sup = dataclasses.replace(
        corpus_artifact(corpus_dir),
        source_id="national-public-resources",
        source_key="w14c-rel-sup",
        rights_tags=("public:national-public-resources",),
    )
    with reqctx.use(reqctx.service("evidence-worker")), plane[0].tx() as conn:
        r_main = plane[2].ingest(conn, art_main).revisions[0]
        r_sup = plane[2].ingest(conn, art_sup).revisions[0]
    rev_main = copy.deepcopy(plane[3].extractions.revision(r_main))
    rev_sup = copy.deepcopy(plane[3].extractions.revision(r_sup))
    prov_main = copy.deepcopy(rev_main.facts[0]["title"]["prov"])
    prov_sup = copy.deepcopy(rev_sup.facts[0]["title"]["prov"])

    f_main = copy.deepcopy(list(rev_main.facts))
    f_main[0]["project_code"] = {"value": "W14C-REL-001", "prov": prov_main}
    f_main[0]["title"] = {"value": "成都市高新区医院扩建施工总承包招标公告", "prov": prov_main}
    f_sup = copy.deepcopy(list(rev_sup.facts))
    f_sup[0]["project_code"] = {"value": "W14C-REL-001", "prov": prov_sup}
    f_sup[0]["title"] = {"value": "成都市高新区医院扩建项目监理招标公告", "prov": prov_sup}

    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        plane[3].materialize(conn, dataclasses.replace(rev_main, id=ids.new("exr"), facts=tuple(f_main)))
        plane[3].materialize(conn, dataclasses.replace(rev_sup, id=ids.new("exr"), facts=tuple(f_sup)))
        pp_rows = conn.execute(
            text("""
                SELECT v.content AS c, v.recorded_at AS r
                FROM dom_facts df
                JOIN dom_fact_versions v ON v.fact_id = df.id
                WHERE df.object_type = 'tendering.procurement_project'
                  AND v.content->'project_code'->>'value' = 'W14C-REL-001'
                ORDER BY v.recorded_at ASC
            """)
        ).mappings().all()
    assert len(pp_rows) == 2
    main_pp = next(r["c"] for r in pp_rows if "监理" not in r["c"]["title"]["value"])
    sup_pp = next(r["c"] for r in pp_rows if "监理" in r["c"]["title"]["value"])
    assert main_pp["id"] != sup_pp["id"]

    # Instantiate Queries WITHOUT allowed/authorize — matching runtime_data!
    facts_obj = domain_intelligence.queries(plane[1], provenance=evidence.source_requirements(plane[0]))
    denied: set[str] = set()

    def admit(op, inputs, deadline):
        for i in inputs:
            if i["source_id"] in denied:
                raise PermissionError(f"denied {i['source_id']}")
        return lambda rem: None

    handlers = routes(facts_obj, plane[2], admit=admit, evidence_groups=lambda ref, deadline: [])
    get_fact = handlers["/internal/v1/data/get-fact"][1]
    current_basis = {"view": "current", "recorded_cutoff": None}

    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        deadline = time.monotonic() + 10.0
        # 1. From ancillary supervision -> finds parent_main
        res_sup = get_fact({"fact_id": sup_pp["id"], "basis": current_basis, "version": None, "include_related": True}, deadline)
        assert res_sup.payload is not None
        rels = res_sup.payload.get("related_projects") or []
        assert len(rels) == 1
        assert rels[0]["project_id"] == main_pp["id"]
        assert rels[0]["relation_type"] == "parent_main"
        assert rels[0]["scope"] == "main"
        assert rels[0]["rights_tags"] == ["public:sichuan-ggzy-construction"]

        # 2. From main -> finds child_ancillary
        res_main = get_fact({"fact_id": main_pp["id"], "basis": current_basis, "version": None, "include_related": True}, deadline)
        assert res_main.payload is not None
        rels_main = res_main.payload.get("related_projects") or []
        assert len(rels_main) == 1
        assert rels_main[0]["project_id"] == sup_pp["id"]
        assert rels_main[0]["relation_type"] == "child_ancillary"
        assert rels_main[0]["scope"] == "ancillary:supervision"

        # 3. known_at cutoff before supervision project recorded_at omits supervision project!
        t_main = datetime.fromisoformat(main_pp["recorded_at"].replace("Z", "+00:00"))
        t_sup = datetime.fromisoformat(sup_pp["recorded_at"].replace("Z", "+00:00"))
        if t_main < t_sup:
            cutoff_basis = {"view": "known_at", "recorded_cutoff": main_pp["recorded_at"]}
            res_cutoff = get_fact({"fact_id": main_pp["id"], "basis": cutoff_basis, "version": None, "include_related": True}, deadline)
            assert res_cutoff.payload is not None
            assert not res_cutoff.payload.get("related_projects")

        # 4. Revoking the main source fails closed on ancillary -> parent_main without leaking main existence
        denied.add("sichuan-ggzy-construction")
        res_revoked = get_fact({"fact_id": sup_pp["id"], "basis": current_basis, "version": None, "include_related": True}, deadline)
        assert res_revoked.payload is not None
        assert not res_revoked.payload.get("related_projects")


def test_wave14c_lookup_organizations_brand_matches_and_fail_closed(plane):
    """Wave 14C Step 4: lookup_organizations returns rights-admitted brand_matches and fails closed on revocation."""
    from datetime import datetime, timezone
    from pathlib import Path
    import copy
    import dataclasses
    import json
    import time
    from sqlalchemy import text
    from miaoqia import domain_intelligence, evidence
    from miaoqia.domain_intelligence.application.current_notices import upsert_proc_notice_current
    from miaoqia.evidence.replay import corpus_artifact
    from miaoqia.kernel import ids

    corpus_dir = Path(__file__).resolve().parents[4] / "packs/information_domains/procurement/corpus/official-building-award-20261026"
    art_sc = dataclasses.replace(
        corpus_artifact(corpus_dir),
        source_id="sichuan-ggzy-construction",
        source_key="w14c-bm-1",
        rights_tags=("public:sichuan-ggzy-construction",),
    )
    art_nat = dataclasses.replace(
        corpus_artifact(corpus_dir),
        source_id="national-public-resources",
        source_key="w14c-bm-2",
        rights_tags=("public:national-public-resources",),
    )
    with reqctx.use(reqctx.service("evidence-worker")), plane[0].tx() as conn:
        ra = plane[2].ingest(conn, art_sc).revisions[0]
        rb = plane[2].ingest(conn, art_nat).revisions[0]
    rev_a = copy.deepcopy(plane[3].extractions.revision(ra))
    rev_b = copy.deepcopy(plane[3].extractions.revision(rb))
    prov_a = copy.deepcopy(rev_a.facts[0]["title"]["prov"])
    prov_b = copy.deepcopy(rev_b.facts[0]["title"]["prov"])

    fa = copy.deepcopy(list(rev_a.facts))
    fa[0]["title"] = {"value": "成都市医院彩超及迈瑞监护仪中标公告", "prov": prov_a}
    fa[0]["lots"][0]["items"] = [{"id": ids.new("itm"), "name": {"value": "多参数监护仪", "prov": prov_a}, "brand_required": {"value": "迈瑞", "prov": prov_a}}]
    fb = copy.deepcopy(list(rev_b.facts))
    fb[0]["title"] = {"value": "重庆市医院迈瑞生化分析仪采购中标公告", "prov": prov_b}
    fb[0]["lots"][0]["items"] = [{"id": ids.new("itm"), "name": {"value": "全自动生化分析仪", "prov": prov_b}, "brand_required": {"value": "迈瑞", "prov": prov_b}}]

    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        [n_sc] = plane[3].materialize(conn, dataclasses.replace(rev_a, id=ids.new("exr"), facts=tuple(fa)))
        [n_nat] = plane[3].materialize(conn, dataclasses.replace(rev_b, id=ids.new("exr"), facts=tuple(fb)))
        upsert_proc_notice_current(conn, n_sc, source_id="sichuan-ggzy-construction")
        upsert_proc_notice_current(conn, n_nat, source_id="national-public-resources")

    class _EmptyProfiles:
        def lookup_profiles_with_siblings(self, **kwargs):
            return [], {}

        def count_role_facts(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
            return 0

        def profiles_roles_batch(self, profiles, *, allowed_sources, deadline=None):
            return {p.profile_key: set() for p in profiles}

    facts_obj = domain_intelligence.queries(plane[1], provenance=evidence.source_requirements(plane[0]))
    denied: set[str] = set()

    def admit(op, inputs, deadline):
        for i in inputs:
            if i["source_id"] in denied:
                raise PermissionError(f"denied {i['source_id']}")
        return lambda rem: None

    handlers = routes(facts_obj, plane[2], admit=admit, evidence_groups=lambda ref, deadline: [], org_profiles=_EmptyProfiles())
    lookup = handlers["/internal/v1/data/lookup-organizations"][1]

    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        deadline = time.monotonic() + 10.0
        # 1. Both sources admitted -> notice_count=2 with both rights_tags
        res_all = lookup({"query": "迈瑞医疗", "limit": 10}, deadline)
        assert res_all.payload is not None
        bm = res_all.payload.get("brand_matches") or []
        assert len(bm) >= 1 and bm[0]["brand"] == "迈瑞"
        assert bm[0]["notice_count"] == 2
        assert bm[0]["matched_alias"] == "迈瑞医疗"
        assert bm[0]["rights_tags"] == ["public:national-public-resources", "public:sichuan-ggzy-construction"]

        # 2. Revoking sichuan drops notice_count to 1 cleanly (no leak)
        denied.add("sichuan-ggzy-construction")
        res_nat = lookup({"query": "迈瑞", "limit": 10}, deadline)
        bm_nat = res_nat.payload.get("brand_matches") or []
        assert len(bm_nat) >= 1 and bm_nat[0]["notice_count"] == 1
        assert bm_nat[0]["rights_tags"] == ["public:national-public-resources"]

        # 3. Revoking national omits brand_matches completely
        denied.add("national-public-resources")
        res_none = lookup({"query": "迈瑞", "limit": 10}, deadline)
        assert not res_none.payload.get("brand_matches")


def test_read_authorization_prepare_subset_isolates_revoked_with_single_confirm():
    """prepare_subset binary-splits revoked sources without N+1 status/identity calls and collapses confirms."""

    class _Identity:
        def __init__(self):
            self.calls = 0

        def resolve(self, *, deadline):
            self.calls += 1
            return {"ok": True}

    class _Rights:
        def __init__(self, revoked: set[str]):
            self.revoked = revoked
            self.status_calls = 0
            self.resolve_calls: list[list[str]] = []
            self.confirm_calls: list[list[str]] = []
            self.fail_next_resolve = False

        def status(self, *, deadline):
            self.status_calls += 1
            return {"domain_service": "not_live"}

        def resolve(self, request, *, deadline):
            if self.fail_next_resolve:
                raise Problem(503)
            sids = [i["source_id"] for i in request["inputs"]]
            self.resolve_calls.append(sids)
            if any(s in self.revoked for s in sids):
                return {"allowed": False, "display": "none", "redistribution": False, "epoch": 1}
            return {
                "allowed": True,
                "display": "full_text",
                "redistribution": False,
                "epoch": 1,
                "receipt": {"sids": sids},
            }

        def confirm(self, request, *, deadline):
            sids = [i["source_id"] for i in request["inputs"]]
            self.confirm_calls.append(sids)
            if any(s in self.revoked for s in sids):
                return {"allowed": False, "display": "none", "redistribution": False, "epoch": 1}
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1}

    identity = _Identity()
    revoked = {"scbid-zbxx"}
    rights = _Rights(revoked)
    authz = ReadAuthorization(rights, identity)
    sources = [f"src-{i:02d}" for i in range(9)] + ["scbid-zbxx"]
    expected_admitted = sorted(s for s in sources if s != "scbid-zbxx")

    user_ctx = reqctx.Context(reqctx.Principal("u_1", "user"), "tenant", "cell", "interactive")
    with reqctx.use(user_ctx):
        # 1. check_current=False performs zero identity.resolve / rights.status calls and emits 1 confirm.
        admit_map, confirms = authz.prepare_subset(
            "data.lookup_organizations", sources, 10.0, check_current=False,
        )
        assert admit_map == {s: (s != "scbid-zbxx") for s in sources}
        assert len(confirms) == 1
        assert identity.calls == 0
        assert rights.status_calls == 0
        assert len(rights.resolve_calls) == 8
        assert all(len(c) > 1 or c in (["scbid-zbxx"], ["src-00"]) for c in rights.resolve_calls)

        # 2. confirm() checks current state ONCE and confirms all 9 admitted sources in ONE RPC.
        confirms[0](10.0)
        assert identity.calls == 1
        assert rights.status_calls == 1
        assert rights.confirm_calls == [expected_admitted]

        # 3. Mid-flight revocation of any admitted source fails closed on confirm().
        revoked.add("src-03")
        with pytest.raises(PermissionError, match="revoked"):
            confirms[0](10.0)

        # 4. Backend transport error during resolve propagates Problem(503) instead of hiding denial.
        rights.fail_next_resolve = True
        with pytest.raises(Problem) as exc_info:
            authz.prepare_subset("data.lookup_organizations", sources, 10.0, check_current=False)
        assert exc_info.value.status == 503
        rights.fail_next_resolve = False

        # 5. evidence_resolve and unknown ops are rejected cleanly.
        with pytest.raises(ValueError, match="fact_read"):
            authz.prepare_subset("data.resolve_evidence", ["src-00"], 10.0)
        with pytest.raises(ValueError, match="fact_read"):
            authz.prepare_subset("data.unknown_op", ["src-00"], 10.0)

        # 6. routes(..., admit=authz.prepare) uses single unified confirm in lookup_organizations.
        revoked.clear()
        revoked.add("scbid-zbxx")
        identity.calls = 0
        rights.status_calls = 0
        rights.resolve_calls.clear()
        rights.confirm_calls.clear()

        class _StubProfiles:
            def lookup_profiles_with_siblings(self, **kwargs):
                return [], {}

            def count_role_facts(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
                return 0

        class _StubBrandFacts(Facts):
            def brand_matches_summary(self, terms, *, limit=5, deadline=None):
                return [
                    {"brand": "华为", "source_id": sid, "notice_count": 1, "categories": []}
                    for sid in sources
                ]

        handlers = routes(
            _StubBrandFacts(),
            None,
            admit=authz.prepare,
            evidence_groups=lambda ref, deadline: [],
            org_profiles=_StubProfiles(),
        )
        resp = handlers["/internal/v1/data/lookup-organizations"][1]({"query": "华为", "limit": 5}, 10.0)
        assert identity.calls == 1
        assert rights.status_calls == 1
        assert len(rights.confirm_calls) == 0
        resp.before_send(10.0)
        assert identity.calls == 2
        assert rights.status_calls == 2
        assert rights.confirm_calls == [expected_admitted]
        bm = resp.payload.get("brand_matches") or []
        assert len(bm) == 1 and bm[0]["notice_count"] == 9
        assert "public:scbid-zbxx" not in bm[0]["rights_tags"]


def test_wave15a_b_project_link_won_history_and_statistics_accuracy(plane):
    """Wave 15A/B: get_fact returns project_link; won_history/statistics reject candidates & attribute exact lot prices without _ meta leak."""
    import dataclasses
    import time
    from pathlib import Path
    from sqlalchemy import text
    from miaoqia import domain_intelligence, evidence
    from miaoqia.domain_intelligence.application import projects
    from miaoqia.evidence.replay import corpus_artifact
    from miaoqia.kernel import ids

    corpus_dir = Path(__file__).resolve().parents[4] / "packs/information_domains/procurement/corpus/official-building-tender-20261026"
    src = "official-qzygjy"
    art = dataclasses.replace(
        corpus_artifact(corpus_dir),
        source_id=src,
        source_key="w15a-gf-1",
        rights_tags=("public:" + src,),
    )
    with reqctx.use(reqctx.service("evidence-worker")), plane[0].tx() as conn:
        rev_id = plane[2].ingest(conn, art).revisions[0]
    rev = plane[3].extractions.revision(rev_id)
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        [f_ntc] = plane[3].materialize(conn, rev)
    proj_id = None
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        proj_id = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": f_ntc["id"]},
        ).scalar_one()

    q = domain_intelligence.queries(plane[1], provenance=evidence.source_requirements(plane[0]))
    handlers = routes(
        q,
        None,
        admit=_recording_auth([]) .prepare,
        evidence_groups=lambda ref, deadline: [],
    )
    user_ctx = reqctx.Context(reqctx.Principal("u_w15", "user"), "tnt_1", "cell", "interactive")
    dl = time.monotonic() + 10.0
    with reqctx.use(user_ctx):
        resp = handlers["/internal/v1/data/get-fact"][1](
            {"fact_id": f_ntc["id"], "basis": {"view": "current", "recorded_cutoff": None}, "version": None},
            dl,
        )
        resp.before_send(dl)
    assert resp.payload["project_link"] == {
        "project_id": proj_id,
        "stage": "announced",
        "notice_count": 1,
        "project_region": "330881",
        **(
            {"project_effective_amount_cny": resp.payload["project_link"]["project_effective_amount_cny"]}
            if "project_effective_amount_cny" in resp.payload["project_link"]
            else {}
        ),
    }

    # Wave 15B: OEM >1000 manufacturer crowding, candidate Rank-3 rejection, multi-lot award attribution (candidate at br_idx=0 + 2 single-winner lots),
    # award+contract dedup by procurement_project_id, and buyer spend fallback to award_amount_cny.
    t0 = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
    org_id = "org_01W15BBBBBBBBBBBBBBBBBBB01"
    profile = _FakeOrgProfile(
        profile_key="uscc:91110000W15BTEST01",
        identity_basis="uscc",
        display_name="中移建设测试有限公司",
        name_norm="中移建设测试有限公司",
        uscc="91110000W15BTEST01",
        source_coverage="public_procurement_notice",
        mention_count=1006,
        award_count=3,
        buyer_count=1,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=org_id,
        public_org_id=org_id,
    )
    mentions = [
        _FakeOrgMention(
            fact_id=f"ntc_MFR{i:023d}",
            fact_version=1,
            source_id=src,
            role="manufacturer",
            name_raw="中移建设测试有限公司",
            name_norm="中移建设测试有限公司",
            uscc="91110000W15BTEST01",
            evidence_ref=f"ev_M{i:024d}",
            field_path="/lots/0/items/0",
            observed_at=t0,
            recorded_at=t0,
        )
        for i in range(1000)
    ]
    f_cand_legacy = "ntc_CAND00000000000000000001"
    f_multi_aw = "ntc_MLAW00000000000000000002"
    f_dup_ctr = "ntc_CTR000000000000000000003"
    f_buyer_aw = "ntc_BYAW00000000000000000004"

    mentions.extend([
        # Legacy Rank-3 candidate consortium_member row MUST be rejected in won_history & reclassified in statistics.
        _FakeOrgMention(
            fact_id=f_cand_legacy, fact_version=1, source_id=src, role="consortium_member",
            name_raw="中移建设测试有限公司", name_norm="中移建设测试有限公司", uscc="91110000W15BTEST01",
            evidence_ref="ev_C1", field_path="/lots/0/bid_results/2/consortium_members/0",
            observed_at=t0, recorded_at=t0,
        ),
        # Multi-lot award: lot 0 has candidate at br_idx=0 and winner at br_idx=1 (price=200000); lot 1 has winner without price (lot_award_cny=300000);
        # lot 2 was won by competitor (400000); notice total award_amount_cny=900000 -> org won ONLY 200000+300000 = 500000.
        _FakeOrgMention(
            fact_id=f_multi_aw, fact_version=1, source_id=src, role="winner",
            name_raw="中移建设测试有限公司", name_norm="中移建设测试有限公司", uscc="91110000W15BTEST01",
            evidence_ref="ev_W1", field_path="/lots/0/bid_results/1/bidder",
            observed_at=t0, recorded_at=t0,
        ),
        _FakeOrgMention(
            fact_id=f_multi_aw, fact_version=1, source_id=src, role="winner",
            name_raw="中移建设测试有限公司", name_norm="中移建设测试有限公司", uscc="91110000W15BTEST01",
            evidence_ref="ev_W2", field_path="/lots/1/bid_results/0/bidder",
            observed_at=t0, recorded_at=t0,
        ),
        # Contract on SAME procurement_project_id as f_multi_aw -> must NOT double-count 500000.
        _FakeOrgMention(
            fact_id=f_dup_ctr, fact_version=1, source_id=src, role="supplier",
            name_raw="中移建设测试有限公司", name_norm="中移建设测试有限公司", uscc="91110000W15BTEST01",
            evidence_ref="ev_S1", field_path="/contract/supplier",
            observed_at=t0, recorded_at=t0,
        ),
        # Buyer notice without budget_cny but with award_amount_cny -> buyer spend fallback counts 150000.
        _FakeOrgMention(
            fact_id=f_buyer_aw, fact_version=1, source_id=src, role="buyer",
            name_raw="中移建设测试有限公司", name_norm="中移建设测试有限公司", uscc="91110000W15BTEST01",
            evidence_ref="ev_B1", field_path="/buyer",
            observed_at=t0, recorded_at=t0,
        ),
    ])

    fact_meta = {
        f_cand_legacy: {
            "source_id": src,
            "recorded_at": t0,
            "dto": {
                "title": "某候选人项目公示", "notice_type": "candidate", "published_at": "2026-11-01T08:00:00Z",
                "award_amount_cny": 8880000.0, "cluster_id": "pcl_c1",
                "_bid_results_meta": {"0:2": {"stage": "candidate", "is_winner": False, "result_kind": None, "price_cny": None}},
            },
        },
        f_multi_aw: {
            "source_id": src,
            "recorded_at": t0,
            "dto": {
                "title": "分标包多中标人项目结果公告", "notice_type": "award", "published_at": "2026-11-02T08:00:00Z",
                "procurement_project_id": "pp_01MULTI000000000000000001",
                "award_amount_cny": 900000.0, "cluster_id": "pcl_m1",
                "_notice_winner_count": 3,
                "_bid_results_meta": {
                    "0:0": {"stage": "candidate", "is_winner": False, "result_kind": None, "price_cny": 210000.0},
                    "0:1": {"stage": "award", "is_winner": True, "result_kind": None, "price_cny": 200000.0, "lot_winner_count": 1, "lot_award_cny": 200000.0},
                    "1:0": {"stage": "award", "is_winner": True, "result_kind": None, "price_cny": None, "lot_winner_count": 1, "lot_award_cny": 300000.0},
                    "2:0": {"stage": "award", "is_winner": True, "result_kind": None, "price_cny": 400000.0, "lot_winner_count": 1, "lot_award_cny": 400000.0},
                },
            },
        },
        f_dup_ctr: {
            "source_id": src,
            "recorded_at": t0,
            "dto": {
                "title": "分标包多中标人项目合同公告", "notice_type": "contract", "published_at": "2026-11-05T08:00:00Z",
                "procurement_project_id": "pp_01MULTI000000000000000001",
                "award_amount_cny": 500000.0, "_contract_amount_cny": 500000.0, "cluster_id": "pcl_ctr1",
            },
        },
        f_buyer_aw: {
            "source_id": src,
            "recorded_at": t0,
            "dto": {
                "title": "某单位采购结果公告", "notice_type": "award", "published_at": "2026-11-06T08:00:00Z",
                "procurement_project_id": "pp_01BUYER000000000000000001",
                "award_amount_cny": 150000.0, "cluster_id": "pcl_buy1",
            },
        },
    }
    for i in range(1000):
        fact_meta[f"ntc_MFR{i:023d}"] = {
            "source_id": src,
            "recorded_at": t0,
            "dto": {"title": f"MFR {i}", "notice_type": "award", "cluster_id": f"pcl_mfr_{i}"},
        }

    profiles_stub = _FakeOrgProfiles([profile], {"uscc:91110000W15BTEST01": {src}}, {"uscc:91110000W15BTEST01": mentions})
    dossier_handlers = routes(
        _OrgFacts(fact_meta, profiles_stub),
        None,
        admit=_recording_auth([]).prepare,
        evidence_groups=lambda ref, deadline: [],
        org_profiles=profiles_stub,
    )
    fn_sec = dossier_handlers["/internal/v1/data/get-organization-dossier"][1]
    dossier_ctx = reqctx.Context(reqctx.Principal("u_w15", "user"), "tnt_1", "cell", "interactive")
    dl2 = time.monotonic() + 10.0
    with reqctx.use(dossier_ctx):
        won_resp = fn_sec({"org_id": org_id, "section": "won_history", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl2)
        won_resp.before_send(dl2)
        stats_resp = fn_sec({"org_id": org_id, "section": "statistics", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl2)
        stats_resp.before_send(dl2)

    won_items = {it["notice_id"]: it for it in won_resp.payload["history_items"]}
    assert f_cand_legacy not in won_items
    assert won_items[f_multi_aw]["award_amount_cny"] == 500000.0
    assert "_bid_results_meta" not in won_items[f_multi_aw]

    st = stats_resp.payload["statistics"]
    assert st["candidate_count"] == 1
    assert st["roles_breakdown"].get("candidate") == 1
    assert st["total_award_cny"] == 500000.0
    assert st["total_budget_cny"] == 0.0
    assert "_bid_results_meta" not in str(stats_resp.payload)


def test_wave16c_consortium_dossier_reconciliation_and_tender_brands():
    """Wave 16C: consortium role/count attribution, 1:1 solo+consortium==total_award_cny, cluster amount preference, standalone award<->contract collapse, and tender brand fallback."""
    import time

    t0 = datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)
    src = "official-qzygjy"
    org_id = "org_01W16CCCCCCCCCCCCCCCCCCC01"
    profile = _FakeOrgProfile(
        profile_key="uscc:91110000W16CTEST01",
        identity_basis="uscc",
        display_name="华信联合建设股份有限公司",
        name_norm="华信联合建设股份有限公司",
        uscc="91110000W16CTEST01",
        source_coverage="public_procurement_notice",
        mention_count=5,
        award_count=4,
        buyer_count=0,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=org_id,
        public_org_id=org_id,
    )

    f_lead_aw = "ntc_W16CLEAD0000000000000001"
    f_mem_aw = "ntc_W16CMEM00000000000000002"
    f_solo_aw = "ntc_W16CSOLO0000000000000003"
    f_solo_ctr_amt = "ntc_W16CCTR00000000000000004"  # same cluster as f_solo_aw_no_amt -> must win cluster rep
    f_solo_aw_no_amt = "ntc_W16CAWNA0000000000000005"  # winner without amount on same cluster
    f_st_aw = "ntc_W16CSTAW0000000000000006"  # standalone award
    f_st_ctr = "ntc_W16CSTCT0000000000000007"  # standalone contract, <=1% amount + region + title Dice >= 0.65

    mentions = [
        _FakeOrgMention(
            fact_id=f_lead_aw, fact_version=1, source_id=src, role="winner",
            name_raw="华信联合建设股份有限公司", name_norm="华信联合建设股份有限公司", uscc="91110000W16CTEST01",
            evidence_ref="ev_01W16C00000000000000000001", field_path="/lots/0/bid_results/0/bidder",
            observed_at=t0, recorded_at=t0,
        ),
        _FakeOrgMention(
            fact_id=f_mem_aw, fact_version=1, source_id=src, role="consortium_member",
            name_raw="华信联合建设股份有限公司", name_norm="华信联合建设股份有限公司", uscc="91110000W16CTEST01",
            evidence_ref="ev_01W16C00000000000000000002", field_path="/lots/0/bid_results/0/consortium_members/0",
            observed_at=t0, recorded_at=t0,
        ),
        _FakeOrgMention(
            fact_id=f_solo_aw_no_amt, fact_version=1, source_id=src, role="winner",
            name_raw="华信联合建设股份有限公司", name_norm="华信联合建设股份有限公司", uscc="91110000W16CTEST01",
            evidence_ref="ev_01W16C00000000000000000003", field_path="/lots/0/bid_results/0/bidder",
            observed_at=t0, recorded_at=t0,
        ),
        _FakeOrgMention(
            fact_id=f_solo_ctr_amt, fact_version=1, source_id=src, role="supplier",
            name_raw="华信联合建设股份有限公司", name_norm="华信联合建设股份有限公司", uscc="91110000W16CTEST01",
            evidence_ref="ev_01W16C00000000000000000004", field_path="/contract/supplier",
            observed_at=t0, recorded_at=t0,
        ),
        _FakeOrgMention(
            fact_id=f_st_aw, fact_version=1, source_id=src, role="winner",
            name_raw="华信联合建设股份有限公司", name_norm="华信联合建设股份有限公司", uscc="91110000W16CTEST01",
            evidence_ref="ev_01W16C00000000000000000005", field_path="/lots/0/bid_results/0/bidder",
            observed_at=t0, recorded_at=t0,
        ),
        _FakeOrgMention(
            fact_id=f_st_ctr, fact_version=1, source_id=src, role="supplier",
            name_raw="华信联合建设股份有限公司", name_norm="华信联合建设股份有限公司", uscc="91110000W16CTEST01",
            evidence_ref="ev_01W16C00000000000000000006", field_path="/contract/supplier",
            observed_at=t0, recorded_at=t0,
        ),
    ]

    fact_meta = {
        f_lead_aw: {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "某市智慧交通监控中心建设中标公告", "notice_type": "award", "published_at": "2026-11-08T08:00:00Z",
                "procurement_project_id": "pp_01W16CLEAD00000000000001", "cluster_id": "pcl_w16c_lead",
                "award_amount_cny": 1200000.0, "region": "330100",
                "_bid_results_meta": {
                    "0:0": {"stage": "award", "is_winner": True, "result_kind": None, "price_cny": 1200000.0, "is_consortium": True, "consortium_member_count": 3},
                },
            },
        },
        f_mem_aw: {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "某医院医学影像中心改造中标公告", "notice_type": "award", "published_at": "2026-11-09T08:00:00Z",
                "procurement_project_id": "pp_01W16CMEM000000000000002", "cluster_id": "pcl_w16c_mem",
                "award_amount_cny": 800000.0, "region": "330100",
                "_bid_results_meta": {
                    "0:0": {"stage": "award", "is_winner": True, "result_kind": None, "price_cny": 800000.0, "is_consortium": True, "consortium_member_count": 2},
                },
            },
        },
        f_solo_aw_no_amt: {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "某园区配电设备采购结果公告", "notice_type": "award", "published_at": "2026-11-07T08:00:00Z",
                "procurement_project_id": "pp_01W16CSOLO00000000000003", "cluster_id": "pcl_w16c_solo",
                "region": "330100", "completeness_score": 50,
                "_bid_results_meta": {"0:0": {"stage": "award", "is_winner": True, "result_kind": None, "price_cny": None}},
            },
        },
        f_solo_ctr_amt: {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "某园区配电设备采购合同公告", "notice_type": "contract", "published_at": "2026-11-10T08:00:00Z",
                "procurement_project_id": "pp_01W16CSOLO00000000000003", "cluster_id": "pcl_w16c_solo",
                "award_amount_cny": 350000.0, "_contract_amount_cny": 350000.0, "region": "330100", "completeness_score": 10,
            },
        },
        f_st_aw: {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "某高校图书馆智能化弱电工程中标公告", "notice_type": "award", "published_at": "2026-11-01T08:00:00Z",
                "procurement_project_id": "pp_01W16CSTAW00000000000004", "cluster_id": "pcl_w16c_st_aw",
                "award_amount_cny": 500000.0, "region": "330100", "_core_title": "高校图书馆智能化弱电工程",
                "_bid_results_meta": {"0:0": {"stage": "award", "is_winner": True, "result_kind": None, "price_cny": 500000.0}},
            },
        },
        f_st_ctr: {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "某高校图书馆智能化弱电工程合同公告", "notice_type": "contract", "published_at": "2026-11-05T08:00:00Z",
                "procurement_project_id": "pp_01W16CSTCT00000000000005", "cluster_id": "pcl_w16c_st_ct",
                "award_amount_cny": 500000.0, "_contract_amount_cny": 500000.0, "region": "330100", "_core_title": "高校图书馆智能化弱电工程",
            },
        },
    }

    class _OrgFactsWithTenderBrands(_OrgFacts):
        def project_tender_brands_batch(self, project_ids, *, allowed_sources, recorded_cutoff=None, deadline=None):
            assert src in allowed_sources
            return {
                "pp_01W16CMEM000000000000002": ["GE", "迈瑞"],
            }

    profiles_stub = _FakeOrgProfiles([profile], {"uscc:91110000W16CTEST01": {src}}, {"uscc:91110000W16CTEST01": mentions})
    dossier_handlers = routes(
        _OrgFactsWithTenderBrands(fact_meta, profiles_stub),
        None,
        admit=_recording_auth([]).prepare,
        evidence_groups=lambda ref, deadline: [],
        org_profiles=profiles_stub,
    )
    fn_sec = dossier_handlers["/internal/v1/data/get-organization-dossier"][1]
    dossier_ctx = reqctx.Context(reqctx.Principal("u_w16c", "user"), "tnt_1", "cell", "interactive")
    dl = time.monotonic() + 10.0
    with reqctx.use(dossier_ctx):
        won_resp = fn_sec({"org_id": org_id, "section": "won_history", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl)
        won_resp.before_send(dl)
        stats_resp = fn_sec({"org_id": org_id, "section": "statistics", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl)
        stats_resp.before_send(dl)
        brands_resp = fn_sec({"org_id": org_id, "section": "supplied_brands", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl)
        brands_resp.before_send(dl)

    won_items = {it["notice_id"]: it for it in won_resp.payload["history_items"]}
    # 1. Consortium role & member count propagation
    assert won_items[f_lead_aw]["is_consortium"] is True
    assert won_items[f_lead_aw]["consortium_role"] == "lead"
    assert won_items[f_lead_aw]["consortium_member_count"] == 3
    assert won_items[f_mem_aw]["is_consortium"] is True
    assert won_items[f_mem_aw]["consortium_role"] == "member"
    assert won_items[f_mem_aw]["consortium_member_count"] == 2
    # 2. Cluster rep prefers entry WITH award_amount_cny over higher-completeness amount-less winner
    assert f_solo_ctr_amt in won_items and f_solo_aw_no_amt not in won_items
    assert won_items[f_solo_ctr_amt]["award_amount_cny"] == 350000.0
    # 3. Standalone award <-> contract <=1% amount + region + title Dice >= 0.65 collapses to award notice
    assert f_st_aw in won_items and f_st_ctr not in won_items
    # 4. 1:1 reconciliation: solo + consortium == total_award_cny == sum(won_history)
    expected_solo = 350000.0 + 500000.0
    expected_consortium = 1200000.0 + 800000.0
    st = stats_resp.payload["statistics"]
    assert st["solo_award_cny"] == expected_solo
    assert st["consortium_award_cny"] == expected_consortium
    assert st["total_award_cny"] == round(expected_solo + expected_consortium, 2)
    assert round(sum(float(it.get("award_amount_cny") or 0) for it in won_items.values()), 2) == st["total_award_cny"]
    # 5. Tender-brand fallback attributes GE & 迈瑞 to f_mem_aw's project
    brand_map = {b["brand"]: b for b in brands_resp.payload["supplied_brands"]}
    assert set(brand_map) == {"GE", "迈瑞"}
    assert brand_map["GE"]["sample_notice_id"] == f_mem_aw


def test_wave16e_multi_winner_supplied_brands_isolated_per_winner():
    """Wave 16E: in multi-winner awards with per-winner awarded_items brands, each winner sees only its own brands."""
    import time

    src = "shanghai-government-procurement"
    t0 = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    f_multi = "ntc_01W16EM0000000000000000001"
    pp_multi = "pp_01W16EM0000000000000000001"

    org_uih = "org_01W16E10000000000000000001"
    org_ge = "org_01W16E20000000000000000002"
    org_other = "org_01W16E30000000000000000003"

    fact_meta = {
        f_multi: {
            "source_id": src,
            "recorded_at": t0,
            "dto": {
                "title": "大型医用设备CT集中采购中标结果公告",
                "notice_type": "award",
                "published_at": "2026-12-10T08:00:00Z",
                "procurement_project_id": pp_multi,
                "cluster_id": "pcl_w16e_multi",
                "categories": ["medical_equipment"],
                "brands": ["联影", "GE"],
                "_notice_winner_count": 3,
                "_bid_results_meta": {
                    "0:0": {"stage": "award", "is_winner": True, "result_kind": "contract_award", "price_cny": 24700000.0, "brands": ["联影"]},
                    "0:1": {"stage": "award", "is_winner": True, "result_kind": "contract_award", "price_cny": 16950000.0, "brands": ["GE"]},
                    "0:2": {"stage": "award", "is_winner": True, "result_kind": "contract_award", "price_cny": 15775000.0},
                },
            },
        },
    }

    class _FactsMulti(_OrgFacts):
        def project_tender_brands_batch(self, project_ids, *, allowed_sources, recorded_cutoff=None, deadline=None):
            return {pp_multi: ["西门子"]}

    def _profile_and_mention(oid: str, name: str, idx: int):
        p = _FakeOrgProfile(
            profile_key=f"name:{name}", identity_basis="name_only", display_name=name,
            name_norm=name, uscc=None, source_coverage="public_procurement_notice",
            mention_count=1, award_count=1, buyer_count=0, first_seen_at=t0, last_seen_at=t0,
            linked_org_id=None, public_org_id=oid,
        )
        m = _FakeOrgMention(
            fact_id=f_multi, fact_version=1, source_id=src, role="winner",
            name_raw=name, name_norm=name, uscc=None,
            evidence_ref=f"ev_01W16EM000000000000000000{idx}",
            field_path=f"/lots/0/bid_results/{idx}/bidder",
            observed_at=t0, recorded_at=t0,
        )
        return p, m

    p_uih, m_uih = _profile_and_mention(org_uih, "上海联影医疗科技股份有限公司", 0)
    p_ge, m_ge = _profile_and_mention(org_ge, "通用电气医疗系统贸易发展(上海)有限公司", 1)
    p_oth, m_oth = _profile_and_mention(org_other, "某第三方代理商有限公司", 2)

    profiles_stub = _FakeOrgProfiles(
        [p_uih, p_ge, p_oth],
        {
            p_uih.profile_key: {src},
            p_ge.profile_key: {src},
            p_oth.profile_key: {src},
        },
        {
            p_uih.profile_key: [m_uih],
            p_ge.profile_key: [m_ge],
            p_oth.profile_key: [m_oth],
        },
    )
    handlers = routes(
        _FactsMulti(fact_meta, profiles_stub),
        None,
        admit=_recording_auth([]).prepare,
        evidence_groups=lambda ref, deadline: [],
        org_profiles=profiles_stub,
    )
    fn_sec = handlers["/internal/v1/data/get-organization-dossier"][1]
    ctx = reqctx.Context(reqctx.Principal("u_w16e", "user"), "tnt_1", "cell", "interactive")
    dl = time.monotonic() + 10.0

    with reqctx.use(ctx):
        r_uih = fn_sec({"org_id": org_uih, "section": "supplied_brands", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl)
        r_ge = fn_sec({"org_id": org_ge, "section": "supplied_brands", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl)
        r_oth = fn_sec({"org_id": org_other, "section": "supplied_brands", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl)

    assert [b["brand"] for b in r_uih.payload["supplied_brands"]] == ["联影"]
    assert [b["brand"] for b in r_ge.payload["supplied_brands"]] == ["GE"]
    assert r_oth.payload["supplied_brands"] == []


def test_wave17a_statistics_total_budget_excludes_agency_and_awards():
    """Wave 17A: buyer statistics.total_budget_cny must sum tender budgets from buyer/project_owner only, deduplicated by pp_id, never agency or award-only fallback."""
    import time

    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    src = "official-ahggzy"
    org_id = "org_01W17ABADGET00000000000001"
    profile = _FakeOrgProfile(
        profile_key=f"name:某医院", identity_basis="name_only", display_name="某医院",
        name_norm="某医院", uscc=None, source_coverage="public_procurement_notice",
        mention_count=4, award_count=0, buyer_count=3, first_seen_at=t0, last_seen_at=t0,
        linked_org_id=None, public_org_id=org_id,
    )
    mentions = [
        _FakeOrgMention(
            fact_id="ntc_01W17AB00000000000000001", fact_version=1, source_id=src, role="buyer",
            name_raw="某医院", name_norm="某医院", uscc=None, evidence_ref="ev_01W17AB00000000000000001",
            field_path="/buyer", observed_at=t0, recorded_at=t0,
        ),
        _FakeOrgMention(
            fact_id="ntc_01W17AB00000000000000002", fact_version=1, source_id=src, role="buyer",
            name_raw="某医院", name_norm="某医院", uscc=None, evidence_ref="ev_01W17AB00000000000000002",
            field_path="/buyer", observed_at=t0, recorded_at=t0,
        ),
        _FakeOrgMention(
            fact_id="ntc_01W17AB00000000000000003", fact_version=1, source_id=src, role="buyer",
            name_raw="某医院", name_norm="某医院", uscc=None, evidence_ref="ev_01W17AB00000000000000003",
            field_path="/buyer", observed_at=t0, recorded_at=t0,
        ),
        _FakeOrgMention(
            fact_id="ntc_01W17AB00000000000000004", fact_version=1, source_id=src, role="agency",
            name_raw="某医院", name_norm="某医院", uscc=None, evidence_ref="ev_01W17AB00000000000000004",
            field_path="/agency", observed_at=t0, recorded_at=t0,
        ),
    ]
    fact_meta = {
        "ntc_01W17AB00000000000000001": {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "超声设备招标公告", "notice_type": "tender", "published_at": "2026-12-01T08:00:00Z",
                "procurement_project_id": "pp_01W17AB00000000000000001", "cluster_id": "pcl_w17a_1",
                "budget_cny": 1000000.0,
            },
        },
        # Duplicate cluster/sibling notice for same pp_id must not double-count budget_cny
        "ntc_01W17AB00000000000000002": {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "超声设备招标更正公告", "notice_type": "amendment", "published_at": "2026-12-02T08:00:00Z",
                "procurement_project_id": "pp_01W17AB00000000000000001", "cluster_id": "pcl_w17a_2",
                "budget_cny": 1000000.0,
            },
        },
        # Outcome notice without budget_cny must not fall back into total_budget_cny
        "ntc_01W17AB00000000000000003": {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "核磁采购中标公告", "notice_type": "award", "published_at": "2026-12-03T08:00:00Z",
                "procurement_project_id": "pp_01W17AB00000000000000003", "cluster_id": "pcl_w17a_3",
                "award_amount_cny": 8000000.0, "effective_amount_cny": 8000000.0,
            },
        },
        # Agency role must never count toward buyer total_budget_cny
        "ntc_01W17AB00000000000000004": {
            "source_id": src, "recorded_at": t0,
            "dto": {
                "title": "代理项目招标公告", "notice_type": "tender", "published_at": "2026-12-04T08:00:00Z",
                "procurement_project_id": "pp_01W17AB00000000000000004", "cluster_id": "pcl_w17a_4",
                "budget_cny": 5000000.0,
            },
        },
    }
    profiles_stub = _FakeOrgProfiles([profile], {profile.profile_key: {src}}, {profile.profile_key: mentions})
    handlers = routes(_OrgFacts(fact_meta, profiles_stub), None, admit=_recording_auth([]).prepare, evidence_groups=lambda r, d: [], org_profiles=profiles_stub)
    fn_sec = handlers["/internal/v1/data/get-organization-dossier"][1]
    ctx = reqctx.Context(reqctx.Principal("u_w17a", "user"), "tnt_1", "cell", "interactive")
    with reqctx.use(ctx):
        res = fn_sec({"org_id": org_id, "section": "statistics", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, time.monotonic() + 10.0)
    assert res.payload["statistics"]["total_budget_cny"] == 1000000.0


def test_wave17b1_non_consortium_multi_winner_is_consortium_false():
    """Wave 17B-1: org_mention_facts_batch marks plain multi-winner strings is_consortium=False when no consortium cue/members exist."""
    from contextlib import contextmanager
    from miaoqia.domain_intelligence.application.queries import Queries

    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    prov = {"evidence_ref": "ev_01W17B10000000000000000001", "confidence": 0.95, "method": "rule"}
    ntc_fw = "ntc_01W17B10000000000000000001"
    ntc_c = "ntc_01W17B10000000000000000002"
    rows = [
        {
            "fact_id": ntc_fw, "source_id": "csg-bidding", "fact_version": 1, "recorded_at": t0,
            "content": {
                "id": ntc_fw, "version": 1, "notice_type": "award", "title": {"value": "框架采购中标结果公告"},
                "lots": [{"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "华为技术有限公司；联想（北京）有限公司", "prov": prov}}]}],
            },
            "project_id": None, "cur_published_at": None, "cur_pub_src": None, "cur_pub_est": None,
            "cur_first_obs": None, "cluster_id": None, "source_tier": None, "is_content_dup": None, "completeness_score": None,
        },
        {
            "fact_id": ntc_c, "source_id": "official-ahggzy", "fact_version": 1, "recorded_at": t0,
            "content": {
                "id": ntc_c, "version": 1, "notice_type": "award", "title": {"value": "EPC中标结果公告"},
                "lots": [{"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "牵头人：甲公司（成员：乙公司）", "prov": prov}}]}],
            },
            "project_id": None, "cur_published_at": None, "cur_pub_src": None, "cur_pub_est": None,
            "cur_first_obs": None, "cluster_id": None, "source_tier": None, "is_content_dup": None, "completeness_score": None,
        },
    ]

    class _Res:
        def __init__(self, scalar=None, items=()):
            self._scalar = scalar
            self._items = list(items)
        def scalar_one(self):
            return self._scalar
        def mappings(self):
            return self
        def all(self):
            return self._items

    class _FakeConn:
        def execute(self, stmt, params=None):
            sql = str(stmt)
            if "to_regclass" in sql:
                return _Res(scalar=None)
            if "FROM targets t" in sql:
                return _Res(items=rows)
            return _Res()

    class _FakeDb:
        @contextmanager
        def tx(self, deadline=None):
            yield _FakeConn()

    q = Queries(_FakeDb())
    ctx = reqctx.Context(reqctx.Principal("u_w17b1", "user"), "tnt_1", "cell", "interactive")
    with reqctx.use(ctx):
        meta = q.org_mention_facts_batch(
            [(ntc_fw, 1), (ntc_c, 1)],
            allowed_sources=frozenset({"csg-bidding", "official-ahggzy"}),
        )
    assert meta[ntc_fw]["_bid_results_meta"]["0:0"]["is_consortium"] is False
    assert meta[ntc_c]["_bid_results_meta"]["0:0"]["is_consortium"] is True
    assert meta[ntc_c]["_bid_results_meta"]["0:0"]["consortium_member_count"] == 2


def test_wave17c1_lookup_organizations_resorts_after_sibling_consolidation_and_prefix_tiers():
    """Wave 17C-1: lookup_organizations consolidates siblings across all fetched candidates and re-sorts before slicing."""
    from miaoqia.domain_intelligence.application.read_transport import routes
    from miaoqia.domain_intelligence.api import Facts
    from miaoqia.entity_graph.api.procurement_mentions import PublicOrgProfile

    t_old = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)
    # Candidate order from SQL before sibling consolidation:
    # 1. unrelated Tier-3 '湖北迈瑞格科技发展有限公司' (uscc, 3 awards)
    # 2. Tier-1 exact '深圳迈瑞生物医疗电子股份有限公司' (uscc sibling with only 1 award, paired with name_only sibling with 10 awards!)
    p_noise = PublicOrgProfile(
        profile_key="uscc:91420100MA4W17C1XX",
        identity_basis="uscc",
        display_name="湖北迈瑞格科技发展有限公司",
        name_norm="湖北迈瑞格科技发展有限公司",
        uscc="91420100MA4W17C1XX",
        source_coverage=1,
        mention_count=2,
        award_count=2,
        buyer_count=0,
        first_seen_at=t_old,
        last_seen_at=t_new,
        linked_org_id=None,
        public_org_id="org_01W17C10000000000000000001",
    )
    p_mindray_u = PublicOrgProfile(
        profile_key="uscc:914403007084678371",
        identity_basis="uscc",
        display_name="深圳迈瑞生物医疗电子股份有限公司",
        name_norm="深圳迈瑞生物医疗电子股份有限公司",
        uscc="914403007084678371",
        source_coverage=1,
        mention_count=2,
        award_count=1,
        buyer_count=0,
        first_seen_at=t_old,
        last_seen_at=t_old,
        linked_org_id=None,
        public_org_id="org_01W17C10000000000000000002",
    )
    p_mindray_n = PublicOrgProfile(
        profile_key="name:深圳迈瑞生物医疗电子股份有限公司",
        identity_basis="name_only",
        display_name="深圳迈瑞生物医疗电子股份有限公司",
        name_norm="深圳迈瑞生物医疗电子股份有限公司",
        uscc=None,
        source_coverage=1,
        mention_count=12,
        award_count=10,
        buyer_count=0,
        first_seen_at=t_old,
        last_seen_at=t_new,
        linked_org_id=None,
        public_org_id="org_01W17C10000000000000000003",
    )
    # 3. Two same-tier substring candidates where the second consolidates to higher award_count (11 > 3)
    p_sub_low = PublicOrgProfile(
        profile_key="uscc:91340100MA2W17C101",
        identity_basis="uscc",
        display_name="合肥迈瑞德科技有限公司",
        name_norm="合肥迈瑞德科技有限公司",
        uscc="91340100MA2W17C101",
        source_coverage=1,
        mention_count=3,
        award_count=3,
        buyer_count=0,
        first_seen_at=t_old,
        last_seen_at=t_new,
        linked_org_id=None,
        public_org_id="org_01W17C10000000000000000004",
    )
    p_sub_high_u = PublicOrgProfile(
        profile_key="uscc:91340100MA2W17C102",
        identity_basis="uscc",
        display_name="安徽迈瑞思仪器有限公司",
        name_norm="安徽迈瑞思仪器有限公司",
        uscc="91340100MA2W17C102",
        source_coverage=1,
        mention_count=1,
        award_count=1,
        buyer_count=0,
        first_seen_at=t_old,
        last_seen_at=t_old,
        linked_org_id=None,
        public_org_id="org_01W17C10000000000000000005",
    )
    p_sub_high_n = PublicOrgProfile(
        profile_key="name:安徽迈瑞思仪器有限公司",
        identity_basis="name_only",
        display_name="安徽迈瑞思仪器有限公司",
        name_norm="安徽迈瑞思仪器有限公司",
        uscc=None,
        source_coverage=1,
        mention_count=15,
        award_count=10,
        buyer_count=0,
        first_seen_at=t_old,
        last_seen_at=t_new,
        linked_org_id=None,
        public_org_id="org_01W17C10000000000000000006",
    )

    class _StubProfiles:
        def lookup_profiles_with_siblings(self, **kwargs):
            # Intentionally return unsorted / SQL-unmerged order so read_transport consolidation + re-sort must fix it.
            return (
                [
                    (p_noise, {"zhejiang-zcy"}),
                    (p_sub_low, {"zhejiang-zcy"}),
                    (p_sub_high_u, {"zhejiang-zcy"}),
                    (p_mindray_u, {"zhejiang-zcy"}),
                ],
                {
                    p_mindray_u.profile_key: (p_mindray_n, {"zhejiang-zcy"}),
                    p_sub_high_u.profile_key: (p_sub_high_n, {"zhejiang-zcy"}),
                },
            )

        def count_role_facts(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
            return 0

        def profiles_roles_batch(self, profiles, *, allowed_sources, deadline=None):
            return {p.profile_key: set() for p in profiles}

    class _EmptyBrandFacts(Facts):
        def brand_matches_summary(self, terms, *, limit=5, deadline=None):
            return []

        def org_award_and_buyer_counts_batch(self, org_id_groups, *, allowed_sources, deadline=None):
            cnt_map = {
                p_noise.public_org_id: (2, 0),
                p_mindray_u.public_org_id: (11, 0),
                p_sub_low.public_org_id: (3, 0),
                p_sub_high_u.public_org_id: (11, 0),
            }
            return {cid: cnt_map.get(cid, (0, 0)) for cid in org_id_groups}

    ctx = reqctx.Context(reqctx.Principal("u_w17c1", "user"), "tnt_1", "cell", "interactive")
    handlers = routes(
        _EmptyBrandFacts(),
        None,
        admit=lambda op, sources, deadline, current_verified=False: (lambda d: None),
        evidence_groups=lambda ref, deadline: [],
        org_profiles=_StubProfiles(),
    )
    with reqctx.use(ctx):
        resp = handlers["/internal/v1/data/lookup-organizations"][1]({"query": "迈瑞", "limit": 3}, 10.0)
    got_names = [it["name"] for it in resp.payload["items"]]
    assert got_names == [
        "深圳迈瑞生物医疗电子股份有限公司",
        "安徽迈瑞思仪器有限公司",
        "合肥迈瑞德科技有限公司",
    ], resp.payload["items"]
    assert resp.payload["items"][0]["award_count"] == 11
    assert resp.payload["items"][1]["award_count"] == 11


def test_wave17c2_oem_supplied_brands_direct_fallback_consortium_pro_rata_and_uscc_ev():
    """Wave 17C-2: OEM own-brand direct fallback, fail-closed channel rollup, historical isolation, consortium pro-rata, and USCC ev_* grounding."""
    import time
    from miaoqia.domain_intelligence.application.read_transport import routes

    t0 = datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)
    src_direct = "shanghai-zfcg"
    src_ch_ok = "zhejiang-zcy"
    src_ch_bad = "unadmitted-portal"
    org_uih = "org_01W17C20EM0000000000000001"
    uscc_uih = "913101145852509248"
    ev_direct = "ev_01W17C20000000000000000001"
    ev_uscc = "ev_01W17C20000000000000000002"
    ev_consort = "ev_01W17C20000000000000000003"
    ev_ch_ok = "ev_01W17C20000000000000000004"
    ev_ch_bad = "ev_01W17C20000000000000000005"
    ntc_direct = "ntc_01W17C20000000000000000001"
    ntc_consort = "ntc_01W17C20000000000000000002"
    ntc_ch_ok = "ntc_01W17C20000000000000000003"
    ntc_ch_bad = "ntc_01W17C20000000000000000004"

    p_uih = _FakeOrgProfile(
        profile_key=f"uscc:{uscc_uih}",
        identity_basis="uscc",
        display_name="上海联影医疗科技股份有限公司",
        name_norm="上海联影医疗科技股份有限公司",
        uscc=uscc_uih,
        source_coverage="public_procurement_notice",
        mention_count=2,
        award_count=2,
        buyer_count=0,
        first_seen_at=t0,
        last_seen_at=t1,
        linked_org_id=None,
        public_org_id=org_uih,
    )
    mentions = [
        _FakeOrgMention(
            fact_id=ntc_direct, fact_version=1, source_id=src_direct, role="winner",
            name_raw="上海联影医疗科技股份有限公司", name_norm="上海联影医疗科技股份有限公司",
            uscc=uscc_uih, evidence_ref=ev_direct, field_path="/lots/0/bid_results/0/bidder",
            observed_at=t1, recorded_at=t1,
        ),
        _FakeOrgMention(
            fact_id=ntc_consort, fact_version=1, source_id=src_direct, role="winner",
            name_raw="上海联影医疗科技股份有限公司", name_norm="上海联影医疗科技股份有限公司",
            uscc=uscc_uih, evidence_ref=ev_consort, field_path="/lots/0/bid_results/0/bidder",
            observed_at=t0, recorded_at=t0,
        ),
    ]
    fact_meta = {
        # Title omits brand "联影" intentionally to exercise OEM own-brand direct fallback
        ntc_direct: {
            "source_id": src_direct,
            "recorded_at": t1,
            "dto": {
                "title": "某三甲医院5.0T超高场临床科研磁共振系统采购中标结果公告",
                "notice_type": "award",
                "published_at": "2026-12-05T08:00:00Z",
                "procurement_project_id": "pp_01W17C20000000000000000001",
                "cluster_id": "pcl_w17c2_1",
                "award_amount_cny": 47860000.0,
                "effective_amount_cny": 47860000.0,
                "categories": ["medical_equipment"],
                "_uscc_evidence_refs": {uscc_uih: ev_uscc},
                "_bid_results_meta": {
                    "0:0": {"stage": "award", "is_winner": True, "result_kind": "contract_award", "price_cny": 47860000.0, "is_consortium": False},
                },
            },
        },
        ntc_consort: {
            "source_id": src_direct,
            "recorded_at": t0,
            "dto": {
                "title": "某区域影像中心联合体设备采购中标公告",
                "notice_type": "award",
                "published_at": "2026-11-10T08:00:00Z",
                "procurement_project_id": "pp_01W17C20000000000000000002",
                "cluster_id": "pcl_w17c2_2",
                "award_amount_cny": 10000000.0,
                "effective_amount_cny": 10000000.0,
                "categories": ["medical_equipment"],
                "_uscc_evidence_refs": {uscc_uih: ev_uscc},
                "_bid_results_meta": {
                    "0:0": {"stage": "award", "is_winner": True, "result_kind": "contract_award", "price_cny": 10000000.0, "is_consortium": True, "consortium_member_count": 2},
                },
            },
        },
    }

    class _OEMFacts(_OrgFacts):
        def brand_channel_summary(self, brands, *, exclude_fact_ids=(), deadline=None):
            assert list(brands) == ["联影"]
            assert ntc_direct in exclude_fact_ids
            assert ntc_consort in exclude_fact_ids
            return [
                {
                    "brand": "联影",
                    "source_id": src_ch_ok,
                    "notice_count": 3,
                    "latest_at": datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc),
                    "sample_notice_id": ntc_ch_ok,
                    "sample_evidence_ref": ev_ch_ok,
                    "categories": ["medical_equipment"],
                },
                {
                    "brand": "联影",
                    "source_id": src_ch_bad,
                    "notice_count": 99,
                    "latest_at": datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc),
                    "sample_notice_id": ntc_ch_bad,
                    "sample_evidence_ref": ev_ch_bad,
                    "categories": ["medical_equipment"],
                },
            ]

    confirmed_batches: list[list[str]] = []

    def _admit_with_denial(op, sources, deadline, current_verified=False):
        srcs = sorted(s["source_id"] if isinstance(s, dict) else s for s in sources)
        if src_ch_bad in srcs:
            raise PermissionError("denied")
        confirmed_batches.append(srcs)
        return lambda rem: None

    profiles_stub = _FakeOrgProfiles([p_uih], {p_uih.profile_key: {src_direct}}, {p_uih.profile_key: mentions})
    handlers = routes(
        _OEMFacts(fact_meta, profiles_stub),
        None,
        admit=_admit_with_denial,
        evidence_groups=lambda ref, deadline: [],
        org_profiles=profiles_stub,
    )
    fn_sec = handlers["/internal/v1/data/get-organization-dossier"][1]
    ctx = reqctx.Context(reqctx.Principal("u_w17c2", "user"), "tnt_1", "cell", "interactive")
    dl = time.monotonic() + 10.0

    with reqctx.use(ctx):
        res_brands = fn_sec({"org_id": org_uih, "section": "supplied_brands", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl)
        res_brands.before_send(10.0)
        res_hist = fn_sec({"org_id": org_uih, "section": "supplied_brands", "basis": {"view": "known_at", "recorded_cutoff": "2026-12-06T00:00:00Z"}, "limit": 20}, dl)
        res_stats = fn_sec({"org_id": org_uih, "section": "statistics", "basis": {"view": "current", "recorded_cutoff": None}, "limit": 20}, dl)

    sb = res_brands.payload["supplied_brands"]
    assert len(sb) == 1
    assert sb[0]["brand"] == "联影"
    assert sb[0]["direct_notice_count"] == 2
    assert sb[0]["channel_notice_count"] == 3
    assert sb[0]["notice_count"] == 5
    assert sb[0]["attribution_mode"] == "direct_and_channel"
    assert sb[0]["sample_notice_id"] == ntc_ch_ok
    assert sb[0]["sample_evidence_ref"] == ev_ch_ok
    assert f"public:{src_ch_bad}" not in res_brands.payload["rights_tags"]
    assert f"public:{src_ch_ok}" in res_brands.payload["rights_tags"]
    assert [src_ch_ok] in confirmed_batches

    # Historical known_at must NOT include oem_channel rollup
    sb_hist = res_hist.payload["supplied_brands"]
    assert len(sb_hist) == 1 and sb_hist[0]["attribution_mode"] == "direct" and sb_hist[0]["notice_count"] == 2

    # Statistics: consortium pro-rata & grounded USCC evidence_ref
    assert res_stats.payload["uscc_evidence_ref"] == ev_uscc
    st = res_stats.payload["statistics"]
    assert st["solo_award_cny"] == 47860000.0
    assert st["consortium_award_cny"] == 10000000.0
    assert st["consortium_award_pro_rata_cny"] == 5000000.0
    assert st["consortium_attribution_mode"] == "full_contract_value"


def test_wave17c2_real_pg_brand_channel_summary_and_uscc_ev(plane):
    """Wave 17C-2: real-PG verification of Queries.brand_channel_summary & org_mention_facts_batch USCC evidence grounding."""
    from sqlalchemy import text
    from miaoqia.domain_intelligence.application.queries import Queries

    _, dom_db, _, _, _ = plane
    src = "zhejiang-zcy"
    now = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    f_direct = "ntc_01W17C2PG00000000000000001"
    f_ch_contract = "ntc_01W17C2PG00000000000000002"
    f_ch_tender = "ntc_01W17C2PG00000000000000003"
    ev_brand = "ev_01W17C2PG00000000000000002"
    ev_uscc = "ev_01W17C2PG00000000000000009"
    uscc_val = "913101145852509248"

    content_direct = {
        "id": f_direct,
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "classification": "public",
        "rights_tags": [f"public:{src}"],
        "notice_type": "award",
        "title": {"value": "联影5.0T磁共振直投中标公告", "prov": {"evidence_ref": "ev_01W17C2PG00000000000000001", "method": "rule", "confidence": 0.9}},
        "buyer": {"name_raw": "某市人民医院", "uscc": uscc_val, "prov": {"evidence_ref": "ev_01W17C2PG00000000000000008", "method": "rule", "confidence": 0.9}, "uscc_prov": {"evidence_ref": ev_uscc, "method": "rule", "confidence": 0.95}},
        "observed_at": now.isoformat().replace("+00:00", "Z"),
        "recorded_at": now.isoformat().replace("+00:00", "Z"),
    }
    content_contract = {
        "id": f_ch_contract,
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "classification": "public",
        "rights_tags": [f"public:{src}"],
        "notice_type": "contract",
        "title": {"value": "代理商联影CT合同公告", "prov": {"evidence_ref": "ev_01W17C2PG00000000000000003", "method": "rule", "confidence": 0.9}},
        "contract": {
            "supplier": {"name_raw": "杭州某经销商有限公司", "prov": {"evidence_ref": "ev_01W17C2PG00000000000000004", "method": "rule", "confidence": 0.9}},
            "items": [{
                "name": {"value": "联影螺旋CT", "prov": {"evidence_ref": "ev_01W17C2PG00000000000000005", "method": "rule", "confidence": 0.9}},
                "brand": {"value": "联影", "prov": {"evidence_ref": ev_brand, "method": "rule", "confidence": 0.95}},
            }],
        },
        "observed_at": now.isoformat().replace("+00:00", "Z"),
        "recorded_at": now.isoformat().replace("+00:00", "Z"),
    }
    content_tender = {
        "id": f_ch_tender,
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "classification": "public",
        "rights_tags": [f"public:{src}"],
        "notice_type": "tender",
        "title": {"value": "联影设备招标公告（非成交）", "prov": {"evidence_ref": "ev_01W17C2PG00000000000000006", "method": "rule", "confidence": 0.9}},
        "observed_at": now.isoformat().replace("+00:00", "Z"),
        "recorded_at": now.isoformat().replace("+00:00", "Z"),
    }

    import json
    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        for idx, (fid, nt, payload) in enumerate((
            (f_direct, "award", content_direct),
            (f_ch_contract, "contract", content_contract),
            (f_ch_tender, "tender", content_tender),
        ), start=1):
            conn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version, created_at)
                    VALUES (:id, 'INF-PROC', 'tendering.notice', :src, :skey, 0, 1, :ts)
                """),
                {"id": fid, "src": src, "skey": fid, "ts": now},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_versions (
                        fact_id, version, content, value_hash, schema_version,
                        snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at
                    ) VALUES (
                        :fid, 1, CAST(:content AS jsonb), :vhash, '1.0.0',
                        :sref, :rref, '["title"]'::jsonb, CAST(:rtags AS jsonb), :ts, :ts
                    )
                """),
                {
                    "fid": fid,
                    "content": json.dumps(payload),
                    "vhash": f"sha256:{idx:064x}",
                    "sref": f"snp_01W17C2PG0000000000000000{idx}",
                    "rref": f"exr_01W17C2PG0000000000000000{idx}",
                    "rtags": json.dumps([f"public:{src}"]),
                    "ts": now,
                },
            )
            conn.execute(
                text("""
                    INSERT INTO dom_proc_notices_current (
                        fact_id, current_version, source_id, notice_type, title,
                        published_at, observed_at, recorded_at,
                        published_at_source, published_at_estimated, first_observed_at,
                        categories, brands
                    ) VALUES (
                        :fid, 1, :src, :nt, :title,
                        :ts, :ts, :ts, 'notice_body', false, :ts,
                        ARRAY['medical_equipment']::text[], ARRAY['联影']::text[]
                    )
                """),
                {"fid": fid, "src": src, "nt": nt, "title": payload["title"]["value"], "ts": now},
            )

    q = Queries(dom_db, allowed=lambda *args: True)
    ctx = reqctx.Context(reqctx.Principal("u_w17c2_pg", "user"), "tnt_1", "cell", "interactive")
    with reqctx.use(ctx):
        rows = q.brand_channel_summary(["联影"], exclude_fact_ids=[f_direct])
        batch = q.org_mention_facts_batch([(f_direct, 1)], allowed_sources=frozenset({src}))

    assert len(rows) == 1
    assert rows[0]["sample_notice_id"] == f_ch_contract
    assert rows[0]["notice_count"] == 1  # Excludes f_direct and tender notice f_ch_tender
    assert rows[0]["sample_evidence_ref"] == ev_brand
    assert batch[f_direct]["_uscc_evidence_refs"][uscc_val] == ev_uscc


def test_wave17e_cross_portal_project_link_admission_in_get_fact_and_batch():
    """Wave 17E: get_fact & get_facts_batch admit extra public sources on cross-portal pp_* and omit on denial."""
    from miaoqia.domain_intelligence.api import Basis

    class CrossFacts(Facts):
        def prepare_read(self, select, *, deadline=None):
            return FactRead(Basis("current"), {"id": "ntc_00000000000000000000000001", "version": 1, "rights_tags": ["public:portal-a"]}), (GROUP,)

        def project_link_sources_batch(self, items, *, deadline=None):
            return {"portal-a", "portal-b"}

        def project_links_batch(self, items, *, approved_sources=None, deadline=None):
            if approved_sources is None or "portal-b" not in approved_sources:
                return {}
            return {
                f["id"]: {"project_id": "pp_00000000000000000000000002", "stage": "awarded", "notice_count": 2}
                for f in items
            }

        def prepare_facts_batch_bundle(self, items, *, deadline=None):
            loaded = [
                ({"id": fid, "version": ver, "rights_tags": ["public:portal-a"]}, [{"source_id": "portal-a", "tags": ["public:portal-a"]}])
                for fid, ver in items
            ]
            return loaded, set(), {"portal-a", "portal-b"}, {}

        def resolve_facts_batch_extras(
            self,
            items,
            *,
            approved_sources=frozenset(),
            need_project_links=True,
            need_clusters=True,
            deadline=None,
        ):
            if "portal-b" not in approved_sources:
                return {}, {}
            links = {
                f["id"]: {"project_id": "pp_00000000000000000000000002", "stage": "awarded", "notice_count": 2}
                for f in items
            }
            return links, {}

    confirmed_sids: list[str] = []

    def _admit(denied: set[str]):
        def admit(operation, inputs, deadline):
            sids = [g["source_id"] if isinstance(g, dict) else g.source_id for g in inputs]
            if any(s in denied for s in sids):
                raise PermissionError("denied")
            return lambda remaining, _s=sids: confirmed_sids.extend(_s)

        return admit

    ctx = reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")
    basis = {"view": "current", "recorded_cutoff": None}

    # 1. Both portal-a and portal-b admitted -> get_fact & get_facts_batch attach unified project_link and confirm portal-b
    h_allow = routes(CrossFacts(), Evidence(), admit=_admit(set()), evidence_groups=lambda ref, deadline: INPUTS)
    _, fn_get = h_allow["/internal/v1/data/get-fact"]
    _, fn_batch = h_allow["/internal/v1/data/get-facts-batch"]
    with reqctx.use(ctx):
        r_single = fn_get({"fact_id": "ntc_00000000000000000000000001", "basis": basis, "version": None}, 10.0)
        r_single.before_send(10.0)
        r_batch = fn_batch({"basis": basis, "items": [{"fact_id": "ntc_00000000000000000000000001", "version": 1}]}, 10.0)
        r_batch.before_send(10.0)
    assert r_single.payload["project_link"]["project_id"] == "pp_00000000000000000000000002"
    assert r_batch.payload["project_links"]["ntc_00000000000000000000000001"]["project_id"] == "pp_00000000000000000000000002"
    assert confirmed_sids.count("portal-b") >= 2

    # 2. portal-b denied -> notice still returns cleanly without leaking project_link
    h_deny = routes(CrossFacts(), Evidence(), admit=_admit({"portal-b"}), evidence_groups=lambda ref, deadline: INPUTS)
    _, fn_get_d = h_deny["/internal/v1/data/get-fact"]
    _, fn_batch_d = h_deny["/internal/v1/data/get-facts-batch"]
    with reqctx.use(ctx):
        r_single_d = fn_get_d({"fact_id": "ntc_00000000000000000000000001", "basis": basis, "version": None}, 10.0)
        r_batch_d = fn_batch_d({"basis": basis, "items": [{"fact_id": "ntc_00000000000000000000000001", "version": 1}]}, 10.0)
    assert "project_link" not in r_single_d.payload
    assert "project_links" not in r_batch_d.payload


def test_wave18a4_lookup_statistics_won_history_exact_reconciliation():
    """Wave 18A.4: lookup.award_count == statistics.award_count == len(won_history) across multi-lot, consortium, supplier & cluster dups."""
    t0 = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)
    uscc = "914403001922038216"
    name = "华为技术有限公司"
    org_id = "org_01W18A4HWAWE10000000000001"
    # Intentionally polluted materialized counts (e.g. 8 raw lot mentions, 0 consortium/supplier)
    prof = _FakeOrgProfile(
        profile_key=f"uscc:{uscc}",
        identity_basis="uscc",
        display_name=name,
        name_norm=name,
        uscc=uscc,
        source_coverage="public_procurement_notice",
        mention_count=10,
        award_count=8,
        buyer_count=0,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=None,
        public_org_id=org_id,
    )
    f_multi_lot = "ntc_01W18A40000000000000000001"
    f_cons = "ntc_01W18A40000000000000000002"
    f_sup = "ntc_01W18A40000000000000000003"
    ev = "ev_01W18A40000000000000000001"
    mentions = [
        _FakeOrgMention(f_multi_lot, 1, "src-1", "winner", name, name, uscc, ev, f"/lots/{i}/bid_results/0/bidder", t0, t0)
        for i in range(8)
    ] + [
        _FakeOrgMention(f_cons, 1, "src-1", "consortium_member", name, name, uscc, ev, "/lots/0/bid_results/0/consortium_members/0", t0, t0),
        _FakeOrgMention(f_sup, 1, "src-1", "supplier", name, name, uscc, ev, "/contract/supplier", t0, t0),
    ]

    class _BatchReader(_FakeOrgProfiles):
        def profiles_mentions_batch(self, profiles, *, allowed_sources, roles=None, deadline=None):
            out = {}
            for p in profiles:
                ms = [m for m in self._mentions.get(p.profile_key, []) if m.source_id in allowed_sources]
                if roles:
                    ms = [m for m in ms if m.role in roles]
                out[p.profile_key] = ms
            return out

    reader = _BatchReader([prof], {prof.profile_key: {"src-1"}}, {prof.profile_key: mentions}, {})
    facts_obj = _OrgFacts({
        f_multi_lot: {"source_id": "src-1", "recorded_at": t0, "dto": {"title": "8标段单项目中标", "notice_type": "award", "award_amount_cny": 8000000.0, "cluster_id": "pcl_m1"}},
        f_cons: {"source_id": "src-1", "recorded_at": t0, "dto": {"title": "联合体项目中标", "notice_type": "award", "award_amount_cny": 5000000.0, "cluster_id": "pcl_c1"}},
        f_sup: {"source_id": "src-1", "recorded_at": t0, "dto": {"title": "合同公告项目", "notice_type": "contract", "award_amount_cny": 3000000.0, "cluster_id": "pcl_s1"}},
    })
    facts_obj._org_profiles = reader
    handlers = routes(
        facts_obj,
        Evidence(),
        admit=lambda op, inputs, deadline: (lambda rem: None),
        evidence_groups=lambda ref, deadline: INPUTS,
        org_profiles=reader,
    )
    lookup_orgs = handlers["/internal/v1/data/lookup-organizations"][1]
    get_dossier = handlers["/internal/v1/data/get-organization-dossier"][1]
    basis = {"view": "current", "recorded_cutoff": None}
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        lk = lookup_orgs({"query": "华为", "limit": 5}, 10.0).payload["items"][0]
        won = get_dossier({"org_id": org_id, "basis": basis, "section": "won_history"}, 10.0).payload["history_items"]
        st = get_dossier({"org_id": org_id, "basis": basis, "section": "statistics"}, 10.0).payload["statistics"]
        # 1 cluster award (8 lot mentions collapse to 1) + 1 consortium + 1 supplier = 3 everywhere!
        assert lk["award_count"] == st["award_count"] == len(won) == 3
        assert lk["buyer_count"] == st["buyer_count"] == 0


def test_wave18c4_mindray_manufacturer_supplied_brands_no_direct_inflation():
    """Wave 18C.4: role='manufacturer' yields oem_channel supplied_brands with direct_notice_count=0 and won_history=[]."""
    from miaoqia.domain_intelligence.application.read_transport import routes

    t0 = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)
    org_id = "org_01W18C4M1NDRAY000000000001"
    uscc = "914403007084678371"
    name = "深圳迈瑞生物医疗电子股份有限公司"
    prof = _FakeOrgProfile(
        profile_key=f"uscc:{uscc}",
        identity_basis="uscc",
        display_name=name,
        name_norm=name,
        uscc=uscc,
        source_coverage="public_procurement_notice",
        mention_count=2,
        award_count=0,
        buyer_count=0,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=None,
        public_org_id=org_id,
    )
    f_ch = "ntc_01W18C40000000000000000001"
    ev_ch = "ev_01W18C40000000000000000002"
    mentions = [
        _FakeOrgMention(f_ch, 1, "src-1", "manufacturer", name, name, uscc, ev_ch, "/lots/0/bid_results/0/awarded_items/0/brand", t0, t0),
    ]

    class _ChannelFacts(_OrgFacts):
        def brand_channel_summary(self, brands, *, exclude_fact_ids=(), deadline=None):
            return [{
                "source_id": "src-1",
                "brand": "迈瑞",
                "notice_count": 5,
                "latest_at": t0,
                "sample_notice_id": f_ch,
                "sample_evidence_ref": ev_ch,
                "categories": ["medical_equipment"],
            }]

    reader = _FakeOrgProfiles([prof], {prof.profile_key: {"src-1"}}, {prof.profile_key: mentions})
    facts_obj = _ChannelFacts({
        f_ch: {
            "source_id": "src-1",
            "recorded_at": t0,
            "dto": {
                "title": "邵逸夫医院呼吸机等设备一批中标结果公告",
                "notice_type": "award",
                "brands": ["迈瑞", "飞利浦"],
                "categories": ["medical_equipment"],
                "cluster_id": "pcl_mr1",
            },
        },
    })
    facts_obj._org_profiles = reader
    handlers = routes(
        facts_obj,
        Evidence(),
        admit=lambda op, inputs, deadline: (lambda rem: None),
        evidence_groups=lambda ref, deadline: INPUTS,
        org_profiles=reader,
    )
    get_dossier = handlers["/internal/v1/data/get-organization-dossier"][1]
    basis = {"view": "current", "recorded_cutoff": None}
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        won = get_dossier({"org_id": org_id, "basis": basis, "section": "won_history"}, 10.0).payload["history_items"]
        sb = get_dossier({"org_id": org_id, "basis": basis, "section": "supplied_brands"}, 10.0).payload["supplied_brands"]
        assert won == []
        assert len(sb) == 1
        assert sb[0]["brand"] == "迈瑞"
        assert sb[0]["direct_notice_count"] == 0
        assert sb[0]["channel_notice_count"] == 5
        assert sb[0]["notice_count"] == 5
        assert sb[0]["attribution_mode"] == "oem_channel"


def test_b2_live_read_transport_uses_two_grain_award_lines_end_to_end(plane, monkeypatch):
    """Milestone B2.1: live lookup + dossier sections execute directly against dom_award_lines without mention batching."""
    import json
    from sqlalchemy import text
    from miaoqia.domain_intelligence.application.award_lines import sync_award_lines_for_notice
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.kernel import ids
    from miaoqia.sdk.canon import org_profile_key, public_org_id_for

    def _forbid_mention_batch(*args, **kwargs):
        raise AssertionError("must not call legacy mention batch")

    monkeypatch.setattr(Queries, "org_mention_facts_batch", _forbid_mention_batch)

    _, dom_db, _, _, dom_cfg = plane
    import psycopg

    t0 = datetime(2026, 12, 12, 6, 0, tzinfo=timezone.utc)
    uscc = "91330108MA27Y5M51P"
    name = "新华三技术有限公司"
    linked_id = ids.new("org")
    pub_uscc_oid = public_org_id_for(org_profile_key(name, uscc))
    pub_name_oid = public_org_id_for(org_profile_key(name, None))
    buyer_name = "杭州市政务服务中心"
    buyer_oid = public_org_id_for(org_profile_key(buyer_name, None))
    ev = "ev_01B2E2E0000000000000000001"
    f_win = ids.new("ntc")
    f_buy = ids.new("ntc")
    pcl_w, pcl_b, pp = ids.new("pcl"), ids.new("pcl"), ids.new("pp")

    doc_win = {
        "id": f_win, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
        "classification": "public", "notice_type": "award", "project_stage": "awarded",
        "procurement_category": "goods",
        "title": {"value": "核心交换机扩容中标公告", "prov": {"evidence_ref": ev}},
        "buyer": {"name_raw": buyer_name, "prov": {"evidence_ref": ev}},
        "location": {"region_code": "330100", "prov": {"evidence_ref": ev}},
        "published_at": {"value": "2026-12-12T05:00:00Z", "prov": {"evidence_ref": ev}},
        "observed_at": "2026-12-12T06:00:00Z", "recorded_at": "2026-12-12T06:01:00Z",
        "lots": [{
            "lot_key": "1",
            "name": {"value": "主会场核心交换机包", "prov": {"evidence_ref": ev}},
            "bid_results": [{
                "stage": "award", "is_winner": True, "price_kind": "total",
                "bidder": {"name_raw": name, "uscc": uscc, "prov": {"evidence_ref": ev}},
                "price": {"value": "2400000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                "awarded_items": [{"name": {"value": "交换机", "prov": {"evidence_ref": ev}}, "brand": {"value": "H3C", "prov": {"evidence_ref": ev}}}],
            }],
        }],
    }
    doc_buy = {
        "id": f_buy, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
        "classification": "public", "notice_type": "tender", "procurement_category": "goods",
        "title": {"value": "数据中心扩容招标", "prov": {"evidence_ref": ev}},
        "buyer": {"name_raw": name, "prov": {"evidence_ref": ev}},  # name_only sibling match!
        "location": {"region_code": "330100", "prov": {"evidence_ref": ev}},
        "budget": {"value": "1500000", "currency": "CNY", "prov": {"evidence_ref": ev}},
        "published_at": {"value": "2026-12-11T05:00:00Z", "prov": {"evidence_ref": ev}},
        "observed_at": "2026-12-11T06:00:00Z", "recorded_at": "2026-12-11T06:01:00Z",
    }

    with psycopg.connect(dom_cfg["owner"]) as c:
        for idx, (fid, pcl, ntype, b_name, b_amt, a_amt, doc) in enumerate((
            (f_win, pcl_w, "award", buyer_name, None, 2400000, doc_win),
            (f_buy, pcl_b, "tender", name, 1500000, None, doc_buy),
        )):
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', 'zhejiang-zfcg', %s, 0, 1)",
                (fid, f"b2rt-{idx}"),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:zhejiang-zfcg\"]'::jsonb, %s, %s)",
                (fid, json.dumps(doc, ensure_ascii=False), "sha256:" + f"{idx + 10:064x}", ids.new("snp"), ids.new("exr"), t0, t0),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, winner_names, region_code, budget_cny, award_amount_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, 'zhejiang-zfcg', %s, 'goods', %s, %s, %s, %s, '330100', %s, %s, %s, %s, %s, %s, 'notice_body', false)",
                (fid, ntype, doc["title"]["value"], pp, b_name, [name] if ntype == "award" else [], b_amt, a_amt, t0, t0, t0, t0),
            )
            c.execute(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                "VALUES (%s, %s, 'goods', '33', false, 1, %s)",
                (pcl, f"rt-{pcl}", fid),
            )
            c.execute(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                "VALUES (%s, %s, 'zhejiang-zfcg', 2, 'title', 0.9)",
                (pcl, fid),
            )
        c.commit()

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        sync_award_lines_for_notice(conn, doc_win, source_id="zhejiang-zfcg", cluster_id=pcl_w, project_id=pp)
        sync_award_lines_for_notice(conn, doc_buy, source_id="zhejiang-zfcg", cluster_id=pcl_b, project_id=pp)

    p_uscc = _FakeOrgProfile(
        profile_key=f"uscc:{uscc}",
        identity_basis="uscc",
        display_name=name,
        name_norm=name,
        uscc=uscc,
        source_coverage="public_procurement_notice",
        mention_count=12,
        award_count=99,  # Intentional stale counter to verify SQL override
        buyer_count=99,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=linked_id,
        public_org_id=pub_uscc_oid,
    )
    p_name = _FakeOrgProfile(
        profile_key=f"name:{name}",
        identity_basis="name",
        display_name=name,
        name_norm=name,
        uscc=None,
        source_coverage="public_procurement_notice",
        mention_count=3,
        award_count=0,
        buyer_count=99,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=None,
        public_org_id=pub_name_oid,
    )

    class _TwoGrainProfiles(_FakeOrgProfiles):
        def get_profile_with_sibling(self, org_id, *, deadline=None):
            if org_id in (linked_id, pub_uscc_oid):
                return p_uscc, p_name, {"zhejiang-zfcg"}, {"zhejiang-zfcg"}
            if org_id == pub_name_oid:
                return p_name, p_uscc, {"zhejiang-zfcg"}, {"zhejiang-zfcg"}
            return None, None, set(), set()

        def lookup_profiles_with_siblings(self, *, query=None, name=None, uscc=None, limit=20, deadline=None):
            return (
                [(p_uscc, {"zhejiang-zfcg"}), (p_name, {"zhejiang-zfcg"})],
                {
                    p_uscc.profile_key: (p_name, {"zhejiang-zfcg"}),
                    p_name.profile_key: (p_uscc, {"zhejiang-zfcg"}),
                },
            )

        def role_fact_ids(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
            if role == "agency":
                return {"ntc_ag1", "ntc_ag2"}
            return set()

    reader = _TwoGrainProfiles([p_uscc, p_name], {p_uscc.profile_key: {"zhejiang-zfcg"}, p_name.profile_key: {"zhejiang-zfcg"}}, {})
    q_obj = Queries(dom_db)
    handlers = routes(
        q_obj,
        Evidence(),
        admit=lambda op, inputs, deadline: (lambda rem: None),
        evidence_groups=lambda ref, deadline: [SourceInput("zhejiang-zfcg", ("public:zhejiang-zfcg",)).dto()],
        org_profiles=reader,
    )
    lookup_orgs = handlers["/internal/v1/data/lookup-organizations"][1]
    get_dossier = handlers["/internal/v1/data/get-organization-dossier"][1]
    import time
    dl = time.monotonic() + 10.0
    basis = {"view": "current", "recorded_cutoff": None}
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        lk = lookup_orgs({"query": "新华三", "limit": 5}, dl).payload["items"][0]
        assert lk["org_id"] == linked_id
        assert lk["award_count"] == 1
        assert lk["buyer_count"] == 1

        st = get_dossier({"org_id": linked_id, "basis": basis, "section": "statistics"}, dl).payload["statistics"]
        assert st["award_count"] == 1
        assert st["buyer_count"] == 1
        assert st["agency_count"] == 2
        assert st["total_award_cny"] == 2400000.0
        assert st["total_budget_cny"] == 1500000.0

        won = get_dossier({"org_id": linked_id, "basis": basis, "section": "won_history"}, dl).payload["history_items"]
        assert len(won) == 1
        assert won[0]["buyer_name"] == buyer_name
        assert won[0]["winners"] == [name]
        assert won[0]["brands"] == ["新华三"]
        assert won[0]["project_stage"] == "awarded"
        assert won[0]["lot_count"] == 1
        assert won[0]["lot_name"] == "主会场核心交换机包"
        assert won[0]["pro_rata_amount_cny"] == 2400000.0

        proc = get_dossier({"org_id": linked_id, "basis": basis, "section": "procured_history"}, dl).payload["history_items"]
        assert len(proc) == 1 and proc[0]["notice_id"] == f_buy
        assert proc[0]["buyer_name"] == name

        sb = get_dossier({"org_id": linked_id, "basis": basis, "section": "supplied_brands"}, dl).payload["supplied_brands"]
        assert len(sb) == 1 and sb[0]["brand"] == "新华三" and sb[0]["direct_notice_count"] == 1


def test_channel_only_oem_org_summary_and_sections_fail_closed(plane):
    """P1 #4: Channel-only OEMs (e.g., Mindray) resolve /sections/summary and fail closed when channel sources are denied or post-cutoff."""
    from datetime import timedelta
    import json
    import psycopg
    from miaoqia.domain_intelligence.application.award_lines import sync_award_lines_for_notice
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.domain_intelligence.application.read_transport import routes
    from miaoqia.kernel import ids
    from miaoqia.sdk.canon import org_profile_key, public_org_id_for

    _, dom_db, _, _, dom_cfg = plane

    mr_name = "深圳迈瑞生物医疗电子股份有限公司"
    mr_oid = public_org_id_for(org_profile_key(mr_name, None))
    dealer_name = "安徽瑞康医疗器械有限公司"
    buyer_name = "安徽省立医院"

    f_ch = ids.new("ntc")
    pcl_ch = ids.new("pcl")
    pp_ch = ids.new("pp")
    ev_win = ids.new("ev")

    t_obs = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    t_rec = datetime(2026, 12, 10, 8, 5, tzinfo=timezone.utc)

    doc_ch = {
        "id": f_ch,
        "schema_version": "1.3.0",
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "snapshot_ref": ids.new("snp"),
        "revision_ref": ids.new("exr"),
        "rights_tags": ["public:anhui-ggzy-gp"],
        "classification": "public",
        "observed_at": "2026-12-10T08:00:00Z",
        "recorded_at": "2026-12-10T08:05:00Z",
        "notice_type": "award",
        "procurement_category": "goods",
        "title": {"value": "安徽省立医院监护仪设备采购中标公告", "prov": {"evidence_ref": ev_win}},
        "published_at": {"value": "2026-12-10T07:30:00Z", "prov": {"evidence_ref": ev_win}},
        "location": {"region_code": "340100", "prov": {"evidence_ref": ev_win}},
        "buyer": {"name_raw": buyer_name, "prov": {"evidence_ref": ev_win}},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": dealer_name, "prov": {"evidence_ref": ev_win}},
                "price": {"value": "1200000", "currency": "CNY", "prov": {"evidence_ref": ev_win}},
                "awarded_items": [{
                    "name": {"value": "病人监护仪", "prov": {"evidence_ref": ev_win}},
                    "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev_win}},
                }],
            }],
        }],
    }

    with psycopg.connect(dom_cfg["owner"]) as c:
        c.execute(
            "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
            "VALUES (%s, 'INF-PROC', 'tendering.notice', 'anhui-ggzy-gp', 'ch-mr-1', 0, 1)",
            (f_ch,),
        )
        c.execute(
            "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
            "VALUES (%s, 1, %s::jsonb, 'sha256:" + ("a" * 64) + "', '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:anhui-ggzy-gp\"]'::jsonb, %s, %s)",
            (f_ch, json.dumps(doc_ch, ensure_ascii=False), doc_ch["snapshot_ref"], doc_ch["revision_ref"], t_obs, t_rec),
        )
        c.execute(
            "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
            "VALUES (%s, %s, 'goods', '34', false, 1, %s)",
            (pcl_ch, f"rt-{pcl_ch}", f_ch),
        )
        c.execute(
            "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
            "VALUES (%s, %s, 'anhui-ggzy-gp', 2, 'title', 0.9)",
            (pcl_ch, f_ch),
        )
        c.commit()

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        sync_award_lines_for_notice(conn, doc_ch, source_id="anhui-ggzy-gp", cluster_id=pcl_ch, project_id=pp_ch)

    p_mr = _FakeOrgProfile(
        profile_key=org_profile_key(mr_name, None),
        identity_basis="name_only",
        display_name=mr_name,
        name_norm=mr_name,
        uscc=None,
        source_coverage="public_procurement_notice",
        mention_count=1,
        award_count=0,
        buyer_count=0,
        first_seen_at=t_obs,
        last_seen_at=t_obs,
        linked_org_id=None,
        public_org_id=mr_oid,
    )
    # Simulate OEM only having an excluded/non-award mention source on its profile while its channel rows live on anhui-ggzy-gp.
    reader = _FakeOrgProfiles([p_mr], {p_mr.profile_key: set()}, {})
    q_obj = Queries(dom_db)
    import time
    dl = time.monotonic() + 10.0

    # 1) Admitted channel source -> summary & supplied_brands & statistics return 200
    handlers_allow = routes(
        q_obj,
        Evidence(),
        admit=lambda op, inputs, deadline: (lambda rem: None),
        evidence_groups=lambda ref, deadline: [SourceInput("anhui-ggzy-gp", ("public:anhui-ggzy-gp",)).dto()],
        org_profiles=reader,
    )
    get_allow = handlers_allow["/internal/v1/data/get-organization-dossier"][1]
    basis_cur = {"view": "current", "recorded_cutoff": None}
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        sum_res = get_allow({"org_id": mr_oid, "basis": basis_cur, "section": "summary"}, dl)
        assert sum_res.payload is not None
        assert sum_res.payload["org_id"] == mr_oid
        assert sum_res.payload["rights_tags"] == ["public:anhui-ggzy-gp"]
        assert sum_res.payload["as_of"] == "2026-12-10T08:05:00Z"

        sb_res = get_allow({"org_id": mr_oid, "basis": basis_cur, "section": "supplied_brands"}, dl)
        assert sb_res.payload is not None
        assert sb_res.payload["supplied_brands"][0]["brand"] == "迈瑞"
        assert sb_res.payload["supplied_brands"][0]["channel_notice_count"] == 1

        # approved_sources excluding the channel source -> fail-closed 404
        excl = get_allow(
            {"org_id": mr_oid, "basis": basis_cur, "section": "summary", "approved_sources": ["zhejiang-zfcg"]},
            dl,
        )
        assert excl.payload is None

        # known_at cutoff before recorded_at -> 404; at/after recorded_at -> 200
        cut_before = (t_rec - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert get_allow(
            {"org_id": mr_oid, "basis": {"view": "known_at", "recorded_cutoff": cut_before}, "section": "summary"},
            dl,
        ).payload is None
        cut_at = t_rec.strftime("%Y-%m-%dT%H:%M:%SZ")
        assert get_allow(
            {"org_id": mr_oid, "basis": {"view": "known_at", "recorded_cutoff": cut_at}, "section": "summary"},
            dl,
        ).payload is not None

    # 2) Revoked / denied channel source -> fail-closed 404 even with owner_brands
    def _deny_channel(op, inputs, deadline):
        if any((inp.get("source_id") if isinstance(inp, dict) else getattr(inp, "source_id", None)) == "anhui-ggzy-gp" for inp in inputs):
            raise PermissionError("source_denied")
        return lambda rem: None

    handlers_deny = routes(
        q_obj,
        Evidence(),
        admit=_deny_channel,
        evidence_groups=lambda ref, deadline: [SourceInput("anhui-ggzy-gp", ("public:anhui-ggzy-gp",)).dto()],
        org_profiles=reader,
    )
    get_deny = handlers_deny["/internal/v1/data/get-organization-dossier"][1]
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        assert get_deny({"org_id": mr_oid, "basis": basis_cur, "section": "summary"}, dl).payload is None
        assert get_deny({"org_id": mr_oid, "basis": basis_cur, "section": "supplied_brands"}, dl).payload is None


def test_prepare_subset_warm_denied_hints_restoration_and_heterogeneous_counts():
    """Verify warm suspect-source partitioning, 0ms restoration, mid-flight revocation fallback, and batch counts."""
    import time
    from miaoqia.entity_graph.api.procurement_mentions import PublicOrgProfile
    from miaoqia.kernel import ids

    class _Identity:
        def __init__(self):
            self.calls = 0

        def resolve(self, *, deadline):
            self.calls += 1
            return {"ok": True}

    class _Rights:
        def __init__(self, revoked: set[str]):
            self.revoked = revoked
            self.status_calls = 0
            self.resolve_calls: list[list[str]] = []
            self.confirm_calls: list[list[str]] = []

        def status(self, *, deadline):
            self.status_calls += 1
            return {"domain_service": "not_live"}

        def resolve(self, request, *, deadline):
            sids = [i["source_id"] for i in request["inputs"]]
            self.resolve_calls.append(sids)
            if any(s in self.revoked for s in sids):
                return {"allowed": False, "display": "none", "redistribution": False, "epoch": 1}
            return {
                "allowed": True,
                "display": "full_text",
                "redistribution": False,
                "epoch": 1,
                "receipt": {"sids": sids},
            }

        def confirm(self, request, *, deadline):
            sids = [i["source_id"] for i in request["inputs"]]
            self.confirm_calls.append(sids)
            if any(s in self.revoked for s in sids):
                return {"allowed": False, "display": "none", "redistribution": False, "epoch": 1}
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1}

    sources = [f"src-{i:02d}" for i in range(9)] + ["scbid-zbxx"]
    revoked = {"scbid-zbxx"}
    identity = _Identity()
    rights = _Rights(revoked)
    authz = ReadAuthorization(rights, identity)
    dl = time.monotonic() + 10.0

    user_ctx = reqctx.Context(reqctx.Principal("u_1", "user"), "tenant", "cell", "interactive")
    with reqctx.use(user_ctx):
        # 1. Cold call discovers 'scbid-zbxx' via binary split (8 RPCs) and seeds denied hint.
        admit1, _ = authz.prepare_subset("data.lookup_organizations", sources, dl, check_current=False)
        assert admit1["scbid-zbxx"] is False
        assert len(rights.resolve_calls) == 8

        # 2. Warm call with known denied source issues only 2 resolve RPCs (likely_ok + [denied]), NOT 8.
        rights.resolve_calls.clear()
        admit2, confirms2 = authz.prepare_subset("data.lookup_organizations", sources, dl, check_current=False)
        assert admit2 == {s: (s != "scbid-zbxx") for s in sources}
        assert len(rights.resolve_calls) == 2
        assert any(c == ["scbid-zbxx"] for c in rights.resolve_calls)
        assert len(confirms2) == 1
        confirms2[0](dl)
        assert rights.confirm_calls[-1] == sorted(s for s in sources if s != "scbid-zbxx")

        # 3. Live restoration immediately admits 'scbid-zbxx' (0ms staleness) and clears denied hint.
        revoked.remove("scbid-zbxx")
        rights.resolve_calls.clear()
        admit3, confirms3 = authz.prepare_subset("data.lookup_organizations", sources, dl, check_current=False)
        assert admit3 == {s: True for s in sources}
        assert len(confirms3) == 1
        confirms3[0](dl)
        assert rights.confirm_calls[-1] == sorted(sources)
        rights.resolve_calls.clear()
        admit3b, _ = authz.prepare_subset("data.lookup_organizations", sources, dl, check_current=False)
        assert admit3b == {s: True for s in sources}
        assert len(rights.resolve_calls) == 1  # hint cleared -> single full-slice resolve!

        # 4. Mid-flight revocation inside likely_ok triggers fallback split while keeping existing suspect isolated.
        revoked.add("scbid-zbxx")
        authz.prepare_subset("data.lookup_organizations", sources, dl, check_current=False)  # re-seed scbid-zbxx
        revoked.add("src-03")
        rights.resolve_calls.clear()
        admit4, confirms4 = authz.prepare_subset("data.lookup_organizations", sources, dl, check_current=False)
        assert admit4["scbid-zbxx"] is False
        assert admit4["src-03"] is False
        assert all(admit4[s] is True for s in sources if s not in ("scbid-zbxx", "src-03"))
        assert len(confirms4) == 1

    # 5. lookup_organizations with heterogeneous eff_sources calls org_award_and_buyer_counts_by_sources once.
    now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    oid_a, oid_b = ids.new("org"), ids.new("org")
    p_a = PublicOrgProfile("nm:org-a", "name_only", "华为技术A", "华为技术A", None, "public", 5, 2, 0, now, now, None, oid_a)
    p_b = PublicOrgProfile("nm:org-b", "name_only", "华为技术B", "华为技术B", None, "public", 4, 1, 1, now, now, None, oid_b)

    class _HetProfiles:
        def lookup_profiles_with_siblings(self, **kwargs):
            return [(p_a, {"zhejiang-zfcg"}), (p_b, {"beijing-ccgp"})], {}

        def count_role_facts(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
            return 0

        def profiles_roles_batch(self, profiles, *, allowed_sources, deadline=None):
            return {p.profile_key: set() for p in profiles}

    class _HetFacts(Facts):
        def __init__(self):
            self.by_sources_calls = []
            self.batch_calls = []

        def brand_matches_summary(self, terms, *, limit=5, deadline=None):
            return []

        def org_award_and_buyer_counts_batch(self, org_id_groups, *, allowed_sources, deadline=None):
            self.batch_calls.append((org_id_groups, allowed_sources))
            return {cid: (0, 0) for cid in org_id_groups}

        def org_award_and_buyer_counts_by_sources(self, org_id_groups, *, allowed_sources_by_cid, deadline=None):
            self.by_sources_calls.append((org_id_groups, allowed_sources_by_cid))
            return {oid_a: (2, 0), oid_b: (1, 1)}

    het_facts = _HetFacts()
    rights_all = _Rights(set())
    authz_all = ReadAuthorization(rights_all, _Identity())
    handlers = routes(
        het_facts,
        Evidence(),
        admit=authz_all.prepare,
        evidence_groups=lambda ref, deadline: [],
        org_profiles=_HetProfiles(),
    )
    with reqctx.use(user_ctx):
        res = handlers["/internal/v1/data/lookup-organizations"][1]({"query": "华为", "limit": 5}, dl)
        res.before_send(dl)
    assert len(het_facts.by_sources_calls) == 1
    assert len(het_facts.batch_calls) == 0
    by_oid = {it["org_id"]: it for it in res.payload["items"]}
    assert by_oid[oid_a]["award_count"] == 2 and by_oid[oid_b]["buyer_count"] == 1


def test_prepare_subset_confirm_parallel_revocation_and_error_precedence():
    """Verify _confirm_subset_parallel invokes identity/status/confirm once each, fails closed, and enforces precedence."""
    import time

    class _Identity:
        def __init__(self):
            self.calls = 0
            self.err = None

        def resolve(self, *, deadline):
            self.calls += 1
            if self.err is not None:
                raise self.err
            return {"ok": True}

    class _Rights:
        def __init__(self):
            self.status_calls = 0
            self.confirm_calls = 0
            self.status_err = None
            self.confirm_err = None
            self.revoked = False

        def status(self, *, deadline):
            self.status_calls += 1
            if self.status_err is not None:
                raise self.status_err
            return {"domain_service": "not_live"}

        def resolve(self, request, *, deadline):
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1, "receipt": {"k": 1}}

        def confirm(self, request, *, deadline):
            self.confirm_calls += 1
            if self.confirm_err is not None:
                raise self.confirm_err
            if self.revoked:
                return {"allowed": False, "display": "none", "redistribution": False, "epoch": 1}
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1}

    identity = _Identity()
    rights = _Rights()
    authz = ReadAuthorization(rights, identity)
    dl = time.monotonic() + 10.0
    user_ctx = reqctx.Context(reqctx.Principal("u_1", "user"), "tenant", "cell", "interactive")

    with reqctx.use(user_ctx):
        _admit, confirms = authz.prepare_subset("data.lookup_organizations", ["zhejiang-zfcg"], dl, check_current=False)
        confirm = confirms[0]

        # 1. Happy path calls identity.resolve, rights.status, rights.confirm once each.
        confirm(dl)
        assert identity.calls == 1
        assert rights.status_calls == 1
        assert rights.confirm_calls == 1

        # 2. Mid-flight revocation fails closed with PermissionError.
        rights.revoked = True
        with pytest.raises(PermissionError, match="revoked"):
            confirm(dl)
        rights.revoked = False

        # 3. Error precedence: identity error > status error > confirm error.
        identity.err = Problem(401)
        rights.status_err = Problem(503)
        rights.confirm_err = RuntimeError("confirm_err")
        with pytest.raises(Problem) as exc1:
            confirm(dl)
        assert exc1.value.status == 401

        identity.err = None
        rights.status_err = Problem(503, "status_down")
        with pytest.raises(Problem) as exc2:
            confirm(dl)
        assert exc2.value.code == "status_down"

        rights.status_err = None
        rights.confirm_err = Problem(503, "confirm_down")
        with pytest.raises(Problem) as exc3:
            confirm(dl)
        assert exc3.value.code == "confirm_down"


def test_read_authorization_prepare_parallel_error_precedence_and_fail_closed():
    """Verify ReadAuthorization.prepare & confirm run parallel RPCs, enforce identity > status > resolve precedence, and fail closed."""
    import time

    class _Identity:
        def __init__(self):
            self.calls = 0
            self.err = None

        def resolve(self, *, deadline):
            self.calls += 1
            if self.err is not None:
                raise self.err
            return {"ok": True}

    class _Rights:
        def __init__(self):
            self.status_calls = 0
            self.resolve_calls = 0
            self.confirm_calls = 0
            self.status_err = None
            self.resolve_err = None
            self.confirm_err = None
            self.denied = False
            self.revoked = False

        def status(self, *, deadline):
            self.status_calls += 1
            if self.status_err is not None:
                raise self.status_err
            return {"domain_service": "not_live"}

        def resolve(self, request, *, deadline):
            self.resolve_calls += 1
            if self.resolve_err is not None:
                raise self.resolve_err
            if self.denied:
                return {"allowed": False, "display": "none", "redistribution": False, "epoch": 1}
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1, "receipt": {"k": 1}}

        def confirm(self, request, *, deadline):
            self.confirm_calls += 1
            if self.confirm_err is not None:
                raise self.confirm_err
            if self.revoked:
                return {"allowed": False, "display": "none", "redistribution": False, "epoch": 1}
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1}

    identity = _Identity()
    rights = _Rights()
    authz = ReadAuthorization(rights, identity)
    dl = time.monotonic() + 10.0
    user_ctx = reqctx.Context(reqctx.Principal("u_prep", "user"), "tenant", "cell", "interactive")

    with reqctx.use(user_ctx):
        confirm = authz.prepare("data.get_fact", INPUTS, dl)
        assert identity.calls == 1
        assert rights.status_calls == 1
        assert rights.resolve_calls == 1

        confirm(dl)
        assert identity.calls == 2
        assert rights.status_calls == 2
        assert rights.confirm_calls == 1

        # Mid-flight revocation fails closed on confirm().
        rights.revoked = True
        with pytest.raises(PermissionError, match="revoked"):
            confirm(dl)
        rights.revoked = False

        # Denial fails closed on prepare().
        rights.denied = True
        with pytest.raises(PermissionError, match="denied"):
            authz.prepare("data.get_fact", INPUTS, dl)
        rights.denied = False

        # Error precedence in prepare(): identity > status > resolve.
        identity.err = Problem(401, "id_fail")
        rights.status_err = Problem(503, "status_down")
        rights.resolve_err = Problem(503, "resolve_down")
        with pytest.raises(Problem) as exc1:
            authz.prepare("data.get_fact", INPUTS, dl)
        assert exc1.value.code == "id_fail"

        identity.err = None
        with pytest.raises(Problem) as exc2:
            authz.prepare("data.get_fact", INPUTS, dl)
        assert exc2.value.code == "status_down"

        rights.status_err = None
        with pytest.raises(Problem) as exc3:
            authz.prepare("data.get_fact", INPUTS, dl)
        assert exc3.value.code == "resolve_down"


def test_wave20_direct_admitted_sources_5tier_ranking_and_brand_award_count():
    """Wave 20 B2: direct_admitted_sources preserves mention_count after CH merge, 5-tier org rank, and brand award_notice_count."""
    import time
    from datetime import datetime, timezone
    from miaoqia.entity_graph.api.procurement_mentions import PublicOrgProfile
    from miaoqia.kernel import ids, reqctx

    now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    dl = time.monotonic() + 10.0
    user_ctx = reqctx.Context(reqctx.Principal("u_w20", "user"), "tenant", "cell", "interactive")

    # Profiles across Tier 0 (USCC), Tier 1 (direct exact), Tier 2 (direct prefix), Tier 3 (umbrella), Tier 4 (contains)
    oid_u, oid_e, oid_p, oid_umb, oid_c = (ids.new("org") for _ in range(5))
    p_direct = PublicOrgProfile("nm:中铁", "uscc", "中铁", "中铁", "91330000MA2712345X", "public", 42, 3, 2, now, now, None, oid_e)
    p_prefix = PublicOrgProfile("nm:中铁工程装备集团有限公司", "name_only", "中铁工程装备集团有限公司", "中铁工程装备集团有限公司", None, "public", 10, 1, 0, now, now, None, oid_p)
    p_umb = PublicOrgProfile("nm:中国中铁股份有限公司", "name_only", "中国中铁股份有限公司", "中国中铁股份有限公司", None, "public", 80, 10, 0, now, now, None, oid_umb)
    p_cont = PublicOrgProfile("nm:安徽中铁物资有限公司", "name_only", "安徽中铁物资有限公司", "安徽中铁物资有限公司", None, "public", 99, 20, 0, now, now, None, oid_c)

    class _W20Profiles:
        def get_profile_by_id(self, oid, *, deadline=None):
            return p_direct

        def get_profile_with_sibling(self, oid, *, deadline=None):
            return p_direct, None, {"zhejiang-zfcg"}, set()

        def org_aliases(self, profile, *, deadline=None):
            return []

        def role_fact_ids(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
            return set()

        def profiles_roles_batch(self, profiles, *, allowed_sources, deadline=None):
            return {p.profile_key: set() for p in profiles}

        def get_profile_sources(self, pk, *, deadline=None):
            return {"zhejiang-zfcg"}

        def get_unambiguous_name_sibling(self, p, *, deadline=None):
            return None

        def count_role_facts(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
            return 0

        def profiles_roles_batch(self, profiles, *, allowed_sources, deadline=None):
            return {p.profile_key: set() for p in profiles}

        def lookup_profiles_with_siblings(self, **kwargs):
            return [
                (p_cont, {"zhejiang-zfcg"}),
                (p_umb, {"zhejiang-zfcg"}),
                (p_prefix, {"zhejiang-zfcg"}),
                (p_direct, {"zhejiang-zfcg"}),
            ], {}

    class _W20Facts(Facts):
        def brand_matches_summary(self, terms, *, limit=5, deadline=None):
            return [{
                "brand": "中国电信",
                "source_id": "zhejiang-zfcg",
                "notice_count": 12,
                "award_notice_count": 5,
                "categories": ["it_software"],
            }]

        def org_award_and_buyer_counts_batch(self, org_id_groups, *, allowed_sources, deadline=None):
            return {cid: (3, 2) for cid in org_id_groups}

        def org_summary_meta_from_award_lines(self, org_ids, *, allowed_sources, uscc=None, owner_brands=(), org_name=None, recorded_cutoff=None, deadline=None):
            return {
                "has_rows": True,
                "latest_recorded_at": now,
                "uscc_evidence_ref": None,
                # CH channel source added to admitted_sources after direct_admitted_sources snapshot!
                "channel_source_latest": {"beijing-ccgp": now},
            }

        def org_statistics_from_award_lines(self, org_ids, *, allowed_sources, recorded_cutoff=None, deadline=None):
            return {
                "distinct_notice_count": 1,
                "buyer_count": 2,
                "award_count": 3,
                "roles_breakdown": {"winner": 3, "buyer": 2},
            }

    class _Identity:
        def resolve(self, request=None, *, deadline):
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1}

    class _Rights:
        def status(self, *, deadline):
            return {"domain_service": "live"}

        def resolve(self, request, *, deadline):
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1, "receipt": {"k": 1}}

        def confirm(self, request, *, deadline):
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1}

    authz = ReadAuthorization(_Rights(), _Identity())
    handlers = routes(
        _W20Facts(),
        Evidence(),
        admit=authz.prepare,
        evidence_groups=lambda ref, deadline: [],
        org_profiles=_W20Profiles(),
    )
    with reqctx.use(user_ctx):
        res_lk = handlers["/internal/v1/data/lookup-organizations"][1]({"query": "中铁", "limit": 10}, dl)
        res_lk.before_send(dl)
        ranked_oids = [it["org_id"] for it in res_lk.payload["items"]]
        assert ranked_oids == [oid_e, oid_p, oid_umb, oid_c], ranked_oids
        assert res_lk.payload["brand_matches"][0]["award_notice_count"] == 5

        res_sec = handlers["/internal/v1/data/get-organization-dossier"][1](
            {"org_id": oid_e, "basis": {"view": "current", "recorded_cutoff": None}, "section": "statistics"}, dl
        )
        res_sec.before_send(dl)
        assert res_sec.payload["statistics"]["mention_count"] == 42


def test_batch_e4_conglomerate_guard_brand_summary_parity_and_mfr_union():
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.entity_graph.api.procurement_mentions import PublicOrgProfile

    med_mode = Queries._conglomerate_channel_mode("通用电气医疗系统贸易发展(上海)有限公司", ["GE"])
    ind_mode = Queries._conglomerate_channel_mode("西门子工业自动化工程有限公司", ["西门子"])
    assert med_mode == "medical_only"
    assert ind_mode == "non_medical_only"
    assert Queries._conglomerate_channel_mode("迈瑞生物医疗电子股份有限公司", ["迈瑞"]) is None

    # Verify read_transport unions agency + manufacturer role_fact_ids into distinct_notice_count & roles_breakdown.
    dl = 9999999999.0
    p_oem = PublicOrgProfile(
        profile_key="uscc:914403007084678371",
        identity_basis="uscc",
        display_name="深圳迈瑞生物医疗电子股份有限公司",
        name_norm="深圳迈瑞生物医疗电子股份有限公司",
        uscc="914403007084678371",
        source_coverage=1,
        mention_count=10,
        award_count=1,
        buyer_count=0,
        first_seen_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        last_seen_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        linked_org_id=None,
        public_org_id="org_01JAAAAAAAAAAAAAAAAAAAAA91",
    )

    class _UnionProfiles:
        def get_profile_with_sibling(self, org_id, *, deadline=None):
            if org_id == p_oem.public_org_id:
                return p_oem, None, {"shanghai-government-procurement"}, set()
            return None, None, set(), set()

        def role_fact_ids(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
            if role == "agency":
                return {"ntc_ag1"}
            if role == "manufacturer":
                return {"ntc_w1", "ntc_mfr1", "ntc_mfr2"}
            return set()

        def org_aliases(self, profile, *, deadline=None):
            return []

    class _UnionFacts(Facts):
        def org_summary_meta_from_award_lines(self, org_ids, *, allowed_sources, uscc=None, owner_brands=(), org_name=None, recorded_cutoff=None, deadline=None):
            return {
                "has_rows": True,
                "latest_recorded_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
                "uscc_evidence_ref": None,
                "channel_source_latest": {},
            }

        def org_statistics_from_award_lines(self, org_ids, *, allowed_sources, recorded_cutoff=None, deadline=None):
            return {
                "distinct_notice_count": 1,
                "award_count": 1,
                "buyer_count": 0,
                "candidate_count": 0,
                "supplier_count": 0,
                "roles_breakdown": {"winner": 1},
                "fact_ids": ["ntc_w1"],
            }

    class _AllowAuth:
        def status(self, *, deadline):
            return {"domain_service": "live"}

        def resolve(self, request=None, *, deadline):
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1, "receipt": {"ok": 1}}

        def confirm(self, request, *, deadline):
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1}

    authz = ReadAuthorization(_AllowAuth(), _AllowAuth())
    handlers = routes(
        _UnionFacts(),
        Evidence(),
        admit=authz.prepare,
        evidence_groups=lambda ref, deadline: [],
        org_profiles=_UnionProfiles(),
    )
    user_ctx = reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")
    with reqctx.use(user_ctx):
        res = handlers["/internal/v1/data/get-organization-dossier"][1](
            {"org_id": p_oem.public_org_id, "basis": {"view": "current", "recorded_cutoff": None}, "section": "statistics"}, dl
        )
        res.before_send(dl)
        st = res.payload["statistics"]
        # Union of {"ntc_w1"} | {"ntc_ag1"} | {"ntc_w1", "ntc_mfr1", "ntc_mfr2"} == 4 distinct notices!
        assert st["distinct_notice_count"] == 4
        assert st["roles_breakdown"]["manufacturer"] == 3
        assert st["roles_breakdown"]["agency"] == 1


def test_m44_brand_conglomerate_scoping_and_category_noise_floor():
    from miaoqia.domain_intelligence.application.queries import Queries

    # 1. 飞利浦(中国)投资有限公司 scoped to medical_only for conglomerate brand Philips
    assert Queries._conglomerate_channel_mode("飞利浦(中国)投资有限公司", ["飞利浦"]) == "medical_only"
    assert Queries._conglomerate_channel_mode("通用电气医疗系统贸易发展(上海)有限公司", ["GE"]) == "medical_only"
    assert Queries._conglomerate_channel_mode("西门子工业软件有限公司", ["西门子"]) == "non_medical_only"

    # 2. Frequency-counted category noise floor drops 1-off tail noise (<5%) when total_notices >= 5
    cats = Queries._rank_and_filter_categories(
        {"medical_equipment": 24, "it_software": 1, "building_materials": 1},
        total_notices=26,
    )
    assert cats == ["medical_equipment"]
    # Small counts (< 5 notices) preserve single occurrences without dropping
    small_cats = Queries._rank_and_filter_categories({"medical_equipment": 2, "it_software": 1}, total_notices=3)
    assert small_cats == ["medical_equipment", "it_software"]


def test_r30_resolve_project_link_rows_carries_pp_award_amount(plane):
    """R30 C1: _resolve_project_link_rows must carry pp_* award/budget/max_price so awarded projects expose aggregate award_amount."""
    import dataclasses
    from pathlib import Path
    from sqlalchemy import text
    from miaoqia import domain_intelligence, evidence
    from miaoqia.evidence.replay import corpus_artifact

    corpus_dir = Path(__file__).resolve().parents[4] / "packs/information_domains/procurement/corpus/official-building-tender-20261026"
    src = "official-qzygjy"
    art = dataclasses.replace(
        corpus_artifact(corpus_dir),
        source_id=src,
        source_key="r30-c1-pp-amt",
        rights_tags=("public:" + src,),
    )
    with reqctx.use(reqctx.service("evidence-worker")), plane[0].tx() as conn:
        rev_id = plane[2].ingest(conn, art).revisions[0]
    rev = plane[3].extractions.revision(rev_id)
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        [f_ntc] = plane[3].materialize(conn, rev)
        proj_id = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": f_ntc["id"]},
        ).scalar_one()
        cur_ver = conn.execute(
            text("SELECT current_version FROM dom_facts WHERE id = :pid"),
            {"pid": proj_id},
        ).scalar_one()
        next_ver = int(cur_ver) + 1
        conn.execute(
            text("""
                INSERT INTO dom_fact_versions (
                    fact_id, version, content, value_hash, schema_version,
                    snapshot_ref, revision_ref, changed_fields, rights_tags,
                    observed_at, recorded_at, derivation_key
                )
                SELECT
                    pv.fact_id,
                    :next_ver,
                    jsonb_set(
                        jsonb_set(
                            jsonb_set(
                                jsonb_set(
                                    jsonb_set(
                                        jsonb_set(
                                            pv.content,
                                            '{stage}', '"awarded"'::jsonb
                                        ),
                                        '{award_amount}', '{"value": "8920363259.25", "currency": "CNY"}'::jsonb
                                    ),
                                    '{budget}', '{"value": "9500000000", "currency": "CNY"}'::jsonb
                                ),
                                '{max_price}', '{"value": "9200000000", "currency": "CNY"}'::jsonb
                            ),
                            '{title}', '{"value": "广州东部水环境治理项目"}'::jsonb
                        ),
                        '{procurement_category}', '"works"'::jsonb
                    ),
                    'sha256:' || repeat('a', 64),
                    pv.schema_version,
                    pv.snapshot_ref,
                    pv.revision_ref,
                    '["stage","award_amount"]'::jsonb,
                    pv.rights_tags,
                    pv.observed_at,
                    now(),
                    'r30_test_v2'
                FROM dom_fact_versions pv
                WHERE pv.fact_id = :pid AND pv.version = :cur_ver
            """),
            {"pid": proj_id, "cur_ver": cur_ver, "next_ver": next_ver},
        )
        conn.execute(
            text("UPDATE dom_facts SET current_version = :next_ver WHERE id = :pid"),
            {"pid": proj_id, "next_ver": next_ver},
        )

    q = domain_intelligence.queries(plane[1], provenance=evidence.source_requirements(plane[0]))
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        rows = q._resolve_project_link_rows(conn, [{"id": f_ntc["id"], "version": f_ntc["version"]}])
        assert len(rows) == 1
        content = rows[0].content
        for key in ("title", "budget", "max_price", "award_amount", "location", "procurement_category"):
            assert key in content, f"missing {key} in _resolve_project_link_rows content"
        links = q._project_links_conn(
            conn,
            [{"id": f_ntc["id"], "version": f_ntc["version"]}],
            approved_sources=frozenset({src}),
        )
    assert links[f_ntc["id"]]["project_id"] == proj_id
    assert links[f_ntc["id"]]["stage"] == "awarded"
    assert links[f_ntc["id"]]["project_effective_amount_cny"] == 8920363259.25


def test_r30_oem_channel_notice_count_in_statistics():
    """R30 D6: statistics exposes optional oem_channel_notice_count summing only admitted channel rows."""
    import time
    from datetime import datetime, timezone
    from miaoqia.domain_intelligence.application.read_transport import routes

    src_ok = "official-qzygjy"
    src_rev = "revoked-src-xyz"
    t0 = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    dl = time.monotonic() + 10.0
    p_oem = _FakeOrgProfile(
        profile_key="uscc:91440300DJ12345678",
        identity_basis="uscc",
        display_name="深圳市大疆创新科技有限公司",
        name_norm="深圳市大疆创新科技有限公司",
        uscc="91440300DJ12345678",
        source_coverage="public_procurement_notice",
        mention_count=1,
        award_count=0,
        buyer_count=0,
        first_seen_at=t0,
        last_seen_at=t0,
        linked_org_id=None,
        public_org_id="org_01JAAAAAAAAAAAAAAAAAAAAA92",
    )

    class _OemProfiles:
        def get_profile_with_sibling(self, org_id, *, deadline=None):
            if org_id == p_oem.public_org_id:
                return p_oem, None, {src_ok}, set()
            return None, None, set(), set()

        def role_fact_ids(self, profile, *, role, allowed_sources, include_name_only=False, deadline=None):
            return set()

        def profiles_roles_batch(self, profiles, *, allowed_sources, deadline=None):
            return {p.profile_key: set() for p in profiles}

        def org_aliases(self, profile, *, deadline=None):
            return []

    class _OemFacts(Facts):
        def org_summary_meta_from_award_lines(self, org_ids, *, allowed_sources, uscc=None, owner_brands=(), org_name=None, recorded_cutoff=None, deadline=None):
            return {
                "has_rows": True,
                "latest_recorded_at": t0,
                "uscc_evidence_ref": None,
                "channel_source_latest": {},
            }

        def org_statistics_from_award_lines(self, org_ids, *, allowed_sources, recorded_cutoff=None, deadline=None):
            return {
                "distinct_notice_count": 0,
                "award_count": 0,
                "buyer_count": 0,
                "candidate_count": 0,
                "supplier_count": 0,
                "roles_breakdown": {},
                "fact_ids": [],
            }

        def org_supplied_brands_from_award_lines(self, org_ids, *, owner_brands, org_name=None, allowed_sources, recorded_cutoff=None, deadline=None):
            return {
                "direct_rows": [],
                "channel_rows": [
                    {"source_id": src_ok, "brand": "大疆", "notice_count": 7},
                    {"source_id": src_rev, "brand": "大疆", "notice_count": 99},
                ],
            }

    class _Identity:
        def resolve(self, *, deadline):
            return None

    class _SelectiveAuth:
        def status(self, *, deadline):
            return {"domain_service": "live"}

        def resolve(self, request=None, *, deadline):
            inputs = request.get("inputs") if isinstance(request, dict) else []
            if any(isinstance(inp, dict) and inp.get("source_id") == src_rev for inp in (inputs or ())):
                return {"allowed": False, "display": "none", "redistribution": False, "epoch": 1, "receipt": {"ok": 0}}
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1, "receipt": {"ok": 1}}

        def confirm(self, request, *, deadline):
            return {"allowed": True, "display": "full_text", "redistribution": False, "epoch": 1}

    authz = ReadAuthorization(_SelectiveAuth(), _Identity())
    handlers = routes(
        _OemFacts(),
        Evidence(),
        admit=authz.prepare,
        evidence_groups=lambda ref, deadline: [],
        org_profiles=_OemProfiles(),
    )
    user_ctx = reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")
    with reqctx.use(user_ctx):
        res = handlers["/internal/v1/data/get-organization-dossier"][1](
            {"org_id": p_oem.public_org_id, "basis": {"view": "current", "recorded_cutoff": None}, "section": "statistics"}, dl
        )
        res.before_send(dl)
    assert res.payload["statistics"]["oem_channel_notice_count"] == 7
    assert f"public:{src_ok}" in res.payload["rights_tags"]
    assert f"public:{src_rev}" not in res.payload["rights_tags"]

    # Multi-brand OEM: distinct count per source overrides sum of per-brand counts (no double-counting).
    class _MultiBrandOemFacts(_OemFacts):
        def org_supplied_brands_from_award_lines(self, org_ids, *, owner_brands, org_name=None, allowed_sources, recorded_cutoff=None, deadline=None):
            return {
                "direct_rows": [],
                "channel_rows": [
                    {"source_id": src_ok, "brand": "大疆", "notice_count": 5},
                    {"source_id": src_ok, "brand": "哈苏", "notice_count": 4},
                    {"source_id": "new-ch-src", "brand": "大疆", "notice_count": 3},
                ],
                "channel_source_distinct_counts": {src_ok: 6, "new-ch-src": 3},
            }

    handlers_mb = routes(
        _MultiBrandOemFacts(),
        Evidence(),
        admit=authz.prepare,
        evidence_groups=lambda ref, deadline: [],
        org_profiles=_OemProfiles(),
    )
    with reqctx.use(user_ctx):
        res_mb = handlers_mb["/internal/v1/data/get-organization-dossier"][1](
            {"org_id": p_oem.public_org_id, "basis": {"view": "current", "recorded_cutoff": None}, "section": "statistics"}, dl
        )
        res_mb.before_send(dl)
    assert res_mb.payload["statistics"]["oem_channel_notice_count"] == 9
    assert "public:new-ch-src" in res_mb.payload["rights_tags"]


def test_r30_buyer_total_procured_award_and_cluster_categories_coalesced(plane):
    """R30 E7: buyer statistics exposes total_procured_award_cny and preserves cluster tender categories when award has empty categories."""
    from datetime import datetime, timezone
    from sqlalchemy import text
    from miaoqia import domain_intelligence, evidence
    from miaoqia.kernel import ids

    _, dom_db, _, _, _ = plane
    buyer_oid = ids.new("org")
    t_tender = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    t_award = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    fid_t = ids.new("ntc")
    fid_a = ids.new("ntc")
    cid = ids.new("pcl")
    src = "guangzhou-ggzy"

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        for fid, t0 in ((fid_t, t_tender), (fid_a, t_award)):
            conn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version, created_at)
                    VALUES (:fid, 'INF-PROC', 'tendering.notice', :src, :sk, 0, 1, :t0)
                """),
                {"fid": fid, "src": src, "sk": f"e7-{fid}", "t0": t0},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_versions (
                        fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref,
                        changed_fields, rights_tags, observed_at, recorded_at, derivation_key
                    ) VALUES (
                        :fid, 1, '{}'::jsonb, 'sha256:' || repeat('0', 64), '0.1.0', :snp, :rev,
                        '["title"]'::jsonb, CAST(:rt AS jsonb), :t0, :t0, 'base'
                    )
                """),
                {"fid": fid, "snp": ids.new("snp"), "rev": ids.new("exr"), "rt": f'["public:{src}"]', "t0": t0},
            )
        conn.execute(
            text("""
                INSERT INTO dom_award_lines (
                    line_id, fact_id, fact_version, source_id, notice_type, cluster_id,
                    stage, stage_rank, is_stage_active, is_project_active, is_budget_active,
                    lot_key_norm, buyer_org_id, budget_cny, full_lot_award_cny,
                    region_code, categories, allocation_method, published_at, observed_at
                ) VALUES
                (:l1, :ft, 1, :src, 'tender', :cid,
                 'tender', 0, true, false, true,
                 '1', :boid, 100000000.0, NULL,
                 '440100', ARRAY['environmental_protection', 'municipal_infrastructure']::text[], 'budget_estimate', :tt, :tt),
                (:l2, :fa, 1, :src, 'award', :cid,
                 'award', 2, true, true, false,
                 '1', :boid, NULL, 892000000.0,
                 '000000', ARRAY[]::text[], 'explicit_line_price', :ta, :ta)
            """),
            {
                "l1": "awl_01JAAAAAAAAAAAAAAAAAAAAAE7", "l2": "awl_01JAAAAAAAAAAAAAAAAAAAAAE8",
                "ft": fid_t, "fa": fid_a, "src": src, "cid": cid,
                "boid": buyer_oid, "tt": t_tender, "ta": t_award,
            },
        )

    q = domain_intelligence.queries(dom_db, provenance=evidence.source_requirements(plane[0]))
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        st = q.org_statistics_from_award_lines([buyer_oid], allowed_sources=frozenset({src}))
    assert st["total_budget_cny"] == 100000000.0
    assert st["total_procured_award_cny"] == 892000000.0
    assert set(st["top_categories"]) == {"environmental_protection", "municipal_infrastructure"}
    assert st["top_regions"] == ["440100"]


def test_w3b_brand_matches_union_parity_and_lookup_roles_match_type(plane):
    """W3-B: brand_matches_summary unions award_brand_lines and dom_proc_notices_current without double-counting."""
    from datetime import datetime, timezone
    from sqlalchemy import text
    from miaoqia import domain_intelligence, evidence
    from miaoqia.kernel import ids

    _, dom_db, _, _, _ = plane
    src = "zhejiang-government-procurement"
    t0 = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    f_tender = ids.new("ntc")
    f_award = ids.new("ntc")
    cid = ids.new("pcl")
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        for fid, nt in ((f_tender, "tender"), (f_award, "award")):
            conn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version, created_at)
                    VALUES (:fid, 'INF-PROC', 'tendering.notice', :src, :sk, 0, 1, :t0)
                """),
                {"fid": fid, "src": src, "sk": f"w3b-{fid}", "t0": t0},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_versions (
                        fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref,
                        changed_fields, rights_tags, observed_at, recorded_at, derivation_key
                    ) VALUES (
                        :fid, 1, '{}'::jsonb, 'sha256:' || repeat('0', 64), '0.1.0', :snp, :rev,
                        '["title"]'::jsonb, CAST(:rt AS jsonb), :t0, :t0, 'base'
                    )
                """),
                {"fid": fid, "snp": ids.new("snp"), "rev": ids.new("exr"), "rt": f'["public:{src}"]', "t0": t0},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_proc_notices_current (
                        fact_id, current_version, source_id, notice_type, title,
                        brands, categories, published_at, published_at_source, published_at_estimated,
                        first_observed_at, observed_at, recorded_at
                    ) VALUES (
                        :fid, 1, :src, :nt, '西门子医疗CT采购',
                        ARRAY['西门子']::text[], ARRAY['medical_equipment']::text[],
                        :t0, 'notice_body', false, :t0, :t0, :t0
                    )
                """),
                {"fid": fid, "src": src, "nt": nt, "t0": t0},
            )
        conn.execute(
            text("""
                INSERT INTO dom_award_brand_lines (
                    line_id, fact_id, fact_version, source_id, notice_type, cluster_id,
                    lot_key_norm, stage, stage_rank, is_stage_active, is_project_active,
                    is_budget_active, brand, attribution_basis, published_at, observed_at
                ) VALUES (
                    'abl_01W3B000000000000000000001',
                    :fa, 1, :src, 'award', :cid,
                    '1', 'award', 2, true, true,
                    false, '西门子', 'item', :t0, :t0
                )
            """),
            {"fa": f_award, "src": src, "cid": cid, "t0": t0},
        )
        # Seed matching dom_award_lines row for medical filter check
        conn.execute(
            text("""
                INSERT INTO dom_award_lines (
                    line_id, fact_id, fact_version, source_id, notice_type, cluster_id,
                    stage, stage_rank, is_stage_active, is_project_active, is_budget_active,
                    lot_key_norm, categories, allocation_method, published_at, observed_at
                ) VALUES (
                    'awl_01W3B000000000000000000001', :fa, 1, :src, 'award', :cid,
                    'award', 2, true, true, false,
                    '1', ARRAY['medical_equipment']::text[], 'explicit_line_price', :t0, :t0
                )
            """),
            {"fa": f_award, "src": src, "cid": cid, "t0": t0},
        )
    q = domain_intelligence.queries(dom_db, provenance=evidence.source_requirements(plane[0]))
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        rows = q.brand_matches_summary(["西门子医疗"], limit=5)
    assert len(rows) == 1
    assert rows[0]["brand"] == "西门子"
    # Union of f_award (in both tables) + f_tender (current only) == 2 distinct notices, 1 award notice
    assert rows[0]["notice_count"] == 2
    assert rows[0]["award_notice_count"] == 1


def test_w41_staged_and_deferred_sources_fail_closed():
    """W4-1: staged/deferred sources must be rejected with PermissionError on direct reads and subset authz."""
    import time
    from types import SimpleNamespace

    from miaoqia.domain_intelligence.api import Basis
    from miaoqia.domain_intelligence.application.source_catalog import load_default_excluded_sources

    excluded = load_default_excluded_sources()
    assert "shaanxi-ggzy-construction" in excluded
    assert "shaanxi-government-procurement" in excluded
    assert "chnenergy-bidding" in excluded

    class _FakeFacts:
        def prepare_read(self, select, *, deadline=None):
            return SimpleNamespace(basis=Basis("current", None), fact={"id": "ntc_01W41000000000000000000001"}), [
                {"source_id": "shaanxi-ggzy-construction", "tags": ["public:shaanxi-ggzy-construction"]}
            ]

    class _FakeEvidence:
        def resolve(self, ev_id, *, deadline=None):
            return SimpleNamespace(
                snapshot_ref="snp_01W41000000000000000000001",
                source_id="shaanxi-government-procurement",
                source_key="https://example.invalid/a",
                locator={},
                snippet="x",
                context="x",
                retracted=False,
                source_url=None,
                saved_at=None,
            )

    admit_calls = []

    def _allow_admit(op, groups, deadline):
        admit_calls.append((op, groups))
        return lambda dl: None

    handlers = routes(
        _FakeFacts(),
        _FakeEvidence(),
        admit=_allow_admit,
        evidence_groups=lambda ref, deadline: [{"source_id": "shaanxi-government-procurement", "tags": ["public:shaanxi-government-procurement"]}],
    )
    dl = time.monotonic() + 10.0
    user_ctx = reqctx.Context(reqctx.Principal("u_w41", "user"), "tenant", "cell", "interactive")
    with reqctx.use(user_ctx):
        with pytest.raises(PermissionError, match="shaanxi-ggzy-construction"):
            handlers["/internal/v1/data/get-fact"][1](
                {"fact_id": "ntc_01W41000000000000000000001", "basis": {"view": "current", "recorded_cutoff": None}, "version": None},
                dl,
            )
        with pytest.raises(PermissionError, match="shaanxi-government-procurement"):
            handlers["/internal/v1/data/resolve-evidence"][1](
                {"evidence_ref": "ev_01W41000000000000000000001"},
                dl,
            )
    assert admit_calls == []








