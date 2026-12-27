"""Owner export against independent PostgreSQL stores; grants exist only inside the fixture."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from functools import partial, wraps
import http.client
from dataclasses import replace
import json
import os
import subprocess
import sys
import time
from urllib.parse import urlsplit

import psycopg
import pytest
from sqlalchemy import text

from miaoqia import evidence
from miaoqia.acquisition import MIGRATIONS as ACQ_MIGRATIONS
from miaoqia.acquisition.infrastructure.privileges import provision
from miaoqia.acquisition.infrastructure.rights import Registry
from miaoqia.domain_intelligence.application import search_projection
from miaoqia.domain_intelligence.application.search_snapshot import capture
from miaoqia.domain_intelligence.api.search_projection import owner
from miaoqia.evidence.replay import corpus_artifact
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.internal_http import Problem, peer
from miaoqia.runtime_data.search_projection import (
    CLIENT_PEER, PATH, SERVER_PEER, RegistryDiscoveryPolicy, route, server,
)

from test_facts import CORPUS, REPO, _events, _facts, plane  # noqa: F401
from test_projects import _materialize

SOURCE = "official-qzygjy"
CTX = reqctx.service("search-projection-test")
WORKER = reqctx.service("platform-public-search-workflow-worker")
FACT_UPSERTED = "domain.fact.upserted.v1"


@pytest.fixture
def export(plane, pg_factory):
    dsns, operator = pg_factory(), pg_factory()
    db.migrate(dsns["owner"], ACQ_MIGRATIONS)
    reader_name = urlsplit(dsns["app"]).username
    operator_name = urlsplit(operator["app"]).username
    provision(dsns["owner"], reader_name, operator_name)
    with psycopg.connect(dsns["owner"]) as conn:
        conn.execute("INSERT INTO acq_sources(source_id,handler,access) VALUES (%s,'test:Handler','{}')", (SOURCE,))
    reader = Registry(dsns["app"])
    operator = Registry(dsns["app"].replace(reader_name + ":", operator_name + ":"))
    try:
        with reqctx.use(CTX):
            reader.ensure_reader()
        projection = route(owner(plane[1], RegistryDiscoveryPolicy(reader, [SOURCE, "not-registered"])))
        yield projection, partial(_change_rights, operator, dsns["owner"]), reader
    finally:
        operator.close()
        reader.close()


def _ingest(plane, sample, tags, *, source=SOURCE):
    art = corpus_artifact(CORPUS / f"official-building-{sample}-20261026")
    with reqctx.use(CTX), plane[0].tx() as conn:
        result = plane[2].ingest(conn, replace(art, rights_tags=tags, source_id=source))
    return plane[3].extractions.revision(result.revisions[0])


def _facts_events(plane):
    return _events(plane[1], FACT_UPSERTED)


def _prepared(handle, event, *, context=WORKER):
    with reqctx.use(context):
        prepared = handle(event, time.monotonic() + 4)

    @wraps(prepared.before_send)
    def confirm(deadline):
        with reqctx.use(context):
            prepared.before_send(deadline)

    return replace(prepared, before_send=confirm)


def _mutations(handle, event):
    response = _prepared(handle, event)
    response.before_send(time.monotonic() + 3)
    return response.payload["mutations"]


def _change_rights(operator, owner_dsn, action, expected_epoch):
    command = {"action": action, "source_id": SOURCE, "expected_epoch": expected_epoch}
    if action == "restore_public":
        command["evidence_hash"] = "sha256:" + "a" * 64
    with reqctx.use(CTX):
        epoch = operator.command(command, "fixture-operator", "test-only decision")
    # Read the actual after-commit event from the acquisition transaction's outbox.
    with psycopg.connect(owner_dsn) as conn:
        events = conn.execute("""
            SELECT envelope FROM kernel_outbox WHERE topic='public.acquisition'
              AND partition_key=%s AND envelope->'data'->>'rights_version'=%s
        """, (SOURCE, str(epoch))).fetchall()
    ((event,),) = events
    assert event["data"]["action"] == ("withdraw" if action == "revoke_public" else "retain")
    return epoch, event


def test_exact_dto_for_notice_and_project(plane, export):
    handle, _, _ = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    events = _facts_events(plane)
    assert len(events) == 2
    notice = _facts(plane[1])[0]
    rows = [_mutations(handle, e)[0] for e in events]
    assert [row["revision"] for row in rows] == [1, 1]
    notice_row, project_row = rows
    assert notice_row["ref"] == {"kind": "notice", "domain": "INF-PROC", "id": notice["id"], "version": "1"}
    assert notice_row["title"] == notice["title"]["value"]
    assert notice_row["identifiers"][0] == notice["id"]
    assert notice_row["identifiers"][-1] == "XCXCG-2025-008"
    assert notice_row["notice_type"] == notice["notice_type"]
    assert "published_at" in notice_row
    assert notice_row["published_at_source"] in ("notice_body", "portal_list", "observed_fallback")
    assert project_row["ref"]["kind"] == "fact" and project_row["ref"]["id"].startswith("pp_")
    assert project_row["identifiers"][-1] == "XCXCG-2025-008"
    allowed = {
        "ref", "revision", "withdrawn", "source_ids", "identifiers", "region", "notice_type",
        "procurement_category", "categories", "method", "trading_system",
        "cluster_id", "is_content_dup", "is_cluster_rep", "dedup_roles",
        "project_id", "project_group_key", "project_stage", "project_notice_count",
        "buyer", "buyers", "buyer_entities", "agency", "project_owner", "winners", "winner_entries", "candidates", "rank1_candidates", "bid_entries",
        "single_source_supplier", "funding_source",
        "lot_names", "item_names", "item_specs", "brands", "brand_entries", "requirements", "scopes", "sme_policies", "sme_reserved",
        "evaluation_methods", "consortium_allowed", "authorization_required",
        "budget_cny", "max_price_cny", "award_amount_cny", "effective_amount_cny", "project_effective_amount_cny",
        "active_budget_cny", "active_max_price_cny", "active_award_amount_cny", "active_effective_amount_cny",
        "candidate_rank1_amount_cny",
        "published_at", "published_at_source", "published_at_estimated", "observed_at", "bid_submission_at", "doc_obtain_end_at", "title",
    }
    assert all(set(row) <= allowed and row["withdrawn"] is False for row in rows)
    assert notice_row["source_ids"] == [SOURCE] and project_row["source_ids"] == [SOURCE]
    assert "observed_at" in notice_row
    if notice.get("buyer", {}).get("name_raw"):
        assert notice_row["buyer"] == notice["buyer"]["name_raw"].strip()
    if project_row and notice.get("buyer", {}).get("name_raw"):
        assert project_row["buyer"] == notice["buyer"]["name_raw"].strip()
    serialized = json.dumps(rows)
    assert "public:" not in serialized and "evidence_ref" not in serialized and "text" not in serialized
    assert [_mutations(handle, e)[0] for e in events] == rows


def test_notice_chunk_projection_replays_source_withdrawal(plane, export):
    _, change_rights, registry = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    projection = owner(plane[1], RegistryDiscoveryPolicy(registry, [SOURCE]),
                       notice_chunks=evidence.notice_chunks(plane[0], plane[2].store))
    handle = route(projection)
    event = next(event for event in _facts_events(plane) if event["subject"].startswith("ntc_"))
    rows = _mutations(handle, event)
    parent, *chunks = rows
    assert 1 <= len(chunks) <= 12 and all(row["text"] and row["revision"] == parent["revision"] for row in chunks)
    for i, chunk in enumerate(chunks):
        assert chunk["ref"] == {**parent["ref"], "kind": "chunk", "id": f"{parent['ref']['id']}~{i:02d}"}
    assert _mutations(handle, event) == rows
    _, revoked = change_rights("revoke_public", 0)
    tombstones = _mutations(handle, revoked)
    assert tombstones == [{"ref": row["ref"], "withdrawn": True, "revision": row["revision"] + 1} for row in rows]
    assert _mutations(handle, revoked) == tombstones


def test_revocation_confirmation_tombstones_and_replay(plane, export):
    handle, change_rights, _ = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    events = _facts_events(plane)
    before = [_mutations(handle, e)[0] for e in events]
    in_flight = _prepared(handle, events[0])
    epoch, signal = change_rights("revoke_public", 0)
    with pytest.raises(Problem) as rejected:
        in_flight.before_send(time.monotonic() + 3)
    assert rejected.value.status == 503
    tombstones = _mutations(handle, signal)
    assert len(tombstones) == 2
    assert {row["ref"]["id"] for row in tombstones} == {row["ref"]["id"] for row in before}
    assert all(set(row) == {"ref", "revision", "withdrawn"} and row["revision"] == 2 and row["withdrawn"] for row in tombstones)
    assert _mutations(handle, signal) == tombstones
    with pytest.raises(Problem) as future:
        _mutations(handle, {**signal, "data": {**signal["data"], "rights_version": epoch + 1}})
    assert future.value.status == 503
    assert {_mutations(handle, e)[0]["revision"] for e in events} == {2}
    _, restored_signal = change_rights("restore_public", epoch)
    restored = _mutations(handle, restored_signal)
    assert len(restored) == 2 and all(row["revision"] == 3 and not row["withdrawn"] for row in restored)
    assert _mutations(handle, signal) == restored


def test_project_does_not_export_mixed_provenance_or_old_version(plane, export):
    handle, _, _ = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    project_event = _facts_events(plane)[-1]
    original = _mutations(handle, project_event)[0]
    stale_response = _prepared(handle, project_event)
    _materialize(plane, _ingest(plane, "award", [f"public:{SOURCE}", "test:special-source"]))
    notice2, project2 = _facts_events(plane)[-2:]
    assert _mutations(handle, project_event) == []
    assert _mutations(handle, notice2) == []
    with pytest.raises(Problem) as stale:
        stale_response.before_send(time.monotonic() + 3)
    assert stale.value.status == 503
    assert _mutations(handle, project2) == [
        {"ref": original["ref"], "revision": 2, "withdrawn": True},
    ]
    assert _mutations(handle, project_event) == []


def test_new_live_version_is_monotone_and_concurrent_retries_are_equal(plane, export):
    handle, _, _ = export
    revision = _ingest(plane, "tender", [f"public:{SOURCE}"])
    _materialize(plane, revision)
    e1 = _facts_events(plane)[0]
    v1 = _mutations(handle, e1)[0]
    changed = deepcopy(revision.facts)
    changed[0]["title"]["value"] = "合成更正标题"
    changed[0]["published_at"] = {**changed[0]["title"], "value": "2026-10-25T12:45:33+08:00", "precision": "second"}
    _materialize(plane, replace(revision, id="exr_" + "1" * 26, facts=changed))
    e2 = _facts_events(plane)[-1]
    assert e2["subject"] == e1["subject"] and e2["data"]["fact_version"] == 2
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(lambda _: _mutations(handle, e2)[0], range(8)))
    assert all(row == rows[0] for row in rows)
    assert rows[0]["revision"] == v1["revision"] + 1 and rows[0]["ref"]["version"] == "2"
    assert rows[0]["title"] == "合成更正标题"
    assert rows[0]["published_at"] == "2026-10-25T04:45:33Z"
    assert _mutations(handle, e1) == []


def test_unapproved_missing_or_corrupted_closure_fails_closed(plane, export):
    handle, _, reader = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    event = _facts_events(plane)[0]
    assert _mutations(route(owner(plane[1], RegistryDiscoveryPolicy(reader, []))), event) == []
    dom_owner = db.Database(plane[4]["owner"])
    try:
        with reqctx.use(CTX), dom_owner.tx() as conn:
            conn.execute(text("ALTER TABLE dom_version_requirements DISABLE TRIGGER USER"))
            conn.execute(text("UPDATE dom_version_requirements SET proof_hash='broken' WHERE fact_id=:i"), {"i": event["subject"]})
        with pytest.raises(Problem) as corrupt:
            _mutations(handle, event)
        assert corrupt.value.status == 503
        with reqctx.use(CTX), dom_owner.tx() as conn:
            conn.execute(text("DELETE FROM dom_version_requirements WHERE fact_id=:i"), {"i": event["subject"]})
        assert _mutations(handle, event) == []
    finally:
        dom_owner.close()


def test_cert_boundary_and_unsupported_or_forged_event(plane, export):
    handle, _, _ = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    event = _facts_events(plane)[0]
    evidence = _events(plane[0], "evidence.extraction.revised.v1")[0]
    assert _mutations(handle, evidence) == []
    for context in (
        reqctx.service("platform-public-search-consumer"),
        replace(WORKER, tenant="tenant", cell="cell"),
        replace(WORKER, principal=reqctx.Principal(WORKER.principal.id, "user")),
    ):
        with pytest.raises(Problem) as denied:
            _prepared(handle, event, context=context)
        assert denied.value.status == 403
    variants = [
        {**event, "source": "miaoqia/evidence"}, {**event, "miaoqiazone": "platform"},
        {**event, "subject": "wrong"}, {**event, "data": {**event["data"], "rights_tags": ["public:unverified"]}},
        {**event, "data": {**event["data"], "confidential": "unknown"}},
    ]
    for mutated in variants:
        with pytest.raises(Problem) as malformed:
            _prepared(handle, mutated)
        assert malformed.value.status == 400
    with pytest.raises(Problem) as missing:
        _prepared(handle, {**event, "data": {**event["data"], "fact_version": 999}})
    assert missing.value.status == 503


def test_source_refresh_resumes_bounded_pages_and_retries(plane, export, monkeypatch):
    handle, change_rights, _ = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    events = _facts_events(plane)
    assert len(events) == 2
    assert all(_mutations(handle, event)[0]["revision"] == 1 for event in events)
    _, signal = change_rights("revoke_public", 0)
    monkeypatch.setattr(search_projection, "MAX_BATCH", 1)
    first = _prepared(handle, signal)
    first.before_send(time.monotonic() + 3)
    assert len(first.payload["mutations"]) == 1
    assert first.payload["mutations"][0]["withdrawn"]
    cursor = first.payload["next_after"]
    assert cursor == first.payload["mutations"][0]["ref"]["id"]
    assert _prepared(handle, signal).payload == first.payload
    with reqctx.use(CTX), plane[1].tx() as conn:
        assert conn.execute(text("SELECT revision FROM dom_search_projection ORDER BY fact_id")).scalars().all() == [2, 1]
    last = _prepared(handle, {"event": signal, "after": cursor})
    last.before_send(time.monotonic() + 3)
    assert set(last.payload) == {"mutations"}
    assert len(last.payload["mutations"]) == 1
    assert last.payload["mutations"][0]["withdrawn"]
    assert last.payload["mutations"][0]["ref"]["id"] > cursor
    assert _prepared(handle, {"event": signal, "after": cursor}).payload == last.payload
    evidence_ev = _events(plane[0], "evidence.extraction.revised.v1")[0]
    with pytest.raises(Problem) as invalid:
        _prepared(handle, {"event": evidence_ev, "after": cursor})
    assert invalid.value.status == 400



def test_rebuild_page_uses_the_same_revisions_and_revalidates(plane, export):
    handle, change_rights, reader = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    events = _facts_events(plane)
    mutations = [_mutations(handle, event)[0] for event in events]
    handles = [{"id": event["subject"], "version": event["data"]["fact_version"]} for event in reversed(events)]
    projection = owner(plane[1], RegistryDiscoveryPolicy(reader, [SOURCE]))
    with reqctx.use(CTX):
        deadline = time.monotonic() + 4
        prepared = projection.prepare_snapshot_page(handles, deadline=deadline)
        prepared.confirm(deadline=deadline)
        assert prepared.mutations == sorted(mutations, key=lambda m: m["ref"]["id"])
        with pytest.raises(search_projection.ProjectionUnavailable):
            projection.prepare_snapshot_page([{**handles[0], "version": 2}], deadline=deadline)
        with pytest.raises(ValueError):
            projection.prepare_snapshot_page([handles[0], handles[0]], deadline=deadline)
        change_rights("revoke_public", 0)
        with pytest.raises(search_projection.ProjectionUnavailable):
            prepared.confirm(deadline=deadline)
        withdrawn = projection.prepare_snapshot_page(handles, deadline=deadline)
        withdrawn.confirm(deadline=deadline)
        assert all(m["withdrawn"] and m["revision"] == 2 for m in withdrawn.mutations)



def test_explicitly_selected_but_unregistered_source_is_never_discovered(plane, export):
    handle, _, _ = export
    source = "not-registered"
    _materialize(plane, _ingest(plane, "tender", [f"public:{source}"], source=source))
    (event,) = _facts_events(plane)
    assert _mutations(handle, event) == []


def test_snapshot_page_cli_uses_dedicated_rights_reader(plane, export):
    handle, _, reader = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    event = _facts_events(plane)[0]
    expected = _mutations(handle, event)
    env = {
        **os.environ,
        "MIAOQIA_PUBLIC_SEARCH_DISCOVERY_SOURCES": json.dumps([SOURCE]),
        "MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN": plane[1].engine.url.render_as_string(hide_password=False),
        "MIAOQIA_ACQUISITION_RIGHTS_READER_DSN": reader.database.engine.url.render_as_string(hide_password=False),
    }
    command = [sys.executable, "-m", "miaoqia.runtime_data.search_projection", "snapshot-page"]
    result = subprocess.run(command, input=json.dumps([{"id": event["subject"], "version": 1}]),
                            text=True, env=env, capture_output=True, timeout=10)
    assert result.returncode == 0 and json.loads(result.stdout) == {"mutations": expected}
    rejected = subprocess.run(command, input=json.dumps([{"id": event["subject"], "version": 2}]),
                              text=True, env=env, capture_output=True, timeout=10)
    assert rejected.returncode == 1 and rejected.stdout == ""


def test_rights_event_skips_never_projected_facts_when_currently_revoked(plane, export, monkeypatch):
    handle, change_rights, _ = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    events = _facts_events(plane)
    once_projected = _mutations(handle, events[0])[0]
    _, signal = change_rights("revoke_public", 0)
    monkeypatch.setattr(search_projection, "MAX_BATCH", 1)
    assert _mutations(handle, signal) == [
        {"ref": once_projected["ref"], "revision": 2, "withdrawn": True},
    ]


def _sample_search_start(broker):
    from confluent_kafka import KafkaError, KafkaException, TopicPartition
    from confluent_kafka.admin import AdminClient, NewTopic, OffsetSpec

    admin = AdminClient({"bootstrap.servers": broker})
    topics = ("public.acquisition", "public.domain", "public.entity", "public.evidence")
    for future in admin.create_topics([NewTopic(topic, 1, 1) for topic in topics], request_timeout=5).values():
        try:
            future.result(timeout=6)
        except KafkaException as exc:
            if exc.args[0].code() != KafkaError.TOPIC_ALREADY_EXISTS:
                raise
    parts = {TopicPartition(topic, 0): OffsetSpec.latest() for topic in topics}
    deadline = time.monotonic() + 8
    while True:
        try:
            offsets = admin.list_offsets(parts, request_timeout=2)
            result = {part.topic: {part.partition: value.result(timeout=3).offset} for part, value in offsets.items()}
            assert all(value == {0: 0} for value in result.values()), "requires an empty disposable Kafka broker"
            return result
        except KafkaException as exc:
            if exc.args[0].code() != KafkaError.NOT_LEADER_FOR_PARTITION or time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def test_owner_over_real_certificate_only_https(plane, export, pg_factory, tls_factory, running_server, tmp_path):
    _, change_rights, reader = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    events = _facts_events(plane)
    event = next(item for item in events if item["subject"].startswith("ntc_"))
    tls = tls_factory("owner-server", SERVER_PEER)
    projection = owner(plane[1], RegistryDiscoveryPolicy(reader, [SOURCE]),
                       notice_chunks=evidence.notice_chunks(plane[0], plane[2].store))
    listener = server(("127.0.0.1", 0), tls, projection)
    running_server(listener)
    worker = tls_factory("owner-client", CLIENT_PEER)

    def request(payload, *, headers=None, credentials=worker):
        conn = http.client.HTTPSConnection("localhost", listener.server_port, context=credentials.context(), timeout=5)
        try:
            conn.connect()
            peer(conn.sock.getpeercert(), {SERVER_PEER})
            conn.request("POST", PATH, json.dumps(payload), {"Content-Type": "application/json", **(headers or {})})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    status, live = request(event)
    assert status == 200 and live["mutations"][0]["revision"] == 1
    assert any(item["ref"]["kind"] == "chunk" for item in live["mutations"])
    status, invalid = request({**event, "data": {"fact_id": event["subject"]}})
    assert status == 400 and invalid["status"] == 400
    status, denied = request(event, headers={"Miaoqia-Context": WORKER.encode()})
    assert status in (400, 403) and denied["status"] == status
    consumer = tls_factory("owner-wrong-peer", "spiffe://miaoqia/service/platform-public-search-consumer")
    with pytest.raises((OSError, http.client.HTTPException)):
        request(event, credentials=consumer)
    open_search = os.environ.get("MIAOQIA_TEST_OPENSEARCH")
    if open_search:
        broker = os.environ.get("MIAOQIA_TEST_SEARCH_OWNER_KAFKA")
        offsets = _sample_search_start(broker) if broker else None
        manifest = capture(plane[1], page_size=projection.page_size)
        pages = []
        with reqctx.use(CTX):
            for handles in manifest["pages"]:
                deadline = time.monotonic() + 5
                prepared = projection.prepare_snapshot_page(handles, deadline=deadline)
                prepared.confirm(deadline=deadline)
                pages.append({"mutations": prepared.mutations})
        assert len(pages) == 2 and pages[0] == live
    _, signal = change_rights("revoke_public", 0)
    status, withdrawn = request(signal)
    assert status == 200
    assert withdrawn["mutations"] == [
        {"ref": row["ref"], "withdrawn": True, "revision": 2} for row in live["mutations"]
    ]

    if open_search:
        assert withdrawn["next_after"] == live["mutations"][0]["ref"]["id"]
        data = {"snapshot_id": manifest["snapshot_id"], "as_of": manifest["as_of"],
                "pages": pages, "withdrawal": signal, "replay_start": offsets}
        scenario = tmp_path / "search-owner.json"
        scenario.write_text(json.dumps(data), encoding="utf-8")
        search_db = pg_factory()
        command = ["go", "test", "./cmd/platform", "-run", "^TestPublicProjectionAgainstPythonOwner$", "-count=1", "-v"]
        run = subprocess.run(
            command, cwd=REPO / "services", timeout=45, capture_output=True, text=True,
            env=dict(os.environ, MIAOQIA_TEST_SEARCH_OWNER_URL=f"https://localhost:{listener.server_port}",
                     MIAOQIA_TEST_SEARCH_SCENARIO=str(scenario), MIAOQIA_TEST_SEARCH_DB_OWNER=search_db["owner"],
                     MIAOQIA_TEST_SEARCH_DB_APP=search_db["app"],
                     MIAOQIA_TEST_SEARCH_DB_APP_ROLE=urlsplit(search_db["app"]).username,
                     MIAOQIA_INTERNAL_TLS_CERT=worker.cert, MIAOQIA_INTERNAL_TLS_KEY=worker.key,
                     MIAOQIA_INTERNAL_TLS_CA=worker.ca),
        )
        assert run.returncode == 0 and "--- PASS: TestPublicProjectionAgainstPythonOwner" in run.stdout, run.stdout + run.stderr


def test_distinct_facts_project_concurrently_without_global_lock_contention(plane, export):
    import threading

    _, _, reader = export
    _materialize(plane, _ingest(plane, "tender", [f"public:{SOURCE}"]))
    events = _facts_events(plane)
    assert len(events) == 2  # notice + project (distinct fact_ids)

    base_policy = RegistryDiscoveryPolicy(reader, [SOURCE])
    barrier = threading.Barrier(2, timeout=3.0)

    class BarrierPolicy:
        def resolve(self, source_ids, *, deadline):
            # Both threads must enter resolve() simultaneously INSIDE their DB transactions
            # (proving shared global + distinct per-fact locks do NOT block each other).
            barrier.wait()
            return base_policy.resolve(source_ids, deadline=deadline)

    projection = owner(plane[1], BarrierPolicy())
    handle = route(projection)

    def run_one(ev):
        with reqctx.use(WORKER):
            prepared = handle(ev, time.monotonic() + 5)
        return prepared.payload["mutations"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run_one, events))

    assert len(results) == 2
    assert all(len(muts) == 1 and muts[0]["revision"] == 1 for muts in results)

    # Now verify RIGHTS_CHANGED exclusive global lock strictly blocks concurrent FACT_UPSERTED
    # until the RIGHTS_CHANGED transaction commits.
    _, revoked_event = export[1]("revoke_public", 0)
    rights_entered = threading.Event()
    release_rights = threading.Event()
    fact_entered_after_release = {"ok": False}

    class SerializingPolicy:
        def resolve(self, source_ids, *, deadline):
            res = base_policy.resolve(source_ids, deadline=deadline)
            if not rights_entered.is_set():
                rights_entered.set()
                release_rights.wait(timeout=3.0)
            else:
                fact_entered_after_release["ok"] = release_rights.is_set()
            return res

    ser_handle = route(owner(plane[1], SerializingPolicy()))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_rights = pool.submit(lambda: _prepared(ser_handle, revoked_event))
        assert rights_entered.wait(timeout=3.0)
        f_fact = pool.submit(lambda: _prepared(ser_handle, events[0]))
        time.sleep(0.08)
        assert not f_fact.done(), "FACT_UPSERTED must block while RIGHTS_CHANGED holds exclusive global lock"
        release_rights.set()
        r_rights = f_rights.result(timeout=5.0)
        r_fact = f_fact.result(timeout=5.0)
    assert r_rights.payload["mutations"] and r_fact.payload["mutations"]
    assert fact_entered_after_release["ok"] is True


def test_extract_search_metadata_fields_full_cleaned_notice():
    from miaoqia.domain_intelligence.domain.notice_projection import (
        effective_region_code,
        extract_search_metadata_fields,
    )

    fact = {
        "id": "ntc_01M89W00000000000000000001",
        "version": 2,
        "notice_type": "award",
        "procurement_category": "services",
        "method": "open_tender",
        "trading_system": "government_procurement",
        "notice_code": {"value": "HY-2026-001"},
        "project_code": {"value": "PRJ-2026-888"},
        "approval_code": {"value": "2601-430400-04-01-123456"},
        "buyer": {"name_raw": "衡阳市中心医院", "uscc": "12430400445339123X"},
        "agency": {"name_raw": "湖南测试招标代理有限公司", "uscc": "91430400MA4L00001A"},
        "project_owner": {"name_raw": "衡阳市卫健建设中心"},
        "funding_source": {"value": "市级财政资金"},
        "budget": {"value": "2500000.00", "currency": "CNY"},
        "max_price": {"value": "2450000.00", "currency": "CNY"},
        "subject_categories": [{"category": {"code": "education_research"}}],
        "lots": [
            {
                "items": [{"categories": [{"code": "security_weak_current"}]}],
                "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-10T01:30:00Z"}}],
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "price_kind": "total",
                        "price": {"value": "2380000.50", "currency": "CNY"},
                        "bidder": {"name_raw": "中软国际科技服务有限公司", "uscc": "91110108700000001B"},
                    }
                ],
            }
        ],
    }
    meta = extract_search_metadata_fields(fact)
    assert meta["procurement_category"] == "services"
    assert meta["method"] == "open_tender"
    assert meta["trading_system"] == "government_procurement"
    assert meta["categories"] == ["education_research", "security_weak_current"]
    assert meta["buyer"] == "衡阳市中心医院"
    assert meta["agency"] == "湖南测试招标代理有限公司"
    assert meta["project_owner"] == "衡阳市卫健建设中心"
    assert meta["winners"] == ["中软国际科技服务有限公司"]
    assert meta["funding_source"] == "市级财政资金"
    assert meta["budget_cny"] == 2500000.0
    assert meta["max_price_cny"] == 2450000.0
    assert meta["award_amount_cny"] == 2380000.5
    assert meta["bid_submission_at"].isoformat() == "2026-12-10T01:30:00+00:00"
    assert set(meta["extra_identifiers"]) == {
        "HY-2026-001", "PRJ-2026-888", "2601-430400-04-01-123456",
        "12430400445339123X", "91430400MA4L00001A", "91110108700000001B",
    }

    # Non-CNY currency and result_details_pending must never produce *_cny fields.
    usd_fact = {"id": "ntc_01M89W00000000000000000002", "notice_type": "tender", "budget": {"value": "1000", "currency": "USD"}}
    assert "budget_cny" not in extract_search_metadata_fields(usd_fact)
    pending_award = {**fact, "result_details_pending": True}
    assert "award_amount_cny" not in extract_search_metadata_fields(pending_award)

    # Slice 2 rich lot/item/requirement/condition/awarded_item metadata & lot-sum budget/max_price fallback.
    rich_fact = {
        "id": "ntc_01M89W00000000000000000003",
        "version": 1,
        "notice_type": "award",
        "single_source_supplier": {"name_raw": "迈瑞医疗国际有限公司", "uscc": "914403007084678371"},
        "lots": [
            {
                "lot_key": "1",
                "name": {"value": "超声影像核心包"},
                "procurement_category": "goods",
                "budget": {"value": "1500000.004", "currency": "CNY"},
                "max_price": {"value": "1400000.00", "currency": "CNY"},
                "evaluation_method": "comprehensive_scoring",
                "consortium_allowed": False,
                "authorization_required": True,
                "items": [{
                    "name": {"value": "便携式彩超"},
                    "spec": {"value": "全身应用型"},
                    "brand_required": {"value": "GE"},
                    "model_required": {"value": "LOGIQ"},
                }],
                "requirements": [{
                    "kind": "qualification",
                    "text": {"value": "具备医疗器械经营许可证"},
                    "grade_required": {"value": "二级及以上"},
                }],
                "conditions": {
                    "scope": {"value": "全院超声主机供货安装调试"},
                    "sme_policy": {"value": "专门面向中小企业采购"},
                },
                "deadlines": [{"type": "doc_obtain_end", "at": {"value": "2026-12-05T09:00:00Z"}}],
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "price": {"value": "2800000.00", "currency": "CNY"},
                    "bidder": {"name_raw": "迈瑞医疗国际有限公司"},
                    "awarded_items": [{
                        "name": {"value": "彩色多普勒超声诊断仪"},
                        "brand": {"value": "迈瑞"},
                        "model": {"value": "Resona R9"},
                    }],
                }],
            },
            {
                "lot_key": "2",
                "procurement_category": "goods",
                "budget": {"value": "1500000.004", "currency": "CNY"},
                "max_price": {"value": "1450000.00", "currency": "CNY"},
                "consortium_allowed": False,
            },
        ],
    }
    rmeta = extract_search_metadata_fields(rich_fact)
    assert rmeta["procurement_category"] == "goods"
    assert rmeta["single_source_supplier"] == "迈瑞医疗国际有限公司"
    assert "914403007084678371" in rmeta["extra_identifiers"]
    assert rmeta["lot_names"] == ["超声影像核心包"]
    assert rmeta["item_names"] == ["便携式彩超", "彩色多普勒超声诊断仪"]
    assert rmeta["item_specs"] == ["全身应用型", "LOGIQ", "Resona R9"]
    assert rmeta["brands"] == ["GE", "迈瑞"]
    assert rmeta["requirements"] == ["具备医疗器械经营许可证", "二级及以上"]
    assert rmeta["scopes"] == ["全院超声主机供货安装调试"]
    assert rmeta["sme_policies"] == ["专门面向中小企业采购"]
    assert rmeta["evaluation_methods"] == ["comprehensive_scoring"]
    assert rmeta["consortium_allowed"] is False
    assert rmeta["authorization_required"] is True
    assert rmeta["budget_cny"] == 3000000.01
    assert rmeta["max_price_cny"] == 2850000.0
    assert rmeta["award_amount_cny"] == 2800000.0
    assert rmeta["effective_amount_cny"] == 2800000.0
    assert rmeta["doc_obtain_end_at"].isoformat() == "2026-12-05T09:00:00+00:00"

    # Top-level non-CNY budget/max_price must NOT fall through to CNY lot sums (Go authority parity).
    usd_top_cny_lot = {
        "id": "ntc_01M89W00000000000000000004",
        "notice_type": "tender",
        "budget": {"value": "100000", "currency": "USD"},
        "max_price": {"value": "95000", "currency": "USD"},
        "lots": [{"lot_key": "1", "budget": {"value": "700000", "currency": "CNY"}, "max_price": {"value": "650000", "currency": "CNY"}}],
    }
    umeta = extract_search_metadata_fields(usd_top_cny_lot)
    assert "budget_cny" not in umeta
    assert "max_price_cny" not in umeta

    # Negated SME policy phrases must never be indexed as positive SME reservation signals.
    negated_sme = {
        "id": "ntc_01M89W00000000000000000005",
        "notice_type": "tender",
        "lots": [
            {"lot_key": "1", "conditions": {"sme_policy": {"value": "非专门面向中小企业采购"}}},
            {"lot_key": "2", "conditions": {"sme_policy": {"value": "是否专门面向中小企业采购：否"}}},
            {"lot_key": "3", "conditions": {"sme_policy": {"value": "不面向中小企业"}}},
            {"lot_key": "4", "conditions": {"sme_policy": {"value": "专门面向中小企业预留采购份额"}}},
        ],
    }
    sme_meta = extract_search_metadata_fields(negated_sme)
    assert sme_meta["sme_policies"] == ["专门面向中小企业预留采购份额"]
    assert "effective_amount_cny" not in umeta

    # Worst-case 32-notice enriched CJK export page must stay strictly under SEARCH_EXPORT_MAX_BODY (1 MiB)
    # under BOTH ensure_ascii=True (internal_http) and ensure_ascii=False (search_build) serialization.
    from miaoqia.kernel.jsoncodec import loads as strict_loads
    from miaoqia.runtime_data.search_projection import SEARCH_EXPORT_MAX_BODY

    heavy_fact = {
        "id": "ntc_01M89W00000000000000000005",
        "version": 1,
        "notice_type": "award",
        "buyer": {"name_raw": "某市第一人民医院" * 20, "uscc": "12430400445339123X"},
        "agency": {"name_raw": "某省招标代理公司" * 20, "uscc": "91430400MA4L00001A"},
        "project_owner": {"name_raw": "某市卫健建设中心" * 20},
        "single_source_supplier": {"name_raw": "某医疗科技公司" * 20},
        "funding_source": {"value": "财政专项资金" * 15},
        "lots": [
            {
                "lot_key": str(i),
                "name": {"value": f"标包名称第{i}包" + "核心设备采购" * 15},
                "items": [{"name": {"value": f"标的{i}_{j}" + "彩色多普勒超声" * 10}, "spec": {"value": f"参数{i}_{j}" + "高频探头" * 10}, "brand_required": {"value": f"品牌{i}_{j}" + "迈瑞" * 5}} for j in range(10)],
                "requirements": [{"kind": "qualification", "text": {"value": f"资质要求{i}_{j}" + "医疗器械经营许可证" * 10}} for j in range(10)],
                "conditions": {"scope": {"value": f"采购范围{i}" + "全院安装调试维保" * 30}, "sme_policy": {"value": f"政策{i}" + "专门面向中小企业" * 20}},
                "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": f"中标供应商{i}_{j}" + "科技有限公司" * 10}} for j in range(10)],
            }
            for i in range(4)
        ],
    }
    heavy_meta = extract_search_metadata_fields(heavy_fact)
    page_32 = {
        "mutations": [
            {
                "ref": {"kind": "notice", "domain": "INF-PROC", "id": f"ntc_01M89W000000000000000000{idx:02d}", "version": "1"},
                "revision": 1,
                "withdrawn": False,
                "identifiers": [f"ntc_01M89W000000000000000000{idx:02d}", "PRJ-2026-888"],
                "title": "某市三甲医院高端医疗设备采购中标结果公告" * 3,
                **heavy_meta,
            }
            for idx in range(32)
        ]
    }
    raw_ascii = json.dumps(page_32, separators=(",", ":"), allow_nan=False).encode("utf-8")
    raw_utf8 = json.dumps(page_32, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    assert len(raw_utf8) < SEARCH_EXPORT_MAX_BODY
    assert len(raw_ascii) < SEARCH_EXPORT_MAX_BODY
    assert strict_loads(raw_ascii, max_body=SEARCH_EXPORT_MAX_BODY)["mutations"][0]["brands"]

    # Junk table header labels / clauses in buyer or winner are filtered, and semicolon-joined winners split cleanly.
    junk_fact = {
        "id": "ntc_01M89W00000000000000000006",
        "version": 1,
        "notice_type": "award",
        "buyer": {"name_raw": "名称"},
        "agency": {"name_raw": "一、项目基本情况\n名称：某某机构"},
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "包件号；安徽康健医疗科技有限公司; 合肥联创信息股份有限公司; 名称"},
                    }
                ],
            }
        ],
    }
    junk_meta = extract_search_metadata_fields(junk_fact)
    assert "buyer" not in junk_meta
    assert "agency" not in junk_meta
    assert junk_meta["winners"] == ["安徽康健医疗科技有限公司", "合肥联创信息股份有限公司"]

    # Slice 2C: split multi-brand strings and strip credit-code suffixes / consortium role prefixes from winners.
    split_fact = {
        "id": "ntc_01M89W00000000000000000007",
        "version": 1,
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "items": [{"name": {"value": "管材"}, "brand_required": {"value": "联塑、中财管道、顾地、金牛管业"}}],
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "联合体牵头人：铜陵明川建设有限公司（统一社会信用代码：91340700MA2U12345X）"},
                    }
                ],
            }
        ],
    }
    split_meta = extract_search_metadata_fields(split_fact)
    assert split_meta["brands"] == ["联塑", "中财管道", "顾地", "金牛管业"]
    assert split_meta["winners"] == ["铜陵明川建设有限公司"]

    # Slice 2B flexible_attributes, semantic_tags, and decision_brief fit under 1 MiB across 32 worst-case notices.
    heavy_fact["semantic_tags"] = [{"tag": f"语义标签{i}_智慧医疗"} for i in range(10)]
    heavy_fact["flexible_attributes"] = [{"key": f"属性{i}", "value": f"三年原厂全免费质保服务条款_{i}"} for i in range(12)]
    heavy_fact["decision_brief"] = {"summary": "某市三甲医院高端超声设备采购中标结果，核心产品为迈瑞彩超，要求三年全免费质保与原厂授权。"}
    heavy_meta_2b = extract_search_metadata_fields(heavy_fact)
    assert heavy_meta_2b["semantic_tags"] and heavy_meta_2b["flexible_attributes"]
    assert heavy_meta_2b["decision_brief"].startswith("某市三甲医院")
    page_32_2b = {
        "mutations": [
            {
                "ref": {"kind": "notice", "domain": "INF-PROC", "id": f"ntc_01M89W000000000000000000{idx:02d}", "version": "1"},
                "revision": 1,
                "withdrawn": False,
                "identifiers": [f"ntc_01M89W000000000000000000{idx:02d}", "PRJ-2026-888"],
                "title": "某市三甲医院高端医疗设备采购中标结果公告" * 3,
                **heavy_meta_2b,
            }
            for idx in range(32)
        ]
    }
    raw_ascii_2b = json.dumps(page_32_2b, separators=(",", ":"), allow_nan=False).encode("utf-8")
    assert len(raw_ascii_2b) < SEARCH_EXPORT_MAX_BODY

    # Slice 2D: junk brand filtering, consortium winner splitting, and SME artifact/price-discount hygiene.
    d2_fact = {
        "id": "ntc_01M89W00000000000000000008",
        "version": 1,
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "items": [{"name": {"value": "管材"}, "brand_required": {"value": "详见清单、联塑、国产品牌、油品需与中国石油提供油品相同"}}],
                "conditions": {"sme_policy": {"value": "£ 专门面向中小企业采购"}},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "中国建筑第八工程局有限公司，联合体成员：合肥建工集团有限公司"},
                    }
                ],
            }
        ],
    }
    d2_meta = extract_search_metadata_fields(d2_fact)
    assert d2_meta["brands"] == ["联塑"]
    assert d2_meta["winners"] == ["中国建筑第八工程局有限公司", "合肥建工集团有限公司"]
    assert d2_meta["sme_policies"] == ["专门面向中小企业采购"]

    non_reserved_sme_fact = {
        "id": "ntc_01M89W00000000000000000009",
        "version": 1,
        "notice_type": "tender",
        "lots": [{"lot_key": "1", "conditions": {"sme_policy": {"value": "预留采购份额或价格折扣"}}}],
    }
    assert "sme_policies" not in extract_search_metadata_fields(non_reserved_sme_fact)

    # Slice 2E: unit-price max_price guard, Wingdings/unchecked SME cleanup, title-leak SME rejection,
    # consortium wrapper dedup + bracket trim, paren-safe brand splitting + instructional brand rejection.
    e_fact = {
        "id": "ntc_01M89W00000000000000000010",
        "version": 1,
        "notice_type": "award",
        "budget": {"value": "1119800", "currency": "CNY"},
        "max_price": {"value": "6193.8", "currency": "CNY"},
        "lots": [
            {
                "lot_key": "1",
                "items": [{"name": {"value": "试剂"}, "brand_required": {"value": "英潍捷基（Invitrogen/Thermo Fisher）、按附件要求、华为"}}],
                "conditions": {"sme_policy": {"value": "þ专门面向：þ中小企业 ¨小微企业 ¨监狱企业 ¨福利性单位。"}},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "龙邦建设股份有限公司和合肥工业大学设计院（集团）有限公司联合体"},
                        "consortium_members": [
                            {"name_raw": "龙邦建设股份有限公司"},
                            {"name_raw": "合肥工业大学设计院（集团）有限公司"},
                        ],
                    },
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "【润建股份有限公司（联合体单位：河南华兴勘测设计有限公司）"},
                    },
                ],
            }
        ],
    }
    e_meta = extract_search_metadata_fields(e_fact)
    assert "max_price_cny" not in e_meta
    assert e_meta["sme_policies"] == ["专门面向：中小企业。"]
    assert e_meta["brands"] == ["赛默飞", "华为"]
    assert e_meta["winners"] == [
        "龙邦建设股份有限公司",
        "合肥工业大学设计院(集团)有限公司",
        "润建股份有限公司",
        "河南华兴勘测设计有限公司",
    ]
    title_leak_sme = {
        "id": "ntc_01M89W00000000000000000011",
        "version": 1,
        "notice_type": "tender",
        "lots": [{"lot_key": "1", "conditions": {"sme_policy": {"value": "西宁神鹰复合材料科技有限公司2026年度中小企业数字化转型项目询比公告"}}}],
    }
    assert "sme_policies" not in extract_search_metadata_fields(title_leak_sme)

    # Slice 3B: search_keywords projection, expanded 1536B decision_brief, and inverted deadline suppression.
    long_brief_3b = "核心设备磁共振MRI支持原厂授权及三年质保。" * 25  # ~1275 UTF-8 bytes (>512, <1536)
    fact_3b = {
        "id": "ntc_01M89W00000000000000000012",
        "version": 1,
        "notice_type": "tender",
        "published_at": {"value": "2026-12-01T00:00:00Z"},
        "search_keywords": [{"keyword": "磁共振"}, {"keyword": "MRI"}, {"keyword": "原厂授权"}],
        "decision_brief": {"summary": long_brief_3b},
        "lots": [{
            "lot_key": "1",
            "deadlines": [
                {"type": "bid_submission", "at": {"value": "2026-01-04T01:00:00Z"}},  # inverted >180d before pub -> suppressed!
                {"type": "doc_obtain_end", "at": {"value": "2025-12-15T09:00:00Z"}},  # inverted >180d before pub -> suppressed!
            ],
        }],
    }
    meta_3b = extract_search_metadata_fields(fact_3b)
    assert meta_3b["search_keywords"] == ["磁共振", "MRI", "原厂授权"]
    assert 512 < len(meta_3b["decision_brief"].encode("utf-8")) <= 1536
    assert "bid_submission_at" not in meta_3b and "doc_obtain_end_at" not in meta_3b

    # Non-inverted valid deadline (30d after pub) is retained cleanly.
    fact_3b["lots"][0]["deadlines"] = [{"type": "bid_submission", "at": {"value": "2027-01-04T01:00:00Z"}}]
    meta_3b_ok = extract_search_metadata_fields(fact_3b)
    assert meta_3b_ok["bid_submission_at"].year == 2027

    # Slice 4B: candidates + observed_at projection and unified brand normalization/harvesting.
    fact_4b = {
        "id": "ntc_01M89W00000000000000000013",
        "version": 1,
        "notice_type": "candidate",
        "observed_at": "2026-12-03T04:00:00+00:00",
        "title": {"value": "某智慧园区及医疗设备候选人公示"},
        "search_keywords": [
            {"keyword": "H3C交换机"},
            {"keyword": "迈瑞医疗监护仪"},
            {"keyword": "page setup & charge control"},
        ],
        "lots": [{
            "lot_key": "1",
            "items": [
                {"name": {"value": "管材"}, "brand_required": {"value": "联塑牌"}},
                {"name": {"value": "润滑油"}, "brand_required": {"value": "壳牌"}},
                {"name": {"value": "云平台"}, "brand_required": {"value": "华为云、北京、深圳、广东"}},
            ],
            "bid_results": [
                {"stage": "candidate", "rank": 2, "bidder": {"name_raw": "候选乙公司"}},
                {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "候选甲公司"}},
                {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "候选甲公司"}},
            ],
        }],
    }
    meta_4b = search_projection._metadata(fact_4b)
    assert meta_4b["observed_at"] == "2026-12-03T04:00:00Z"
    assert meta_4b["candidates"] == ["候选甲公司", "候选乙公司"]
    assert meta_4b["brands"] == ["联塑", "壳牌", "华为"]
    assert "GE" not in meta_4b["brands"]
    for geo in ("北京", "深圳", "广东"):
        assert geo not in meta_4b["brands"]

    # Slice 4C parity: ambiguous brand context guards + strong-brand zero-token scan.
    kylin_false = {
        "id": "ntc_01M89W00000000000000000014",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "麒麟水厂及麒麟复烤厂保洁服务招标公告"},
        "search_keywords": [{"keyword": "麒麟复烤厂"}, {"keyword": "麒麟水厂"}],
    }
    assert "brands" not in extract_search_metadata_fields(kylin_false)

    kylin_true = {
        "id": "ntc_01M89W00000000000000000015",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "银河麒麟操作系统采购项目"},
    }
    assert extract_search_metadata_fields(kylin_true)["brands"] == ["麒麟"]

    neusoft_it = {
        "id": "ntc_01M89W00000000000000000016",
        "version": 1,
        "notice_type": "candidate",
        "title": {"value": "中国移动行业网关升级项目"},
        "subject_categories": [{"category": {"code": "it_software"}}],
        "search_keywords": [{"keyword": "东软网关"}],
    }
    assert "brands" not in extract_search_metadata_fields(neusoft_it)

    neusoft_med = {
        "id": "ntc_01M89W00000000000000000017",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "东软128排CT设备采购项目"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
    }
    assert extract_search_metadata_fields(neusoft_med)["brands"] == ["东软医疗"]

    strong_brief = {
        "id": "ntc_01M89W00000000000000000018",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "迈瑞彩超设备采购项目"},
        "decision_brief": {"summary": "拟采用海康威视及超聚变方案完成园区与影像中心建设。"},
    }
    assert extract_search_metadata_fields(strong_brief)["brands"] == ["迈瑞"]


def test_stage1_notice_project_fields_and_pp_fanout_pagination(plane, export, monkeypatch):
    handle, _, _ = export
    rev_n1 = _ingest(plane, "tender", [f"public:{SOURCE}"])
    _materialize(plane, rev_n1)
    ev_n1, _ = _facts_events(plane)
    mut_n1 = _mutations(handle, ev_n1)[0]
    nid1 = mut_n1["ref"]["id"]
    pid = mut_n1["project_id"]
    assert pid.startswith("pp_")
    assert mut_n1["project_group_key"] == mut_n1["cluster_id"]
    assert mut_n1["project_group_key"].startswith("pcl_")
    assert mut_n1["project_stage"] == "announced"
    assert mut_n1["project_notice_count"] == 1
    assert mut_n1["is_content_dup"] is False
    assert mut_n1["is_cluster_rep"] is True

    # Add second notice (award -> project stage transitions to awarded with 2 notices)
    rev_n2 = _ingest(plane, "award", [f"public:{SOURCE}"])
    _materialize(plane, rev_n2)
    ev_n2, ev_pp2 = _facts_events(plane)[-2:]
    nid2 = ev_n2["data"]["fact_id"]
    assert ev_pp2["data"]["fact_id"] == pid and ev_pp2["data"]["fact_version"] == 2

    monkeypatch.setattr(search_projection, "MAX_BATCH", 1)
    ordered_expected = sorted([nid1, nid2, pid])
    collected = []
    after = ""
    while True:
        body = {"event": ev_pp2, "after": after} if after else ev_pp2
        prep = _prepared(handle, body)
        assert len(prep.payload["mutations"]) == 1
        collected.append(prep.payload["mutations"][0])
        prep.before_send(time.monotonic() + 5)
        nxt = prep.payload.get("next_after")
        if not nxt:
            break
        after = nxt
    assert [m["ref"]["id"] for m in collected] == ordered_expected
    for m in collected:
        if m["ref"]["kind"] == "notice":
            assert m["project_id"] == pid
            assert m["project_group_key"] == mut_n1["project_group_key"]
            assert m["project_stage"] == "awarded"
            assert m["project_notice_count"] == 2

    # Notice v2 retains project linkage and fans out across cluster siblings.
    v2_facts = deepcopy(list(rev_n1.facts))
    v2_facts[0]["title"]["value"] = "更正后的项目化招标公告"
    _materialize(plane, replace(rev_n1, id="exr_" + "2" * 26, facts=tuple(v2_facts)))
    ev_n1_v2 = _facts_events(plane)[-1]
    monkeypatch.setattr(search_projection, "MAX_BATCH", 32)
    mut_n1_v2 = next(m for m in _mutations(handle, ev_n1_v2) if m["ref"]["id"] == nid1)
    assert mut_n1_v2["ref"]["id"] == nid1 and mut_n1_v2["ref"]["version"] == "2"
    assert mut_n1_v2["project_id"] == pid and mut_n1_v2["project_group_key"] == mut_n1["project_group_key"]

    # Unlinked notice gets its own isolated singleton pcl_ cluster without project_id.
    unlinked_facts = deepcopy(list(rev_n1.facts))
    unlinked_facts[0].pop("project_code", None)
    unlinked_facts[0].pop("buyer", None)
    unlinked_facts[0]["notice_code"] = {**unlinked_facts[0]["title"], "value": "NO-PROJ-CODE-001"}
    unlinked_facts[0]["title"] = {**unlinked_facts[0]["title"], "value": "独立未关联项目招标公告"}
    _materialize(plane, replace(rev_n1, id="exr_" + "3" * 26, source_key="unlinked-src-key", facts=tuple(unlinked_facts)))
    ev_unlinked = _facts_events(plane)[-1]
    mut_unlinked = _mutations(handle, ev_unlinked)[0]
    assert "project_id" not in mut_unlinked
    assert mut_unlinked["project_stage"] == "announced"
    assert mut_unlinked["project_group_key"] == mut_unlinked["cluster_id"]
    assert mut_unlinked["project_group_key"].startswith("pcl_")
    assert mut_unlinked["project_group_key"] != mut_n1["project_group_key"]

    # Explicit M4.1 audit hygiene: codeless notice WITH a clean named buyer (>=4 core chars) mints a pp_* singleton.
    buyer_singleton_facts = deepcopy(list(rev_n1.facts))
    buyer_singleton_facts[0].pop("project_code", None)
    buyer_singleton_facts[0]["notice_code"] = {**buyer_singleton_facts[0]["title"], "value": "BUYER-SINGLETON-001"}
    buyer_singleton_facts[0]["title"] = {**buyer_singleton_facts[0]["title"], "value": "独立有采购人项目招标公告"}
    _materialize(plane, replace(rev_n1, id="exr_" + "9" * 26, source_key="buyer-singleton-src-key", facts=tuple(buyer_singleton_facts)))
    ev_buyer_singleton = _facts_events(plane)[-1]
    assert str(ev_buyer_singleton["data"]["fact_id"]).startswith("pp_")
    mut_buyer_singleton = _mutations(handle, ev_buyer_singleton)[0]
    assert str(mut_buyer_singleton["ref"]["id"]).startswith("pp_")

    # Mixed-provenance notice must NOT leak stage or cluster membership onto pure-public notice.
    mix_pub_facts = deepcopy(list(rev_n1.facts))
    mix_pub_facts[0]["project_code"]["value"] = "MIXED-PROV-001"
    mix_pub_facts[0]["title"]["value"] = "混合来源测试项目招标公告"
    _materialize(plane, replace(rev_n1, id="exr_" + "4" * 26, source_key="mix-pub-key", facts=tuple(mix_pub_facts)))
    ev_mix_pub = _facts_events(plane)[-2]

    mix_spec_facts = deepcopy(list(rev_n2.facts))
    mix_spec_facts[0]["project_code"]["value"] = "MIXED-PROV-001"
    mix_spec_facts[0]["title"]["value"] = "混合来源测试项目中标公告"
    _materialize(plane, replace(rev_n2, id="exr_" + "5" * 26, source_key="mix-spec-key", rights_tags=(f"public:{SOURCE}", "test:special-source"), facts=tuple(mix_spec_facts)))
    ev_mix_pp = _facts_events(plane)[-1]

    mut_mix_pub = _mutations(handle, ev_mix_pub)[0]
    assert "project_id" not in mut_mix_pub
    assert mut_mix_pub.get("project_stage") == "announced"
    assert mut_mix_pub["project_group_key"] == mut_mix_pub["cluster_id"]
    assert mut_mix_pub["project_group_key"].startswith("pcl_")
    assert _mutations(handle, ev_mix_pp) == []


def test_wave1_sanitizes_amounts_dates_and_fallback_stage_in_projection(plane, export):
    handle, _, _ = export
    rev = _ingest(plane, "tender", [f"public:{SOURCE}"])
    dirty = deepcopy(list(rev.facts))
    prov = deepcopy(dirty[0]["title"]["prov"])
    dirty[0]["project_code"]["value"] = "/"
    dirty[0]["budget"] = {"value": "152445376900", "currency": "CNY", "raw": "15244537.69万元", "prov": prov}
    dirty[0]["max_price"] = {"value": "50000000001", "currency": "CNY", "raw": "500.00000001亿元", "prov": prov}
    dirty[0]["published_at"] = {**dirty[0]["title"], "value": "2029-10-29T00:00:00Z", "precision": "second"}
    _materialize(plane, replace(rev, id="exr_" + "6" * 26, source_key="wave1-dirty-key", facts=tuple(dirty)))
    dirty_events = [e for e in _facts_events(plane) if e["data"]["fact_id"].startswith("ntc_") or e["data"]["fact_id"].startswith("pp_")]
    ev_ntc = next(e for e in reversed(dirty_events) if e["data"]["object_type"] == "tendering.notice")
    ev_pp = next(e for e in reversed(dirty_events) if e["data"]["object_type"] == "tendering.procurement_project")
    muts = _mutations(handle, ev_ntc)
    pp_mut = _mutations(handle, ev_pp)[0]
    assert len(muts) >= 1
    notice_mut = muts[0]
    assert notice_mut["source_ids"] == [SOURCE]
    assert notice_mut["project_id"] == ev_pp["subject"]
    assert "/" not in (pp_mut.get("identifiers") or [])
    assert notice_mut["project_stage"] == "announced"
    assert notice_mut["project_group_key"] == notice_mut["cluster_id"]
    assert notice_mut["project_group_key"].startswith("pcl_")
    assert "budget_cny" not in notice_mut
    assert "max_price_cny" not in notice_mut
    assert "effective_amount_cny" not in notice_mut
    assert notice_mut["published_at"] == notice_mut["observed_at"]
    assert notice_mut["published_at_source"] == "observed_fallback"
    assert notice_mut["published_at_estimated"] is True
    assert "observed_at" in notice_mut
    for piece in muts[1:]:
        assert piece["source_ids"] == [SOURCE]
        assert "published_at" not in piece

    # Generic short-title unlinked pending_buyer notice still derives fallback project_stage and stays without project_id,
    # while informative-title buyerless award mints an optional-buyer pp_* with project_id populated (M4.1).
    rev_nb = _ingest(plane, "award", [f"public:{SOURCE}"])
    no_buyer_short = deepcopy(list(rev_nb.facts))
    no_buyer_short[0].pop("project_code", None)
    no_buyer_short[0].pop("buyer", None)
    no_buyer_short[0]["title"]["value"] = "中标公告"
    no_buyer_short[0]["lots"] = [{"lot_key": "1", "name": {"value": "测试独立标包", "prov": deepcopy(no_buyer_short[0]["title"]["prov"])}}]
    _materialize(plane, replace(rev_nb, id="exr_" + "7" * 26, source_key="wave1-nobuyer-key", facts=tuple(no_buyer_short)))
    ev_nb = next(e for e in reversed(_facts_events(plane)) if e["data"]["object_type"] == "tendering.notice")
    nb_mut = _mutations(handle, ev_nb)[0]
    assert "project_id" not in nb_mut
    assert nb_mut["project_stage"] == "awarded"
    assert nb_mut["project_group_key"].startswith("pcl_")

    no_buyer_long = deepcopy(list(rev_nb.facts))
    no_buyer_long[0].pop("project_code", None)
    no_buyer_long[0].pop("buyer", None)
    no_buyer_long[0]["title"]["value"] = "独立无采购人中标结果测试公告2026"
    no_buyer_long[0]["lots"] = [{"lot_key": "1", "name": {"value": "测试独立标包2", "prov": deepcopy(no_buyer_long[0]["title"]["prov"])}}]
    _materialize(plane, replace(rev_nb, id="exr_" + "8" * 26, source_key="wave1-nobuyer-long-key", facts=tuple(no_buyer_long)))
    ev_nb_long = next(e for e in reversed(_facts_events(plane)) if e["data"]["object_type"] == "tendering.notice")
    nb_long_mut = _mutations(handle, ev_nb_long)[0]
    assert nb_long_mut.get("project_id", "").startswith("pp_")
    assert nb_long_mut["project_stage"] == "awarded"


def test_wave4a_project_deadline_inheritance_for_amendment(plane, export):
    """Amendment lacking its own bid_submission deadline inherits linked active project's tender deadline cleanly."""
    from datetime import datetime, timedelta, timezone
    from miaoqia.domain_intelligence.application import queries as dom_queries
    from miaoqia.kernel import reqctx

    handle, _, _ = export
    rev_t = _ingest(plane, "tender", [f"public:{SOURCE}"])
    t_facts = deepcopy(list(rev_t.facts))
    t_prov = deepcopy(t_facts[0]["title"]["prov"])
    deadline_iso = (datetime.now(timezone.utc) + timedelta(days=20)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    t_facts[0]["project_code"]["value"] = "W4A-DDL-001"
    t_facts[0]["published_at"] = {**t_facts[0]["title"], "value": "2026-10-20T08:00:00Z", "precision": "second"}
    t_facts[0]["lots"] = [{"lot_key": "1", "deadlines": [{"id": "ddl_" + "1" * 26, "type": "bid_submission", "at": {"value": deadline_iso, "precision": "second", "prov": t_prov}}]}]
    _materialize(plane, replace(rev_t, id="exr_" + "7" * 26, source_key="w4a-ddl-t", facts=tuple(t_facts)))

    amd_facts = deepcopy(list(rev_t.facts))
    amd_facts[0]["notice_type"] = "amendment"
    amd_facts[0]["title"]["value"] = "某工程更正澄清公告"
    amd_facts[0]["project_code"]["value"] = "W4A-DDL-001"
    amd_facts[0]["published_at"] = {**amd_facts[0]["title"], "value": "2026-10-22T08:00:00Z", "precision": "second"}
    amd_facts[0]["amendment"] = {"amends_notice_ids": [], "original_reference": amd_facts[0]["title"], "changes": []}
    amd_facts[0]["lots"] = [{"lot_key": "1"}]
    _materialize(plane, replace(rev_t, id="exr_" + "8" * 26, source_key="w4a-ddl-a", facts=tuple(amd_facts)))

    ev_amd = _facts_events(plane)[-2]
    ev_pp = _facts_events(plane)[-1]
    assert ev_amd["data"]["object_type"] == "tendering.notice"
    assert ev_pp["data"]["object_type"] == "tendering.procurement_project"
    amd_id = ev_amd["data"]["fact_id"]

    # Both search_projection AND queries.project_links_batch emit identical inherited bid_submission_at.
    muts_pp = _mutations(handle, ev_pp)
    amd_mut = next(m for m in muts_pp if m["ref"]["id"] == amd_id)
    assert amd_mut["bid_submission_at"] == deadline_iso

    dom_db = plane[1]
    with reqctx.use(replace(reqctx.service("test"), purpose="interactive")):
        reader = dom_queries.Queries(dom_db, allowed=lambda tags, purpose: True)
        batch = reader.get_facts([amd_id]) if hasattr(reader, "get_facts") else None
        amd_full = reader.get_fact(amd_id, dom_queries.Basis("current")).fact
        links = reader.project_links_batch([amd_full])
    assert links[amd_id]["bid_submission_at"] == deadline_iso


def test_wave4a_effective_region_fallback_and_go_python_parity():
    """Python and Go share the canonical single-province/city portal fallback registry and never fabricate on national portals."""
    from miaoqia.domain_intelligence.domain.notice_projection import (
        SOURCE_FALLBACK_REGION,
        effective_region_code,
    )
    from miaoqia.sdk.canon import load_bundle

    go_src = (REPO / "services/cmd/platform/public_search_authority.go").read_text(encoding="utf-8")
    assert "canon.EffectiveRegionCode(" in go_src
    assert "var sourceFallbackRegion = map[" not in go_src
    assert SOURCE_FALLBACK_REGION == load_bundle()["regions"]["source_fallback_regions"]
    assert len(SOURCE_FALLBACK_REGION) == 51
    assert effective_region_code({"rights_tags": ["public:dalian-ggzy"]}) == "210200"
    assert effective_region_code({"rights_tags": ["public:guangxi-ggzy"]}) == "450000"
    assert effective_region_code({"rights_tags": ["public:shanghai-ggzy"]}) == "310000"
    assert effective_region_code({"rights_tags": ["public:sjtu-cg"]}) == "310000"
    assert effective_region_code({"rights_tags": ["public:sysu-cg"]}) == "440100"
    assert effective_region_code({"rights_tags": ["public:fudan-cggg"]}) == "310000"
    assert effective_region_code({"rights_tags": ["public:nanjing-ggzy"]}) == "320100"
    assert effective_region_code({"rights_tags": ["public:guangzhou-ggzy"]}) == "440100"
    assert effective_region_code({"rights_tags": ["public:yantai-ggzy"]}) == "370600"
    assert effective_region_code({"rights_tags": ["public:zhangzhou-ggzy"]}) == "350600"
    assert effective_region_code({"rights_tags": ["public:sanming-ggzy"]}) == "350400"
    assert effective_region_code({"rights_tags": ["public:wuhan-ggzy"]}) == "420100"
    for nat in (
        "national-public-resources", "ccgp-central-public-tenders", "bfjsjt-tender",
        "crccep-bidding-mat", "m2-bid-list", "cncecyc-ywgg1gc", "cotenders-news",
        "china-tender-soe", "csg-bidding", "chnenergy-bidding",
    ):
        assert nat not in SOURCE_FALLBACK_REGION

    assert effective_region_code({"rights_tags": ["public:hubei-ggzy-construction"]}) == "420000"
    assert effective_region_code(
        {"location": {"code": "420100"}, "rights_tags": ["public:hubei-ggzy-construction"]}
    ) == "420100"
    assert effective_region_code({"rights_tags": ["public:national-public-resources"]}) is None
    assert effective_region_code({"rights_tags": ["public:hubei-ggzy-construction", "public:anhui-ggzy-construction"]}) is None


def test_wave5b_projection_hygiene_and_go_python_parity():
    """Wave 5B Python<->Go parity: procurement_category, org/brand hygiene, amount outlier guards, and auth sync."""
    from miaoqia.domain_intelligence.domain.notice_projection import (
        effective_region_code,
        extract_notice_current,
        extract_search_metadata_fields,
    )

    go_src = (REPO / "services/cmd/platform/public_search_authority.go").read_text(encoding="utf-8")
    canon_json = (REPO / "services/contracts/canon/canon_bundle.json").read_text(encoding="utf-8")
    for canon_lit in ("包件名称", "宝萝1号", "环境保护技术服务", "运动场"):
        assert canon_lit in canon_json
    for auth_lit in (
        "canon.CleanOrgName(",
        "canon.ClassifyBrand(",
        "canon.IsPureGuardNotice(",
        "canon.IsPureAncillaryTitle(",
        "canon.NormalizeProcurementCategory(",
    ):
        assert auth_lit in go_src
    assert "单价(?:\\s*(?:总价|合计|汇总|总计|小计))?(?:报价)?|费率" in go_src

    # 1. Pure supervision labeled "works" -> "services", missing proc_cat inferred, unit rate/tiny/school outlier suppressed
    sup_fact = {
        "id": "ntc_" + "5" * 26, "version": 1, "notice_type": "tender",
        "procurement_category": "works",
        "title": {"value": "S36高速环境保护技术服务及工程监理招标公告"},
        "buyer": {"name_raw": "中国安能集团第二工程局有限公司 二、招标项目名称：S36项目"},
        "budget": {"value": "11962000000", "currency": "CNY", "raw": "11962000000元"},
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
        "lots": [{
            "lot_key": "1",
            "authorization_required": False,
            "requirements": [{"kind": "authorization", "text": {"value": "须提供生产厂家授权书或原厂售后服务承诺"}}],
            "items": [
                {"name": {"value": "图书"}, "brand_required": {"value": "图书"}},
                {"name": {"value": "种子"}, "brand_required": {"value": "宝萝1号"}},
                {"name": {"value": "设备"}, "brand_required": {"value": "迈瑞"}},
            ],
        }],
    }
    meta1 = extract_search_metadata_fields(sup_fact)
    cur1 = extract_notice_current(sup_fact, source_id="sichuan-ggzy-construction")
    assert meta1["procurement_category"] == cur1["procurement_category"] == "services"
    assert meta1["buyer"] == cur1["buyer_name"] == "中国安能集团第二工程局有限公司"
    assert meta1["brands"] == ["迈瑞"]
    assert meta1["authorization_required"] is True
    assert "budget_cny" not in meta1 and cur1["budget_cny"] is None

    # 2. School playground 75.784亿 suppressed, 92.68803元 suppressed, 1元 suppressed; consortium suffixes stripped
    school_fact = {
        "id": "ntc_" + "6" * 26, "version": 1, "notice_type": "contract",
        "title": {"value": "四川省南部县职业技术学校运动场建设项目合同公告"},
        "buyer": {"name_raw": "隆回县自来水公司、隆回县花门街道桃洪西路48号、周章卫、13707398908"},
        "contract": {
            "amount_kind": "fixed",
            "amount": {"value": "7578400000", "currency": "CNY", "raw": "7578400000.00"},
            "supplier": {"name_raw": "中铁十二局集团有限公司，中铁十二局第一工程有限公司（联合体成员1），中享设计集团有限公司（联合体成员二）"},
        },
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
    }
    meta2 = extract_search_metadata_fields(school_fact)
    cur2 = extract_notice_current(school_fact, source_id="sichuan-ggzy-construction")
    assert meta2["procurement_category"] == cur2["procurement_category"] == "works"
    assert meta2["buyer"] == cur2["buyer_name"] == "隆回县自来水公司"
    assert "award_amount_cny" not in meta2 and cur2["award_amount_cny"] is None
    assert meta2["winners"] == cur2["winner_names"] == ["中铁十二局集团有限公司", "中铁十二局第一工程有限公司", "中享设计集团有限公司"]

    # 3. 100.004 sum-before-round still allowed while 92.68803, 1, 单价：192.00元 suppressed; genuine EPC 20亿 kept
    epc_fact = {
        "id": "ntc_" + "7" * 26, "version": 1, "notice_type": "award",
        "title": {"value": "某学校周边城中村改造工程总承包中标结果公告"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"stage": "award", "price_kind": "total", "price": {"value": "2000000000", "currency": "CNY", "raw": "20亿元"}, "bidder": {"name_raw": "安徽建工（联合体成员1：中铁四局，联合体成员2：中建三局）"}},
            ],
        }],
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
    }
    meta3 = extract_search_metadata_fields(epc_fact)
    cur3 = extract_notice_current(epc_fact, source_id="anhui-ggzy-construction")
    assert meta3["award_amount_cny"] == 2000000000.0 and float(cur3["award_amount_cny"]) == 2000000000.0
    assert meta3["winners"] == ["安徽建工", "中铁四局", "中建三局"]

    tiny_cases = [
        {"value": "92.68803", "currency": "CNY", "raw": "92.688030元"},
        {"value": "1", "currency": "CNY", "raw": "1元"},
        {"value": "192.00", "currency": "CNY", "raw": "单价：192.00元"},
    ]
    for money_obj in tiny_cases:
        tf = {
            "id": "ntc_" + "8" * 26, "version": 1, "notice_type": "contract",
            "title": {"value": "某医疗器械采购合同公告"},
            "contract": {"amount_kind": "fixed", "amount": money_obj},
            "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
        }
        m_t = extract_search_metadata_fields(tf)
        assert "award_amount_cny" not in m_t
        assert m_t["procurement_category"] == "goods"

    # 4. Single-province portal cross-check overrides cross-province historical false positives,
    # while preserving intra-province city/county codes and national portals.
    assert (
        effective_region_code(
            {"location": {"code": "320321"}, "rights_tags": ["public:jiangxi-ggzy-announcements"]}
        )
        == "360000"
    )
    assert (
        effective_region_code(
            {"location": {"code": "652800"}},
            source_id="sichuan-ggzy-construction",
        )
        == "510000"
    )
    assert (
        effective_region_code(
            {"location": {"code": "420100"}, "rights_tags": ["public:hubei-ggzy-construction"]}
        )
        == "420100"
    )
    assert (
        effective_region_code(
            {"location": {"code": "320321"}, "rights_tags": ["public:national-public-resources"]}
        )
        == "320321"
    )


def test_wave6_money_epc_brand_result_amendment_and_anhui_hefei_mirror(plane, pg_factory):
    """Wave 6 search projection & Python-Go parity: multi-lot raw sum, control price preference, EPC-监理, brands, result-amendment, Anhui-Hefei mirror dedup."""
    from miaoqia.domain_intelligence.domain.notice_projection import (
        derive_fallback_project_stage,
        extract_notice_current,
        extract_search_metadata_fields,
    )
    from miaoqia.kernel import ids

    # 1. Single-lot >=10x total-investment budget drops inflated works budget_cny and prefers control price as effective_amount_cny,
    #    while EPC-监理 normalizes to services with >=500M service budget suppressed and valid max_price preserved.
    works_invest = {
        "id": "ntc_" + "A" * 26, "version": 1, "notice_type": "tender",
        "procurement_category": "works",
        "title": {"value": "景德镇市中山南路历史文化遗产保护利用项目招标公告"},
        "budget": {"value": "2000000000", "currency": "CNY", "raw": "200000万元"},
        "max_price": {"value": "13250000", "currency": "CNY", "raw": "1325.00万元"},
        "lots": [{"lot_key": "1", "items": [{"name": {"value": "设备"}, "brand_required": {"value": "国产化、FibroScan、Center、XX制衣总厂、深圳开立、联想智慧科技、上海联影医疗科技有限公司"}}]}],
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
    }
    m1 = extract_search_metadata_fields(works_invest)
    assert m1["procurement_category"] == "works"
    assert "budget_cny" not in m1
    assert m1["max_price_cny"] == 13250000.0
    assert m1["effective_amount_cny"] == 13250000.0
    assert m1["brands"] == ["开立", "联想", "联影"]

    epc_sup = {
        "id": "ntc_" + "C" * 26, "version": 1, "notice_type": "tender",
        "procurement_category": "works",
        "title": {"value": "怀远经开区汽车零部件产业园建设一期项目EPC监理招标公告"},
        "budget": {"value": "2000000000", "currency": "CNY", "raw": "200000万元"},
        "max_price": {"value": "13250000", "currency": "CNY", "raw": "1325.00万元"},
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
    }
    m_epc = extract_search_metadata_fields(epc_sup)
    assert m_epc["procurement_category"] == "services"
    assert "budget_cny" not in m_epc
    assert m_epc["max_price_cny"] == 13250000.0
    assert m_epc["effective_amount_cny"] == 13250000.0

    # 2. Multi-lot budget.raw historical sum + result-amendment stage
    ml_amd = {
        "id": "ntc_" + "B" * 26, "version": 1, "notice_type": "amendment",
        "title": {"value": "固镇县公安局机房搬迁及改造项目采购结果变更公告"},
        "budget": {"value": "178400", "currency": "CNY", "raw": "第1包17.84万元;第2包33.45万元"},
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
    }
    m2 = extract_search_metadata_fields(ml_amd)
    c2 = extract_notice_current(ml_amd, source_id="anhui-government-procurement-spa")
    assert m2["budget_cny"] == 512900.0 and float(c2["budget_cny"]) == 512900.0
    assert derive_fallback_project_stage(ml_amd) == "awarded" and c2["project_stage"] == "awarded"

    # 3. Cross-source mirror dedup (anhui-ggzy-construction <-> hefei-ggzy-engineer)
    dsns, operator = pg_factory(), pg_factory()
    db.migrate(dsns["owner"], ACQ_MIGRATIONS)
    reader_name = urlsplit(dsns["app"]).username
    operator_name = urlsplit(operator["app"]).username
    provision(dsns["owner"], reader_name, operator_name)
    with psycopg.connect(dsns["owner"]) as conn:
        for sid in ("anhui-ggzy-construction", "hefei-ggzy-engineer"):
            conn.execute("INSERT INTO acq_sources(source_id,handler,access) VALUES (%s,'test:Handler','{}') ON CONFLICT DO NOTHING", (sid,))
    reader = Registry(dsns["app"])
    try:
        with reqctx.use(CTX):
            reader.ensure_reader()

        art_t = replace(
            corpus_artifact(CORPUS / "official-building-tender-20261026"),
            source_id="hefei-ggzy-engineer", source_key="mirror-hefei-1",
            rights_tags=["public:hefei-ggzy-engineer"],
        )
        art_a = replace(
            corpus_artifact(CORPUS / "official-building-award-20261026"),
            source_id="anhui-ggzy-construction", source_key="mirror-anhui-1",
            rights_tags=["public:anhui-ggzy-construction"],
        )
        with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
            rt_id = plane[2].ingest(conn, art_t).revisions[0]
            ra_id = plane[2].ingest(conn, art_a).revisions[0]
        rev_t = plane[3].extractions.revision(rt_id)
        rev_a = plane[3].extractions.revision(ra_id)
        _materialize(plane, rev_t)
        _materialize(plane, rev_a)

        events = _facts_events(plane)
        hefei_notice_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:hefei-ggzy-engineer" in e["data"]["rights_tags"])
        anhui_notice_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:anhui-ggzy-construction" in e["data"]["rights_tags"])

        # When BOTH mirrors are approved -> shared pcl_ cluster key, hefei reconciles stage -> awarded, single cluster_rep!
        both_handle = route(owner(plane[1], RegistryDiscoveryPolicy(reader, ["anhui-ggzy-construction", "hefei-ggzy-engineer"])))
        h_id = hefei_notice_ev["data"]["fact_id"]
        a_id = anhui_notice_ev["data"]["fact_id"]
        mut_h = next(m for m in _mutations(both_handle, hefei_notice_ev) if m["ref"]["id"] == h_id)
        mut_a = next(m for m in _mutations(both_handle, anhui_notice_ev) if m["ref"]["id"] == a_id)
        assert mut_h["cluster_id"].startswith("pcl_")
        assert mut_h["project_group_key"] == mut_h["cluster_id"] == mut_a["project_group_key"]
        assert mut_h["project_stage"] == "awarded"
        assert mut_a["is_cluster_rep"] is True
        assert mut_h["is_cluster_rep"] is False
        assert mut_h["project_notice_count"] == 2

        # When ONLY hefei is approved -> keeps its own opaque pcl_ key WITHOUT unapproved anhui stage/count leak!
        only_hefei_handle = route(owner(plane[1], RegistryDiscoveryPolicy(reader, ["hefei-ggzy-engineer"])))
        mut_h_only = next(m for m in _mutations(only_hefei_handle, hefei_notice_ev) if m["ref"]["id"] == h_id)
        assert mut_h_only["project_group_key"].startswith("pcl_")
        assert mut_h_only["is_cluster_rep"] is True
        assert mut_h_only["project_notice_count"] == 1
    finally:
        reader.close()
    assert mut_h_only["project_stage"] == "announced"


def test_wave7b_projection_precision_and_uncoded_anhui_hefei_mirror(plane, pg_factory):
    """Wave 7B Python<->Go parity: zero/unitless budget, total-investment ratio, OEM auth, guard sec_weak exclusion, Karl Storz, parenthetical consortium split, and uncoded Anhui-Hefei mirror dedup."""
    from miaoqia.domain_intelligence.application import backfill
    from miaoqia.domain_intelligence.domain.notice_projection import (
        _split_org_list,
        extract_notice_current,
        extract_search_metadata_fields,
    )

    # 1. Zero amount, ￥84.867 unitless award, <1000 budget, colon-less 单价0.45元, 元/株 unit rate suppressed; 100.004 preserved
    zero_fact = {
        "id": "ntc_" + "D" * 26, "version": 1, "notice_type": "tender",
        "title": {"value": "某医院物业保安服务项目招标公告"},
        "budget": {"value": "0", "currency": "CNY", "raw": "0元"},
        "max_price": {"value": "84.867", "currency": "CNY", "raw": "￥84.867"},
        "subject_categories": [
            {"category": {"code": "security_weak_current"}},
            {"category": {"code": "property_service"}},
        ],
        "lots": [{
            "lot_key": "1",
            "requirements": [
                {"kind": "authorization", "text": {"value": "须具备医疗器械生产企业许可证或辐射安全许可证"}},
            ],
            "items": [{"name": {"value": "内窥镜"}, "brand_required": {"value": "Karl Storz"}}],
        }],
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
    }
    m0 = extract_search_metadata_fields(zero_fact)
    c0 = extract_notice_current(zero_fact, source_id="henan-government-procurement-home")
    assert "budget_cny" not in m0 and c0["budget_cny"] is None
    assert "max_price_cny" not in m0 and "effective_amount_cny" not in m0
    assert m0.get("authorization_required") is not True
    assert m0["categories"] == ["property_service"] and c0["categories"] == ["property_service"]
    assert m0["brands"] == ["卡尔史托斯"]

    #道闸 cue preserves security_weak_current
    gate_fact = {
        **zero_fact,
        "id": "ntc_" + "E" * 26,
        "title": {"value": "某小区物业安保及智慧道闸安防设施采购招标公告"},
        "budget": {"value": "500000", "currency": "CNY", "raw": "总投资 50万元"},
        "max_price": {"value": "450000", "currency": "CNY", "raw": "45万元"},
        "lots": [{
            "lot_key": "1",
            "requirements": [{"kind": "authorization", "text": {"value": "须提供原厂项目授权书"}}],
        }],
    }
    mg = extract_search_metadata_fields(gate_fact)
    assert "security_weak_current" in mg["categories"]
    assert mg["authorization_required"] is True
    assert mg["effective_amount_cny"] == 450000.0  # 总投资 1.11x prefers max_price (>1.05x)

    # Unitless ￥84.867 award & colon-less 单价0.45元 / 元/株 suppressed; 100.004 sum-before-round still works
    for bad_award in (
        {"value": "84.867", "currency": "CNY", "raw": "￥84.867"},
        {"value": "0.45", "currency": "CNY", "raw": "单价0.45元"},
        {"value": "35", "currency": "CNY", "raw": "35元/株"},
    ):
        af = {
            "id": "ntc_" + "F" * 26, "version": 1, "notice_type": "award",
            "title": {"value": "某绿化苗木及耗材中标公告"},
            "award_amount": bad_award,
            "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
        }
        assert "award_amount_cny" not in extract_search_metadata_fields(af)

    sum_fact = {
        "id": "ntc_" + "G" * 26, "version": 1, "notice_type": "award",
        "title": {"value": "小数加总测试中标公告"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"stage": "award", "price_kind": "total", "price": {"value": "1000.004", "currency": "CNY"}},
                {"stage": "award", "price_kind": "total", "price": {"value": "1000.004", "currency": "CNY"}},
            ],
        }],
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert extract_search_metadata_fields(sum_fact)["award_amount_cny"] == 2000.01

    # 2. Winner hygiene: strip trailing （/）, split parenthetical consortium without corrupting （集团）/（四川）/（有限合伙）/（华东分公司）
    assert _split_org_list("安徽建工路港建设集团有限公司（/）") == ["安徽建工路港建设集团有限公司"]
    assert _split_org_list("合肥城建投资控股有限公司（中铁四局集团有限公司、安徽省建筑设计研究总院股份有限公司）") == [
        "合肥城建投资控股有限公司",
        "中铁四局集团有限公司",
        "安徽省建筑设计研究总院股份有限公司",
    ]
    assert _split_org_list("中煤科工重庆设计研究院（集团）有限公司") == ["中煤科工重庆设计研究院(集团)有限公司"]
    assert _split_org_list("中鑫华筑（四川）建设有限公司") == ["中鑫华筑(四川)建设有限公司"]
    assert _split_org_list("合肥高新创业投资中心（有限合伙）") == ["合肥高新创业投资中心(有限合伙)"]
    assert _split_org_list("中国建筑第八工程局有限公司（华东分公司）") == ["中国建筑第八工程局有限公司(华东分公司)"]

    # 3. Uncoded Hefei notice matches coded Anhui partner via dom_proc_notices_current and adopts code/stage; uncoded-uncoded uses title key
    dsns, operator = pg_factory(), pg_factory()
    db.migrate(dsns["owner"], ACQ_MIGRATIONS)
    reader_name = urlsplit(dsns["app"]).username
    operator_name = urlsplit(operator["app"]).username
    provision(dsns["owner"], reader_name, operator_name)
    with psycopg.connect(dsns["owner"]) as conn:
        for sid in ("anhui-ggzy-construction", "hefei-ggzy-engineer"):
            conn.execute("INSERT INTO acq_sources(source_id,handler,access) VALUES (%s,'test:Handler','{}') ON CONFLICT DO NOTHING", (sid,))
    reader = Registry(dsns["app"])
    try:
        with reqctx.use(CTX):
            reader.ensure_reader()

        # Populate dom_proc_notices_current + coded Anhui partner + uncoded Hefei mirror
        art_ah = replace(
            corpus_artifact(CORPUS / "official-building-award-20261026"),
            source_id="anhui-ggzy-construction", source_key="w7-mirror-ah",
            rights_tags=["public:anhui-ggzy-construction"],
        )
        art_hf_uncoded = replace(
            corpus_artifact(CORPUS / "official-building-tender-20261026"),
            source_id="hefei-ggzy-engineer", source_key="w7-mirror-hf-uncoded",
            rights_tags=["public:hefei-ggzy-engineer"],
        )
        with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
            ra_id = plane[2].ingest(conn, art_ah).revisions[0]
            rh_id = plane[2].ingest(conn, art_hf_uncoded).revisions[0]
        rev_a = plane[3].extractions.revision(ra_id)
        rev_h = plane[3].extractions.revision(rh_id)
        hf_fact = dict(rev_h.facts[0])
        hf_fact.pop("project_code", None)
        rev_h_uncoded = replace(rev_h, facts=(hf_fact,))

        _materialize(plane, rev_a)
        _materialize(plane, rev_h_uncoded)
        with reqctx.use(reqctx.service("domain-intelligence")):
            backfill.refresh_current_notices(plane[1], limit=100)

        events = _facts_events(plane)
        ah_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:anhui-ggzy-construction" in e["data"]["rights_tags"])
        hf_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:hefei-ggzy-engineer" in e["data"]["rights_tags"])

        both_handle = route(owner(plane[1], RegistryDiscoveryPolicy(reader, ["anhui-ggzy-construction", "hefei-ggzy-engineer"])))
        ah_id = ah_ev["data"]["fact_id"]
        hf_id = hf_ev["data"]["fact_id"]
        mut_ah = next(m for m in _mutations(both_handle, ah_ev) if m["ref"]["id"] == ah_id)
        mut_hf = next(m for m in _mutations(both_handle, hf_ev) if m["ref"]["id"] == hf_id)
        assert mut_hf["project_group_key"] == mut_ah["project_group_key"]
        assert mut_hf["project_group_key"].startswith("pcl_")
        assert mut_hf["project_stage"] == "awarded"

        # Verify partial index dom_proc_notices_current_buyer is usable even with enable_seqscan=off
        with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
            conn.execute(text("SET LOCAL enable_seqscan = off"))
            plan_lines = "\n".join(
                conn.execute(
                    text("""
                        EXPLAIN (COSTS OFF)
                        SELECT title, project_code, project_stage, observed_at
                        FROM dom_proc_notices_current
                        WHERE buyer_name IS NOT NULL
                          AND octet_length(buyer_name) <= 1024
                          AND buyer_name = :bname
                          AND source_id = :psrc
                        ORDER BY observed_at DESC
                        LIMIT 50
                    """),
                    {"psrc": "anhui-ggzy-construction", "bname": "合成测试采购人"},
                ).scalars().all()
            )
            assert "dom_proc_notices_current_buyer" in plan_lines
    finally:
        reader.close()


def test_wave8a_projection_works_control_price_category_and_brand_parity():
    """Wave 8A: works 1.15x control-price preference, non-medical & guard/it_software suppression, and Philips/Gree brand aliases."""
    from miaoqia.domain_intelligence.domain.notice_projection import (
        extract_notice_current,
        extract_search_metadata_fields,
    )

    wk = {
        "id": "ntc_" + "W" * 26,
        "version": 1,
        "notice_type": "tender",
        "procurement_category": "works",
        "title": {"value": "某高速特大桥主体工程施工招标公告"},
        "budget": {"value": "1081227800", "currency": "CNY", "raw": "108122.78万元"},
        "max_price": {"value": "728087300", "currency": "CNY", "raw": "72808.73万元"},
        "lots": [{"lot_key": "1"}],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert extract_search_metadata_fields(wk)["effective_amount_cny"] == 728087300.0

    nm = {
        "id": "ntc_" + "N" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某材料研究院高能工业CT及超导X射线激光平台采购公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}, {"category": {"code": "industrial_equipment"}}],
        "lots": [{"lot_key": "1", "items": [
            {"name": {"value": "激光检测平台"}, "brand_required": {"value": "飞利浦医疗"}},
            {"name": {"value": "恒温空调"}, "brand_required": {"value": "GREE格力"}},
        ]}],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    mnm = extract_search_metadata_fields(nm)
    cnm = extract_notice_current(nm, source_id="henan-government-procurement-home")
    assert mnm["categories"] == ["industrial_equipment"] and cnm["categories"] == ["industrial_equipment"]
    assert mnm["brands"] == ["飞利浦", "格力"]

    gd = {
        "id": "ntc_" + "H" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某高校校园秩序维护及后勤保障服务招标公告"},
        "subject_categories": [
            {"category": {"code": "security_weak_current"}},
            {"category": {"code": "it_software"}},
            {"category": {"code": "property_service"}},
        ],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    mgd = extract_search_metadata_fields(gd)
    cgd = extract_notice_current(gd, source_id="henan-government-procurement-home")
    assert mgd["categories"] == ["property_service"] and cgd["categories"] == ["property_service"]


def test_wave9a_junk_brand_tiny_unit_rate_and_sme_reserved():
    """Wave 9A: block 精密 brand junk, suppress sub-1000 earthwork/machinery unit-rate awards, and derive sme_reserved."""
    from miaoqia.domain_intelligence.domain.notice_projection import (
        _classify_sme_reserved,
        extract_notice_current,
        extract_search_metadata_fields,
    )

    tiny = {
        "id": "ntc_" + "T" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某高标准农田建设小型地块平整推土机项目成交结果公告"},
        "lots": [{"lot_key": "1", "items": [{"name": {"value": "推土机作业"}, "brand_required": {"value": "精密"}}]}],
        "award_amount": {"value": "133.9", "currency": "CNY", "raw": "133.9元/小时"},
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    mt = extract_search_metadata_fields(tiny)
    ct = extract_notice_current(tiny, source_id="henan-government-procurement-home")
    assert "brands" not in mt
    assert "award_amount_cny" not in mt and "effective_amount_cny" not in mt
    assert ct["award_amount_cny"] is None

    assert _classify_sme_reserved("本项目专门面向中小企业采购。") is True
    assert _classify_sme_reserved("非专门面向中小企业采购，对小微企业报价给予10%的价格扣除。") is False
    assert _classify_sme_reserved("某市中小企业发展中心大楼物业项目") is None

    pos_sme = {
        "id": "ntc_" + "S" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某区智慧校园采购招标公告"},
        "lots": [{"lot_key": "1", "conditions": {"sme_policy": {"value": "本项目专门面向中小企业采购。"}}}],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert extract_search_metadata_fields(pos_sme)["sme_reserved"] is True

    neg_sme = {
        "id": "ntc_" + "N" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某区智慧校园采购招标公告"},
        "lots": [{"lot_key": "1", "conditions": {"sme_policy": {"value": "非专门面向中小企业采购，对小微企业报价给予10%的价格扣除。"}}}],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert extract_search_metadata_fields(neg_sme)["sme_reserved"] is False

    title_leak_sme = {
        "id": "ntc_" + "L" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某市中小企业发展中心大楼物业项目"},
        "lots": [{"lot_key": "1", "conditions": {"sme_policy": {"value": "某市中小企业发展中心大楼物业项目"}}}],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert "sme_reserved" not in extract_search_metadata_fields(title_leak_sme)

    header_noise_winner = {
        "id": "ntc_" + "W" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某设备采购中标结果公告"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "中标价格"}},
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "项目经理"}},
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "津东电缆有限公司"}},
            ],
        }],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert extract_search_metadata_fields(header_noise_winner)["winners"] == ["津东电缆有限公司"]


def test_wave10a_losing_bidder_hygiene_brands_categories_and_spaced_money():
    """Wave 10A projection parity: exclude is_winner=False, project pp_* winners/award_amount, clean &&&/<>/consortium/dash names, unify Fuji Xerox, and fix spaced zero money."""
    from miaoqia.domain_intelligence.domain.notice_projection import (
        extract_notice_current,
        extract_search_metadata_fields,
    )

    fact = {
        "id": "ntc_" + "X" * 26,
        "version": 1,
        "notice_type": "award",
        "procurement_category": "works",
        "title": {"value": "南京市建邺区市政道路及信息化系统运维服务及继续教育培训项目"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}, {"category": {"code": "it_software"}}],
        "buyer": {"name_raw": "&&&招标人盖章位置2&&&南京百子城市建设有限公司"},
        "lots": [{
            "lot_key": "1",
            "items": [{"name": {"value": "复合机"}, "brand_required": {"value": "Fuji Xerox / Epson"}}],
            "bid_results": [
                {"stage": "award", "is_winner": True, "rank": 1, "price_kind": "total",
                 "price": {"value": "0", "currency": "CNY", "raw": "925047800 .00元"},
                 "bidder": {"name_raw": "<【联合体】中建三局第二建设工程有限责任公司-中外建华诚工程技术集团有限公司对项目F0SG202600567投标>"}},
                {"stage": "award", "is_winner": False, "rank": 2, "price_kind": "total",
                 "price": {"value": "930000000", "currency": "CNY", "raw": "930000000元"},
                 "bidder": {"name_raw": "未中标陪跑公司"}},
                {"stage": "award", "is_winner": True, "rank": 3,
                 "bidder": {"name_raw": "中标供应商地址"}},
            ],
        }],
        "observed_at": "2026-12-07T00:00:00Z",
        "recorded_at": "2026-12-07T00:00:00Z",
    }
    meta = extract_search_metadata_fields(fact)
    curr = extract_notice_current(fact, source_id="beijing-ggzy")
    assert meta["buyer"] == "南京百子城市建设有限公司" and curr["buyer_name"] == "南京百子城市建设有限公司"
    assert meta["winners"] == ["中建三局第二建设工程有限责任公司", "中外建华诚工程技术集团有限公司"]
    assert curr["winner_names"] == ["中建三局第二建设工程有限责任公司", "中外建华诚工程技术集团有限公司"]
    assert "未中标陪跑公司" not in meta["winners"]
    assert "中标供应商地址" not in meta["winners"]
    assert meta["award_amount_cny"] == 925047800.0 and curr["award_amount_cny"] == 925047800.0
    assert meta["procurement_category"] == "services" and curr["procurement_category"] == "services"
    assert meta["brands"] == ["富士施乐", "爱普生"]

    # Non-medical toner notice mentioning both 富士施乐 and 富士胶片 suppresses standalone 富士.
    toner_fact = {
        "id": "ntc_" + "T" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某委关于硒鼓的网上超市采购项目成交公告"},
        "search_keywords": [{"keyword": "超聚变"}],
        "lots": [{
            "lot_key": "1",
            "items": [
                {"name": {"value": "硒鼓"}, "brand_required": {"value": "富士施乐"}},
                {"name": {"value": "胶片"}, "brand_required": {"value": "富士胶片"}},
                {"name": {"value": "打印机"}, "brand_required": {"value": "惠普"}},
            ],
        }],
        "observed_at": "2026-12-07T00:00:00Z",
        "recorded_at": "2026-12-07T00:00:00Z",
    }
    toner_meta = extract_search_metadata_fields(toner_fact)
    assert toner_meta["brands"] == ["富士施乐", "惠普"]
    assert toner_meta["search_keywords"] == ["超聚变"]

    # Wave 14A: Apeos/FUJIFILM copier model disambiguation unifies to 富士施乐 without medical 富士 bleed
    apeos_fact = {
        "id": "ntc_" + "A" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某机关彩色数码复合机采购成交公告"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "广东电网公司"},
                "awarded_items": [{
                    "name": {"value": "彩色数码复合机"},
                    "brand": {"value": "富士胶片"},
                    "model": {"value": "Apeos C7071 TTM"},
                }],
            }],
        }],
        "observed_at": "2026-12-07T00:00:00Z",
        "recorded_at": "2026-12-07T00:00:00Z",
    }
    apeos_meta = extract_search_metadata_fields(apeos_fact)
    assert apeos_meta["brands"] == ["富士施乐"]
    assert apeos_meta["winners"] == ["广东电网有限责任公司"]

    # Non-medical ultrasonic water meter title drops medical_equipment
    meter_fact = {
        "id": "ntc_" + "Y" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某水务公司智能超声波水表采购公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}, {"category": {"code": "municipal_infrastructure"}}],
        "observed_at": "2026-12-07T00:00:00Z",
        "recorded_at": "2026-12-07T00:00:00Z",
    }
    assert extract_search_metadata_fields(meter_fact)["categories"] == ["municipal_infrastructure"]

    # pp_* procurement_project lot winners & award_amount projection (including awarded_items)
    pp_fact = {
        "id": "pp_" + "P" * 26,
        "version": 1,
        "stage": "contracted",
        "title": {"value": "某医院彩超设备采购项目"},
        "lots": [{
            "lot_key": "1",
            "award_amount": {"value": "3351403.26", "currency": "CNY", "raw": "3351403.26元"},
            "winners": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "上海市建工设计研究总院有限公司"},
                "awarded_items": [{
                    "name": {"value": "数字化多普勒超声诊断仪"},
                    "brand": {"value": "迈瑞"},
                    "categories": [{"code": "medical_equipment"}],
                }],
            }],
        }],
        "observed_at": "2026-12-07T00:00:00Z",
        "recorded_at": "2026-12-07T00:00:00Z",
    }
    pp_meta = extract_search_metadata_fields(pp_fact)
    assert pp_meta["winners"] == ["上海市建工设计研究总院有限公司"]
    assert pp_meta["award_amount_cny"] == 3351403.26
    assert pp_meta["effective_amount_cny"] == 3351403.26
    assert pp_meta["categories"] == ["medical_equipment"]
    assert pp_meta["brands"] == ["迈瑞"]

    # Trailing-space decimal repair ("925047800. 00元")
    spaced_trail = {
        "id": "ntc_" + "Z" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某工程中标公告"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "price_kind": "total",
                "bidder": {"name_raw": "某建设集团有限公司"},
                "price": {"value": "0", "currency": "CNY", "raw": "925047800. 00元"},
            }],
        }],
        "observed_at": "2026-12-07T00:00:00Z",
        "recorded_at": "2026-12-07T00:00:00Z",
    }
    assert extract_search_metadata_fields(spaced_trail)["award_amount_cny"] == 925047800.0

    # Ancillary >=2x budget suppression parity
    anc_sup = {
        "id": "ntc_" + "M" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某医院大楼工程监理招标公告"},
        "budget": {"value": "12000000", "currency": "CNY", "raw": "1200万元"},
        "max_price": {"value": "5000000", "currency": "CNY", "raw": "500万元"},
        "observed_at": "2026-12-07T00:00:00Z",
        "recorded_at": "2026-12-07T00:00:00Z",
    }
    anc_meta = extract_search_metadata_fields(anc_sup)
    assert "budget_cny" not in anc_meta and anc_meta["max_price_cny"] == 5000000.0


def test_wave10a_national_ggzy_mirror_folding(plane, pg_factory):
    """Wave 10A: multi-partner national-public-resources <-> regional GGZY mirror folding on uncoded & coded mirrors."""
    from miaoqia.domain_intelligence.application import backfill
    dsns, operator = pg_factory(), pg_factory()
    db.migrate(dsns["owner"], ACQ_MIGRATIONS)
    reader_name = urlsplit(dsns["app"]).username
    operator_name = urlsplit(operator["app"]).username
    provision(dsns["owner"], reader_name, operator_name)
    with psycopg.connect(dsns["owner"]) as conn:
        for sid in ("sichuan-ggzy-construction", "national-public-resources", "anhui-ggzy-construction", "hefei-ggzy-engineer"):
            conn.execute("INSERT INTO acq_sources(source_id,handler,access) VALUES (%s,'test:Handler','{}') ON CONFLICT DO NOTHING", (sid,))
    reader = Registry(dsns["app"])
    try:
        with reqctx.use(CTX):
            reader.ensure_reader()
        art_sc = replace(
            corpus_artifact(CORPUS / "official-building-award-20261026"),
            source_id="sichuan-ggzy-construction", source_key="w10a-sc-mirror",
            rights_tags=["public:sichuan-ggzy-construction"],
        )
        art_nat = replace(
            corpus_artifact(CORPUS / "official-building-award-20261026"),
            source_id="national-public-resources", source_key="w10a-nat-mirror",
            rights_tags=["public:national-public-resources"],
        )
        art_ah = replace(
            corpus_artifact(CORPUS / "official-building-award-20261026"),
            source_id="anhui-ggzy-construction", source_key="w10a-ah-mirror",
            rights_tags=["public:anhui-ggzy-construction"],
        )
        art_hf = replace(
            corpus_artifact(CORPUS / "official-building-tender-20261026"),
            source_id="hefei-ggzy-engineer", source_key="w10a-hf-mirror",
            rights_tags=["public:hefei-ggzy-engineer"],
        )
        art_nat_ah = replace(
            corpus_artifact(CORPUS / "official-building-award-20261026"),
            source_id="national-public-resources", source_key="w10a-nat-ah-mirror",
            rights_tags=["public:national-public-resources"],
        )
        with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
            rsc_id = plane[2].ingest(conn, art_sc).revisions[0]
            rnat_id = plane[2].ingest(conn, art_nat).revisions[0]
            rah_id = plane[2].ingest(conn, art_ah).revisions[0]
            rhf_id = plane[2].ingest(conn, art_hf).revisions[0]
            rnat_ah_id = plane[2].ingest(conn, art_nat_ah).revisions[0]
        rev_sc = plane[3].extractions.revision(rsc_id)
        rev_nat = plane[3].extractions.revision(rnat_id)
        rev_ah = plane[3].extractions.revision(rah_id)
        rev_hf = plane[3].extractions.revision(rhf_id)
        rev_nat_ah = plane[3].extractions.revision(rnat_ah_id)
        f_sc = dict(rev_sc.facts[0])
        f_nat = dict(rev_nat.facts[0])
        f_ah = dict(rev_ah.facts[0])
        f_hf = dict(rev_hf.facts[0])
        f_nat_ah = dict(rev_nat_ah.facts[0])
        f_sc.pop("project_code", None)
        f_nat.pop("project_code", None)
        # Use distinct buyer (incl. distinct USCC) and distinct project_code on Triangle B so Pair A and Triangle B stay isolated
        for tri in (f_ah, f_hf, f_nat_ah):
            tri["buyer"] = {k: v for k, v in tri["buyer"].items() if k != "uscc"} | {"name_raw": "安徽省江山测试水务公司"}
            tri["location"] = {"code": "340100", "prov": dict(tri["title"]["prov"])}
        f_ah["project_code"] = {**f_ah["project_code"], "value": "TRI-B-AH-2026-009"}
        f_hf.pop("project_code", None)
        f_nat_ah.pop("project_code", None)
        _materialize(plane, replace(rev_sc, facts=(f_sc,)))
        _materialize(plane, replace(rev_nat, facts=(f_nat,)))
        _materialize(plane, replace(rev_ah, facts=(f_ah,)))
        _materialize(plane, replace(rev_hf, facts=(f_hf,)))
        _materialize(plane, replace(rev_nat_ah, facts=(f_nat_ah,)))
        with reqctx.use(reqctx.service("domain-intelligence")):
            backfill.refresh_current_notices(plane[1], limit=100)

        events = _facts_events(plane)
        sc_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:sichuan-ggzy-construction" in e["data"]["rights_tags"])
        ah_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:anhui-ggzy-construction" in e["data"]["rights_tags"])
        hf_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:hefei-ggzy-engineer" in e["data"]["rights_tags"])
        nat_evs = [e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:national-public-resources" in e["data"]["rights_tags"]]
        assert len(nat_evs) == 2
        nat_ev, nat_ah_ev = nat_evs

        sc_id = sc_ev["data"]["fact_id"]
        ah_id = ah_ev["data"]["fact_id"]
        hf_id = hf_ev["data"]["fact_id"]
        nat_id = nat_ev["data"]["fact_id"]
        nat_ah_id = nat_ah_ev["data"]["fact_id"]

        # 1. Fail-closed when national-public-resources is unapproved: sichuan keeps opaque pcl_ key with count==1 (no leak)
        only_sc = route(owner(plane[1], RegistryDiscoveryPolicy(reader, ["sichuan-ggzy-construction"])))
        mut_sc_only = next(m for m in _mutations(only_sc, sc_ev) if m["ref"]["id"] == sc_id)
        assert mut_sc_only["project_group_key"].startswith("pcl_")
        assert mut_sc_only["is_cluster_rep"] is True
        assert mut_sc_only.get("project_notice_count") == 1

        # 2. Uncoded Pair A (sichuan <-> national) + Combined 3-way Triangle B (anhui coded + hefei uncoded + national uncoded)
        all_nat = route(owner(plane[1], RegistryDiscoveryPolicy(reader, ["sichuan-ggzy-construction", "national-public-resources", "anhui-ggzy-construction", "hefei-ggzy-engineer"])))
        mut_sc = next(m for m in _mutations(all_nat, sc_ev) if m["ref"]["id"] == sc_id)
        mut_nat = next(m for m in _mutations(all_nat, nat_ev) if m["ref"]["id"] == nat_id)
        assert mut_sc["project_group_key"].startswith("pcl_")
        assert mut_sc["project_group_key"] == mut_nat["project_group_key"]
        assert mut_sc["project_notice_count"] == 1

        mut_ah = next(m for m in _mutations(all_nat, ah_ev) if m["ref"]["id"] == ah_id)
        mut_hf = next(m for m in _mutations(all_nat, hf_ev) if m["ref"]["id"] == hf_id)
        mut_nat_ah = next(m for m in _mutations(all_nat, nat_ah_ev) if m["ref"]["id"] == nat_ah_id)
        assert mut_ah["project_group_key"].startswith("pcl_")
        assert mut_ah["project_group_key"] == mut_hf["project_group_key"] == mut_nat_ah["project_group_key"]
        assert mut_ah["project_group_key"] != mut_sc["project_group_key"]
        assert mut_hf["project_stage"] == "awarded"
    finally:
        reader.close()


def test_wave11a1_brand_org_and_category_hygiene():
    """Wave 11A-1: unify bilingual/sub-brand aliases, block 海康路 road noise & 机房屏蔽, purge candidate noise & CJK spaces."""
    from miaoqia.domain_intelligence.domain.notice_projection import (
        effective_region_code,
        extract_search_metadata_fields,
    )

    fact = {
        "notice_type": "candidate",
        "procurement_category": None,
        "title": {"value": "海康路综合整治项目及华为 HUAWEI与Pantum打印机采购"},
        "buyer": {"name_raw": "深圳市 龙岗区中心医院（无联合体）"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "lots": [{
            "lot_key": "1",
            "items": [
                {"name": {"value": "病房基础设备"}, "brand_required": {"value": "华为 HUAWEI"}},
                {"name": {"value": "办公打印"}, "brand_required": {"value": "Pantum、LANXUM、DASCOM、TOEC、联想至像"}},
            ],
            "bid_results": [
                {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "广西交通设 计集团有限公司（无联合体）"}},
                {"stage": "candidate", "rank": 2, "bidder": {"name_raw": "专家1"}},
                {"stage": "candidate", "rank": 3, "bidder": {"name_raw": "综合评估得分或备注"}},
                {"stage": "candidate", "rank": 4, "bidder": {"name_raw": "经评审的投标价（元）或否决投标理由"}},
                {"stage": "candidate", "rank": 5, "bidder": {"name_raw": "职务"}},
                {"stage": "candidate", "rank": 6, "bidder": {"name_raw": "职务（如有）"}},
                {"stage": "candidate", "rank": 7, "bidder": {"name_raw": "职称"}},
                {"stage": "candidate", "rank": 8, "bidder": {"name_raw": "专业医疗科技有限公司"}},
            ],
        }],
    }
    meta = extract_search_metadata_fields(fact)
    assert meta["buyer"] == "深圳市龙岗区中心医院"
    assert meta["candidates"] == ["广西交通设计集团有限公司", "专业医疗科技有限公司"]
    assert set(meta["brands"]) == {"华为", "奔图", "立思辰", "得实", "光电通", "联想"}
    assert "海康威视" not in meta["brands"]

    shield_meta = extract_search_metadata_fields({
        "notice_type": "tender",
        "title": {"value": "某人民医院CT室机房屏蔽及射线防护改造工程"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
    })
    assert "medical_equipment" not in shield_meta.get("categories", [])

    med_meta = extract_search_metadata_fields({
        "notice_type": "award",
        "title": {"value": "深圳市宝安区空海医院、深圳市宝安区儿童医院耳鼻喉科设备一批"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
    })
    assert med_meta.get("procurement_category") == "goods"


def test_wave11bfix_procurement_category_symmetry():
    """Wave 11B-Fix: Python _common/notice_projection parity for lab instruments, servers, serverless & IT services."""
    from miaoqia.domain_intelligence.domain.notice_projection import _normalize_procurement_category
    from miaoqia_pack_procurement.extractors._common import normalize_procurement_category

    cases = [
        ("复旦大学大内存计算服务器；CPU计算服务器科研急需采购成交结果公告", "goods"),
        ("某单位服务器运维服务采购公告", "services"),
        ("紫金山实验室面向无服务器数据中心的资源控制与系统中标公告采购包1", "services"),
        ("复旦大学无线表面肌电测试仪（第二次）快速交易采购公告", "goods"),
        ("南京市数据局信息系统2027年运维项目采购公告", "services"),
    ]
    for title, expected in cases:
        assert _normalize_procurement_category(None, title) == expected, title
        assert normalize_procurement_category(None, title) == expected, title

    assert _normalize_procurement_category(None, "某单位服务器运维项目", ["industrial_equipment"]) == "services"
    assert normalize_procurement_category(None, "某单位服务器运维项目", ["industrial_equipment"]) == "services"
    assert _normalize_procurement_category(None, "某单位服务器采购", ["industrial_equipment"]) == "goods"
    assert normalize_procurement_category(None, "某单位服务器采购", ["industrial_equipment"]) == "goods"
    assert _normalize_procurement_category(None, "无服务器架构计算平台") is None
    assert normalize_procurement_category(None, "无服务器架构计算平台") is None


def test_commit1b_bid_entries_canonical_schema():
    from miaoqia.domain_intelligence.domain.notice_projection import (
        effective_region_code,
        extract_search_metadata_fields,
    )
    fact_total = {
        "id": "ntc_" + "B" * 26,
        "version": 1,
        "notice_type": "candidate",
        "title": {"value": "某医院彩超设备采购中标候选人公示"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {
                    "stage": "candidate",
                    "rank": 1,
                    "price_kind": "total",
                    "bidder": {"name_raw": "第一候选科技有限公司"},
                    "price": {"value": "1880000", "currency": "CNY", "raw": "188万元"},
                },
                {
                    "stage": "candidate",
                    "rank": 2,
                    "bidder": {"name_raw": "第二单价候选公司"},
                    "price_kind": "unit",
                    "price": {"value": "500", "currency": "CNY", "raw": "500元/套"},
                },
            ],
        }],
        "observed_at": "2026-12-07T00:00:00Z",
        "recorded_at": "2026-12-07T00:00:00Z",
    }
    meta = extract_search_metadata_fields(fact_total)
    assert meta["rank1_candidates"] == ["第一候选科技有限公司"]
    assert meta["candidate_rank1_amount_cny"] == 1880000.0
    assert meta["bid_entries"] == [
        {
            "rank": 1,
            "bidder_name": "第一候选科技有限公司",
            "price_cny": 1880000.0,
            "price_kind": "total",
        },
        {
            "rank": 2,
            "bidder_name": "第二单价候选公司",
            "price_kind": "unit",
        },
    ]


def test_commit2b_tier_abc_brand_isolation_and_specs_retention():
    """Tier A populates brands[], Tier B is dropped everywhere, and Tier C moves to item_specs without polluting brands[]."""
    from miaoqia.domain_intelligence.domain.notice_projection import (
        effective_region_code,
        extract_search_metadata_fields,
    )

    fact = {
        "id": "ntc_" + "C" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某医院检验科设备采购招标公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "lots": [{
            "lot_key": "1",
            "items": [{
                "name": {"value": "检验设备"},
                "spec": {"value": "台式全自动"},
                "brand_required": {
                    "value": "迈瑞医疗、英潍捷基、联塑牌、上海联影医疗科技有限公司、高密市、北京市、国产、按附件要求、新锐科技牌未知品牌X"
                },
            }],
        }],
        "observed_at": "2026-12-08T00:00:00Z",
        "recorded_at": "2026-12-08T00:00:00Z",
    }
    meta = extract_search_metadata_fields(fact)
    assert meta["brands"] == ["迈瑞", "赛默飞", "联塑", "联影"]
    assert "台式全自动" in meta["item_specs"]
    assert "新锐科技牌未知品牌X" in meta["item_specs"]
    for dropped in ("高密市", "北京市", "国产", "按附件要求"):
        assert dropped not in meta["brands"]
        assert dropped not in meta["item_specs"]


def test_commit3b_rights_changed_cluster_failover_and_ntc_fanout_and_batch_clusters(plane, pg_factory):
    """Commit 3B: RIGHTS_CHANGED cluster sibling failover, ntc_ fanout pagination, and owner-rights-verified notice_clusters_batch."""
    from miaoqia.domain_intelligence.application import queries as dom_queries, read_transport

    dsns, operator_dsn = pg_factory(), pg_factory()
    db.migrate(dsns["owner"], ACQ_MIGRATIONS)
    reader_name = urlsplit(dsns["app"]).username
    operator_name = urlsplit(operator_dsn["app"]).username
    provision(dsns["owner"], reader_name, operator_name)
    with psycopg.connect(dsns["owner"]) as conn:
        for sid in ("hefei-ggzy-engineer", "anhui-ggzy-construction"):
            conn.execute("INSERT INTO acq_sources(source_id,handler,access) VALUES (%s,'test:Handler','{}')", (sid,))
    reader = Registry(dsns["app"])
    operator = Registry(dsns["app"].replace(reader_name + ":", operator_name + ":"))
    try:
        with reqctx.use(CTX):
            reader.ensure_reader()

        art_hf = replace(
            corpus_artifact(CORPUS / "official-building-tender-20261026"),
            source_id="hefei-ggzy-engineer",
            source_key="c3b-hf-1",
            rights_tags=["public:hefei-ggzy-engineer"],
        )
        art_ah = replace(
            corpus_artifact(CORPUS / "official-building-award-20261026"),
            source_id="anhui-ggzy-construction",
            source_key="c3b-ah-1",
            rights_tags=["public:anhui-ggzy-construction"],
        )
        with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
            rh = plane[2].ingest(conn, art_hf).revisions[0]
            ra = plane[2].ingest(conn, art_ah).revisions[0]
        _materialize(plane, plane[3].extractions.revision(rh))
        _materialize(plane, plane[3].extractions.revision(ra))

        events = _facts_events(plane)
        hf_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:hefei-ggzy-engineer" in e["data"]["rights_tags"])
        ah_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:anhui-ggzy-construction" in e["data"]["rights_tags"])
        hf_id, ah_id = hf_ev["data"]["fact_id"], ah_ev["data"]["fact_id"]

        # 1. ntc_ cluster fan-out pagination when page_size == 1 (notice_chunks enabled)
        class _EmptyChunks:
            def read(self, ref, allow, *, deadline):
                class _Doc:
                    spans = ()
                return _Doc()

        policy = RegistryDiscoveryPolicy(reader, ["hefei-ggzy-engineer", "anhui-ggzy-construction"])
        paged_handle = route(owner(plane[1], policy, notice_chunks=_EmptyChunks()))
        ordered_pair = sorted([hf_id, ah_id])
        pages = []
        after = ""
        while True:
            body = {"event": ah_ev, "after": after} if after else ah_ev
            prep = _prepared(paged_handle, body)
            assert len(prep.payload["mutations"]) == 1
            pages.append(prep.payload["mutations"][0])
            prep.before_send(time.monotonic() + 5)
            after = prep.payload.get("next_after") or ""
            if not after:
                break
        assert [m["ref"]["id"] for m in pages] == ordered_pair

        # 2. Both approved -> anhui is cluster_rep, hefei sees project_stage='awarded' and is_cluster_rep=False
        both_handle = route(owner(plane[1], policy))
        muts_before = {m["ref"]["id"]: m for m in _mutations(both_handle, ah_ev)}
        assert muts_before[ah_id]["is_cluster_rep"] is True
        assert muts_before[hf_id]["is_cluster_rep"] is False
        assert muts_before[hf_id]["project_stage"] == "awarded"

        # 3. Revoke anhui-ggzy-construction -> RIGHTS_CHANGED sweep re-projects BOTH anhui (withdrawn) AND hefei (failover rep)
        with reqctx.use(CTX):
            epoch = operator.command(
                {"action": "revoke_public", "source_id": "anhui-ggzy-construction", "expected_epoch": 0},
                "fixture-operator",
                "commit3b-failover-test",
            )
        with psycopg.connect(dsns["owner"]) as conn:
            ((revoke_ev,),) = conn.execute(
                """
                SELECT envelope FROM kernel_outbox WHERE topic='public.acquisition'
                  AND partition_key=%s AND envelope->'data'->>'rights_version'=%s
                """,
                ("anhui-ggzy-construction", str(epoch)),
            ).fetchall()

        approved_sources = {"hefei-ggzy-engineer", "anhui-ggzy-construction"}

        def admit_batch(op, inputs, deadline):
            srcs = {g["source_id"] for g in inputs}
            if not srcs <= approved_sources:
                raise PermissionError("source denied")
            snapshot_set = frozenset(srcs)
            def confirm(rem):
                if not snapshot_set <= approved_sources:
                    raise PermissionError("revoked before send")
            return confirm

        fact_queries = dom_queries.Queries(
            plane[1],
            allowed=lambda tags, purpose: True,
            provenance=evidence.source_requirements(plane[0]),
        )
        handlers = {
            path: fn
            for path, (_op, fn) in read_transport.routes(
                fact_queries,
                evidence=None,
                admit=admit_batch,
                evidence_groups=lambda *_: (),
            ).items()
        }
        batch_fn = handlers["/internal/v1/data/get-facts-batch"]
        user_ctx = reqctx.Context(reqctx.Principal("u1", "user"), "tnt_01ARZ3NDEKTSV4RRFFQ69G5FAV", "cell-01", "interactive")

        # 4a. Forged approved_sources containing an unapproved/unknown source does NOT bypass owner admit()
        approved_sources = {"hefei-ggzy-engineer"}
        with reqctx.use(user_ctx):
            res_only_hf = batch_fn(
                {
                    "basis": {"view": "current", "recorded_cutoff": None},
                    "items": [{"fact_id": hf_id, "version": 1}],
                    "approved_sources": ["hefei-ggzy-engineer", "anhui-ggzy-construction", "forged-source"],
                },
                time.monotonic() + 5,
            )
            res_only_hf.before_send(time.monotonic() + 5)
            nc_only_hf = res_only_hf.payload["notice_clusters"][hf_id]
            assert nc_only_hf["cluster_stage"] == "announced"
            assert nc_only_hf["member_count"] == 1
            assert nc_only_hf["is_cluster_rep"] is True

        # 4b. When anhui IS approved -> notice_clusters upgrades hefei stage to awarded & revoking anhui before send fails closed
        approved_sources = {"hefei-ggzy-engineer", "anhui-ggzy-construction"}
        with reqctx.use(user_ctx):
            res_both = batch_fn(
                {
                    "basis": {"view": "current", "recorded_cutoff": None},
                    "items": [{"fact_id": hf_id, "version": 1}],
                    "approved_sources": ["anhui-ggzy-construction", "hefei-ggzy-engineer"],
                },
                time.monotonic() + 5,
            )
            nc_both = res_both.payload["notice_clusters"][hf_id]
            assert nc_both["cluster_stage"] == "awarded"
            assert nc_both["member_count"] == 2
            assert nc_both["is_cluster_rep"] is False
            approved_sources = {"hefei-ggzy-engineer"}
            with pytest.raises(PermissionError):
                res_both.before_send(time.monotonic() + 5)

        # Verify RIGHTS_CHANGED sweep with anhui revoked promotes hefei back to cluster_rep + announced
        handle_after_revoke = route(owner(plane[1], policy))
        sweep_muts = {m["ref"]["id"]: m for m in _mutations(handle_after_revoke, revoke_ev)}
        assert sweep_muts[ah_id]["withdrawn"] is True
        assert sweep_muts[hf_id]["withdrawn"] is False
        assert sweep_muts[hf_id]["is_content_dup"] is False
        assert sweep_muts[hf_id]["is_cluster_rep"] is True
        assert sweep_muts[hf_id]["project_stage"] == "announced"
        assert "cluster_rep" in sweep_muts[hf_id]["dedup_roles"]
        assert "award_amount_cny" not in sweep_muts[hf_id] or sweep_muts[hf_id]["award_amount_cny"] is None
    finally:
        operator.close()
        reader.close()


def test_wave13b_tiny_unit_rate_emall_parity():
    from miaoqia.domain_intelligence.domain.notice_projection import (
        extract_notice_current,
        extract_search_metadata_fields,
    )

    suppressed_cases = [
        ("ntc_" + "U" * 26, "新沂市2026年秋粮作物一喷多促物资采购", "25.15"),
        ("ntc_" + "V" * 26, "新疆维吾尔自治区第二济困医院邻苯二甲醛消毒液采购中标结果公告", "122"),
        ("ntc_" + "W" * 26, "新疆维吾尔自治区第六人民医院临床检验试剂第七批采购中标结果公告", "520.3"),
        ("ntc_" + "X" * 26, "余姚市城区四街道餐厨垃圾收集运输处置服务项目中标结果公告", "772.21"),
        ("ntc_" + "F" * 26, "关于轿车的框架协议合同公告", "541"),
    ]
    for fid, title, val in suppressed_cases:
        fact = {
            "id": fid, "version": 1, "notice_type": "award",
            "title": {"value": title},
            "award_amount": {"value": val, "currency": "CNY", "raw": f"{val}元"},
            "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
        }
        assert "award_amount_cny" not in extract_search_metadata_fields(fact), fid
        assert extract_notice_current(fact, source_id="national-public-resources")["award_amount_cny"] is None

    preserved_cases = [
        ("ntc_" + "E" * 26, "上海健康医学院附属崇明医院关于连接线的网上超市采购项目成交公告", "49.9"),
    ]
    for fid, title, val in preserved_cases:
        fact = {
            "id": fid, "version": 1, "notice_type": "award",
            "title": {"value": title},
            "award_amount": {"value": val, "currency": "CNY", "raw": f"{val}元"},
            "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
        }
        assert extract_search_metadata_fields(fact)["award_amount_cny"] == float(val)
        assert float(extract_notice_current(fact, source_id="shanghai-government-procurement")["award_amount_cny"]) == float(val)

    tiny_cand = {
        "id": "ntc_" + "K" * 26, "version": 1, "notice_type": "candidate",
        "title": {"value": "某医院试剂单价招标中标候选人公示"},
        "lots": [{"lot_key": "1", "bid_results": [
            {"stage": "candidate", "rank": 1, "price_kind": "total", "price": {"value": "88.5", "currency": "CNY"}},
        ]}],
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert "candidate_rank1_amount_cny" not in extract_search_metadata_fields(tiny_cand)

    # Wave 13C: candidate_rank1_amount_cny falls back into effective_amount_cny when budget/max_price/award absent
    cand_fallback = {
        "id": "ntc_" + "L" * 26, "version": 1, "notice_type": "candidate",
        "title": {"value": "某大桥施工总承包中标候选人公示"},
        "lots": [{"lot_key": "1", "bid_results": [
            {"stage": "candidate", "rank": 1, "price_kind": "total", "price": {"value": "7980000000", "currency": "CNY"}},
            {"stage": "candidate", "rank": 2, "price_kind": "total", "price": {"value": "8010000000", "currency": "CNY"}},
        ]}],
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
    }
    cf_meta = extract_search_metadata_fields(cand_fallback)
    assert cf_meta["candidate_rank1_amount_cny"] == 7980000000.0
    assert cf_meta["effective_amount_cny"] == 7980000000.0


def test_wave15a_cross_tx_relink_singleton_reprojects_notice(plane, export, monkeypatch):
    """Wave 15A: cross-transaction singleton pp_* v1 from relink_pending_notices re-projects its linked notice."""
    import types
    from sqlalchemy import text
    from miaoqia.domain_intelligence.application import backfill, projects
    from miaoqia.kernel import reqctx

    handle, _, _ = export
    rev = _ingest(plane, "tender", [f"public:{SOURCE}"])
    facts = deepcopy(list(rev.facts))
    facts[0].pop("project_code", None)
    rev_unlinked = replace(rev, id="exr_" + "W" * 26, source_key="w15a-relink-sgl", facts=tuple(facts))

    with monkeypatch.context() as mp:
        mp.delitem(projects.NAMESPACES, SOURCE, raising=False)
        _materialize(plane, rev_unlinked)

    ntc_ev = next(e for e in _facts_events(plane) if e["subject"].startswith("ntc_"))
    ntc_id = ntc_ev["subject"]
    ntc_mut_before = _mutations(handle, ntc_ev)[0]
    assert "project_id" not in ntc_mut_before

    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        conn.execute(text("""
            INSERT INTO dom_notice_link_resolutions (notice_id, notice_version, rule_version, project_id, status, reason)
            VALUES (:n, 1, 'procurement-project@1.0.0', NULL, 'pending_project_code', '{}'::jsonb)
        """), {"n": ntc_id})

    reader = types.SimpleNamespace(
        revision=lambda ref: rev_unlinked if ref == rev_unlinked.id else plane[3].extractions.revision(ref)
    )
    with reqctx.use(reqctx.service("domain-intelligence")):
        summary = backfill.relink_pending_notices(plane[1], reader, batch_size=10)
    assert summary["confirmed"] == 1

    pp_ev = next(e for e in reversed(_facts_events(plane)) if e["subject"].startswith("pp_"))
    pp_id = pp_ev["subject"]
    reproj_muts = _mutations(handle, pp_ev)
    assert {m["ref"]["id"] for m in reproj_muts} == {ntc_id, pp_id}
    ntc_mut_after = next(m for m in reproj_muts if m["ref"]["id"] == ntc_id)
    assert ntc_mut_after["project_id"] == pp_id
    assert ntc_mut_after["project_stage"] == "announced"


def test_wave15c_brand_org_masking_and_amended_project_deadline_override(plane, export):
    from miaoqia.domain_intelligence.domain.notice_projection import (
        effective_region_code,
        extract_search_metadata_fields,
    )

    # 1. Brand org-name masking & compound excludes (人大金仓 != 大金, 曙光医院 != 曙光, 中科曙光 -> 曙光)
    kingbase_fact = {
        "id": "ntc_" + "K" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "上海中医药大学附属曙光医院人大金仓数据库软件采购项目"},
        "buyer": {"name_raw": "上海中医药大学附属曙光医院"},
        "search_keywords": [{"keyword": "上海中医药大学附属曙光医院"}, {"keyword": "曙光医院"}, {"keyword": "人大金仓"}],
        "decision_brief": {"summary": "上海中医药大学附属曙光医院拟采购人大金仓数据库一套"},
        "lots": [{"lot_key": "1"}],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    kb_meta = extract_search_metadata_fields(kingbase_fact)
    assert kb_meta["brands"] == ["人大金仓"]
    assert kb_meta["procurement_category"] == "goods"

    real_sugon_fact = {
        "id": "ntc_" + "S" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某研究院中科曙光服务器采购中标公告"},
        "buyer": {"name_raw": "某研究院"},
        "lots": [{"lot_key": "1"}],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert extract_search_metadata_fields(real_sugon_fact)["brands"] == ["曙光"]

    # 2. Search projection: when project_stage == "amended", project's amended deadlines override
    #    the original tender's earlier bid_submission_at in BOTH OpenSearch mutation and queries.project_links_batch.
    from miaoqia.domain_intelligence.application import queries as dom_queries
    from miaoqia.kernel import reqctx

    handle, _, _ = export
    rev_t = _ingest(plane, "tender", [f"public:{SOURCE}"])
    f_t = deepcopy(list(rev_t.facts))
    t_prov = deepcopy(f_t[0]["title"]["prov"])
    f_t[0]["project_code"] = {"value": "W15C-PROJ-DDL", "prov": t_prov}
    f_t[0]["published_at"] = {"value": "2026-12-01T08:00:00Z", "precision": "second", "prov": t_prov}
    f_t[0]["lots"] = [{
        "lot_key": "1",
        "deadlines": [{"id": "ddl_" + "T" * 26, "type": "bid_submission", "at": {"value": "2026-12-10T09:00:00Z", "precision": "second", "prov": t_prov}}],
    }]
    _materialize(plane, replace(rev_t, id="exr_" + "X" * 26, source_key="w15c-proj-t", facts=tuple(f_t)))
    tender_id = next(e for e in _facts_events(plane) if e["subject"].startswith("ntc_"))["data"]["fact_id"]

    f_a = deepcopy(list(rev_t.facts))
    a_prov = deepcopy(f_a[0]["title"]["prov"])
    f_a[0]["notice_type"] = "amendment"
    f_a[0]["title"]["value"] = "某工程延期更正公告"
    f_a[0]["project_code"] = {"value": "W15C-PROJ-DDL", "prov": a_prov}
    f_a[0]["published_at"] = {"value": "2026-12-04T08:00:00Z", "precision": "second", "prov": a_prov}
    f_a[0]["amendment"] = {"amends_notice_ids": [], "original_reference": f_a[0]["title"], "changes": []}
    f_a[0]["lots"] = [{
        "lot_key": "1",
        "deadlines": [{"id": "ddl_" + "A" * 26, "type": "bid_submission", "at": {"value": "2026-12-15T09:00:00Z", "precision": "second", "prov": a_prov}}],
    }]
    _materialize(plane, replace(rev_t, id="exr_" + "Y" * 26, source_key="w15c-proj-a", facts=tuple(f_a)))

    ev_pp = _facts_events(plane)[-1]
    assert ev_pp["data"]["object_type"] == "tendering.procurement_project"
    pp_muts = _mutations(handle, ev_pp)
    tender_mut = next(m for m in pp_muts if m["ref"]["id"] == tender_id)
    assert tender_mut["project_stage"] == "amended"
    assert tender_mut["bid_submission_at"] == "2026-12-15T09:00:00Z"

    with reqctx.use(replace(reqctx.service("test"), purpose="interactive")):
        reader = dom_queries.Queries(plane[1], allowed=lambda tags, purpose: True)
        tender_full = reader.get_fact(tender_id, dom_queries.Basis("current")).fact
        links = reader.project_links_batch([tender_full])
    assert links[tender_id]["stage"] == "amended"
    assert links[tender_id]["bid_submission_at"] == "2026-12-15T09:00:00Z"

    # 3. Single-lot tender containing both initial and amended bid_submission deadlines selects the latest (2026-12-15)
    dual_ddl_tender = {
        "id": "ntc_" + "D" * 26,
        "version": 2,
        "notice_type": "tender",
        "title": {"value": "秀山县公安局城镇监控智能化项目询价公告"},
        "published_at": {"value": "2026-12-08T16:00:00Z"},
        "observed_at": "2026-12-08T16:05:00Z",
        "recorded_at": "2026-12-08T16:05:00Z",
        "lots": [{
            "lot_key": "1",
            "deadlines": [
                {"type": "bid_submission", "at": {"value": "2026-12-10T01:00:00Z"}},
                {"type": "bid_submission", "at": {"value": "2026-12-15T06:00:00Z"}},
            ],
        }],
    }
    from datetime import datetime, timezone
    dd_meta = extract_search_metadata_fields(dual_ddl_tender)
    assert dd_meta["bid_submission_at"] == datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)


def test_wave15g_export_singleton_check_works_under_column_level_grants(plane, export, pg_factory, monkeypatch):
    """Regression: _prepare_project_upsert must not read system column xmin on dom_fact_versions."""
    import types
    from urllib.parse import urlunsplit
    from psycopg import sql
    from miaoqia.domain_intelligence.application import backfill, projects

    _, _, reader = export
    dom_dsns = plane[4]
    helper_dsns = pg_factory()
    app_parts = urlsplit(dom_dsns["app"])
    helper_app = urlsplit(helper_dsns["app"])
    restricted_role = helper_app.username
    restricted_dsn = urlunsplit(app_parts._replace(netloc=helper_app.netloc))

    grant_tables = (
        "dom_notice_links", "dom_notice_link_resolutions", "dom_project_dependencies",
        "dom_proc_notices_current", "dom_project_clusters", "dom_project_cluster_members",
        "dom_version_requirements", "dom_buyer_aliases", "dom_project_key_aliases",
        "dom_notice_canonical_keys", "dom_project_cluster_events",
        "dom_award_lines", "dom_award_brand_lines", "dom_award_item_quotes", "dom_notice_search_enrichments", "dom_fact_retractions",
    )
    ident = sql.Identifier(restricted_role)
    with psycopg.connect(dom_dsns["owner"], autocommit=True) as conn:
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(app_parts.path.lstrip("/")), ident))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(ident))
        conn.execute(sql.SQL("REVOKE ALL ON dom_facts, dom_fact_versions FROM {}, PUBLIC").format(ident))
        conn.execute(sql.SQL(
            "GRANT SELECT (id, info_domain, object_type, source_id, source_key, ordinal, current_version) ON dom_facts TO {}"
        ).format(ident))
        conn.execute(sql.SQL(
            "GRANT SELECT (fact_id, version, content, snapshot_ref, revision_ref, schema_version, changed_fields, rights_tags) "
            "ON dom_fact_versions TO {}"
        ).format(ident))
        for tbl in grant_tables:
            conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(tbl), ident))
        conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON dom_search_projection TO {}").format(ident))

    restricted_db = db.Database(restricted_dsn, pool_timeout=1)
    try:
        restricted_handle = route(owner(restricted_db, RegistryDiscoveryPolicy(reader, [SOURCE])))

        # Case 1: same-transaction singleton pp_* v1
        rev = _ingest(plane, "tender", [f"public:{SOURCE}"])
        _materialize(plane, rev)
        pp_same_ev = next(e for e in reversed(_facts_events(plane)) if e["subject"].startswith("pp_"))
        same_muts = _mutations(restricted_handle, pp_same_ev)
        assert {m["ref"]["id"] for m in same_muts} == {pp_same_ev["subject"]}

        # Case 2: cross-transaction singleton pp_* v1 from relink_pending_notices
        facts = deepcopy(list(rev.facts))
        facts[0].pop("project_code", None)
        facts[0]["title"] = {**facts[0]["title"], "value": "某独立跨事务单例回链测试项目采购公告"}
        facts[0]["buyer"] = {**facts[0]["buyer"], "name_raw": "某独立跨事务测试采购医院"}
        rev_unlinked = replace(rev, id="exr_" + "G" * 26, source_key="w15g-relink-sgl", facts=tuple(facts))
        with monkeypatch.context() as mp:
            mp.delitem(projects.NAMESPACES, SOURCE, raising=False)
            _materialize(plane, rev_unlinked)
        ntc_ev = next(e for e in reversed(_facts_events(plane)) if e["subject"].startswith("ntc_"))
        ntc_id = ntc_ev["subject"]
        with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
            conn.execute(text("""
                INSERT INTO dom_notice_link_resolutions (notice_id, notice_version, rule_version, project_id, status, reason)
                VALUES (:n, 1, 'procurement-project@1.0.0', NULL, 'pending_project_code', '{}'::jsonb)
            """), {"n": ntc_id})
        rev_reader = types.SimpleNamespace(
            revision=lambda ref: rev_unlinked if ref == rev_unlinked.id else plane[3].extractions.revision(ref)
        )
        with reqctx.use(reqctx.service("domain-intelligence")):
            assert backfill.relink_pending_notices(plane[1], rev_reader, batch_size=10)["confirmed"] == 1
        pp_relink_ev = next(e for e in reversed(_facts_events(plane)) if e["subject"].startswith("pp_"))
        relink_muts = _mutations(restricted_handle, pp_relink_ev)
        assert {m["ref"]["id"] for m in relink_muts} == {ntc_id, pp_relink_ev["subject"]}
    finally:
        restricted_db.close()
        with psycopg.connect(dom_dsns["owner"], autocommit=True) as conn:
            conn.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(ident))
            conn.execute(sql.SQL("REVOKE USAGE ON SCHEMA public FROM {}").format(ident))
            conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(sql.Identifier(app_parts.path.lstrip("/")), ident))


def test_wave16c_strict_single_tier_brands_org_masking_and_manufacturer():
    """Wave 16C: brands mask ALL org roles (winner/agency/buyer), harvest manufacturer.name_raw, and never leak search_keywords or decision_brief."""
    fact_w16c = {
        "id": "ntc_01W16CBR0000000000000001",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "三星电子医疗有限公司及威高集团代理某医院迈瑞彩超采购项目"},
        "buyer": {"name_raw": "东软医疗管理学院附属医院"},
        "agencies": [{"name_raw": "华为技术咨询有限公司"}],
        "search_keywords": [{"keyword": "奥林巴斯内窥镜"}, {"keyword": "强生吻合器"}],
        "decision_brief": {"summary": "本项目拟参考海康威视及西门子标准进行验收。"},
        "lots": [
            {
                "lot_key": "1",
                "items": [{"name": {"value": "彩色多普勒超声诊断仪"}}],
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "三星电子医疗有限公司"},
                        "awarded_items": [
                            {
                                "name": {"value": "监护仪"},
                                "manufacturer": {"name_raw": "飞利浦(中国)投资有限公司"},
                            }
                        ],
                    }
                ],
            }
        ],
        "contract": {
            "items": [
                {
                    "name": {"value": "呼吸机"},
                    "manufacturer": {"name_raw": "GE医疗系统贸易发展(上海)有限公司"},
                }
            ]
        },
    }
    meta = search_projection._metadata(fact_w16c)
    assert set(meta["brands"]) == {"迈瑞", "飞利浦", "GE"}
    for forbidden in ("三星", "威高", "华为", "东软医疗", "奥林巴斯", "强生", "海康威视", "西门子"):
        assert forbidden not in meta["brands"]
    assert "奥林巴斯内窥镜" in meta["search_keywords"]


def test_wave17a_amount_outliers_emall_taxonomy_and_region_hints():
    from miaoqia.domain_intelligence.domain.notice_projection import (
        effective_region_code,
        extract_search_metadata_fields,
    )

    # 1. 4.5B CNY typo budget vs 230k award suppresses corrupt budget and prefers award_amount_cny
    dingxi_award = {
        "id": "ntc_01W17A000000000000000001",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "定西市人民医院诊疗服务能力提升项目中标结果公告"},
        "budget": {"raw": "小写：450000.00万元", "value": "4500000000", "currency": "CNY"},
        "award_amount": {"raw": "230000.00元", "value": "230000", "currency": "CNY"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
    }
    dmeta = extract_search_metadata_fields(dingxi_award)
    assert "budget_cny" not in dmeta
    assert dmeta["award_amount_cny"] == 230000.0
    assert dmeta["effective_amount_cny"] == 230000.0

    # 2. Genuine high-value tender without award (25.788B China Telecom AI servers) is preserved untouched
    telecom_tender = {
        "id": "ntc_01W17A000000000000000002",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "中国电信2026年智算超节点（N系列）集群设备集中采购项目招标公告"},
        "max_price": {"raw": "2,578,846.00万元", "value": "25788460000", "currency": "CNY"},
        "subject_categories": [{"category": {"code": "it_software"}}],
    }
    tmeta = extract_search_metadata_fields(telecom_tender)
    assert tmeta["max_price_cny"] == 25788460000.0
    assert tmeta["effective_amount_cny"] == 25788460000.0

    # 3. Works candidate < 10,000 CNY (e.g. 1,959 unit bid) is suppressed
    works_cand = {
        "id": "ntc_01W17A000000000000000003",
        "version": 1,
        "notice_type": "candidate",
        "procurement_category": "works",
        "title": {"value": "某市道路改造施工工程中标候选人公示"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "candidate",
                "rank": 1,
                "price_kind": "total",
                "price": {"value": "1959", "currency": "CNY"},
                "bidder": {"name_raw": "某建工集团有限公司"},
            }],
        }],
    }
    wcmeta = extract_search_metadata_fields(works_cand)
    assert "candidate_rank1_amount_cny" not in wcmeta
    assert "effective_amount_cny" not in wcmeta
    assert wcmeta.get("bid_entries", [{}])[0].get("price_cny") is None

    # 4. Deterministic e_mall method inference from title + agency consulting bleed self-heal + region hints
    emall_med = {
        "id": "ntc_01W17A000000000000000004",
        "version": 1,
        "notice_type": "award",
        "rights_tags": ["public:national-public-resources"],
        "title": {"value": "浙江五石中正工程咨询有限公司关于温岭市第一人民医院超声诊断仪网上超市采购成交公告"},
        "subject_categories": [{"category": {"code": "consulting_design"}}, {"category": {"code": "medical_equipment"}}],
        "project_owner": {"name_raw": "温岭市第一人民医院", "uscc": "12331081472512345X"},
        "award_amount": {"value": "58000", "currency": "CNY"},
    }
    emeta = extract_search_metadata_fields(emall_med)
    assert emeta["method"] == "e_mall"
    assert emeta["procurement_category"] == "goods"
    assert emeta["categories"] == ["medical_equipment"]
    assert effective_region_code(emall_med, source_id="national-public-resources") == "331081"

    # Wave 17B-2: intelligent-building works promotion + Round-2 active deadline isolation
    intel_works = {
        "id": "ntc_01W17B200000000000000005",
        "version": 1,
        "notice_type": "tender",
        "procurement_category": "goods",
        "rights_tags": ["public:anhui-ggzy-construction"],
        "title": {"value": "合肥体育运动学校新校区建设项目智能化工程招标公告（评定分离）"},
        "subject_categories": [{"category": {"code": "security_weak_current"}}],
        "published_at": {"value": "2026-12-01T08:00:00Z"},
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-10T01:00:00Z"}}]}],
    }
    imeta = extract_search_metadata_fields(intel_works)
    assert imeta["procurement_category"] == "works"

    rebid_r2 = {
        "id": "ntc_01W17B200000000000000006",
        "version": 1,
        "notice_type": "tender",
        "rights_tags": ["public:anhui-ggzy-construction"],
        "title": {"value": "合肥体育运动学校新校区建设项目智能化工程（第二次）招标公告"},
        "published_at": {"value": "2026-12-12T08:00:00Z"},
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-28T01:00:00Z"}}]}],
    }
    from miaoqia.domain_intelligence.domain.notice_projection import derive_project_effective_deadlines
    assert derive_project_effective_deadlines("announced", [intel_works, rebid_r2])["bid_submission_at"] == "2026-12-28T01:00:00Z"

    # Wave 17C-1: glued multi-buyer splits into atomic buyer scalar + buyers list
    from miaoqia.domain_intelligence.domain.notice_projection import extract_notice_current
    joint_buyer_fact = {
        "id": "ntc_01W17C100000000000000007",
        "version": 1,
        "notice_type": "tender",
        "rights_tags": ["public:sichuan-ggzy-construction"],
        "title": {"value": "某片区市政基础设施联动采购招标公告"},
        "buyer": {"name_raw": "成都天投健康产业投资有限公司、成都天投地产开发有限公司"},
        "published_at": {"value": "2026-12-01T08:00:00Z"},
        "observed_at": "2026-12-01T08:00:00Z",
        "recorded_at": "2026-12-01T08:00:00Z",
    }
    jmeta = extract_search_metadata_fields(joint_buyer_fact)
    assert jmeta["buyer"] == "成都天投健康产业投资有限公司"
    assert jmeta["buyers"] == ["成都天投健康产业投资有限公司", "成都天投地产开发有限公司"]
    jcur = extract_notice_current(joint_buyer_fact, source_id="sichuan-ggzy-construction")
    assert jcur["buyer_name"] == "成都天投健康产业投资有限公司"


def test_wave17c2_brand_entries_3_tier_attribution_and_caps():
    """Wave 17C-2: brand_entries attributes amounts via item -> bid_result/lot -> equal_split without inflation."""
    from miaoqia.domain_intelligence.domain.notice_projection import extract_search_metadata_fields

    # Tier 1 (item-level): 迈瑞 = 1 * 8,000,000, GE = 2 * 1,000,000 (total 10,000,000)
    tier1_fact = {
        "id": "ntc_01W17C20000000000000000001",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某医院医疗设备采购中标结果公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "award_amount": {"value": "10000000", "currency": "CNY"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "price": {"value": "10000000", "currency": "CNY"},
                "bidder": {"name_raw": "某医疗代理有限公司"},
                "awarded_items": [
                    {
                        "name": {"value": "迈瑞超声诊断仪"},
                        "brand": {"value": "迈瑞"},
                        "quantity": {"value": "1"},
                        "unit_price": {"value": "8000000", "currency": "CNY"},
                    },
                    {
                        "name": {"value": "GE监护仪"},
                        "brand": {"value": "GE"},
                        "quantity": {"value": "2"},
                        "unit_price": {"value": "1000000", "currency": "CNY"},
                    },
                ],
            }],
        }],
    }
    m1 = extract_search_metadata_fields(tier1_fact)
    by_b1 = {e["brand"]: e for e in m1["brand_entries"]}
    assert by_b1["迈瑞"]["attribution_basis"] == "item"
    assert by_b1["迈瑞"]["award_amount_cny"] == 8000000.0
    assert by_b1["迈瑞"]["effective_amount_cny"] == 8000000.0
    assert by_b1["GE"]["award_amount_cny"] == 2000000.0

    # Tier 2 (bid_result/lot-level): no unit_price, two lots/winners with distinct prices & brands
    tier2_fact = {
        "id": "ntc_01W17C20000000000000000002",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某医院影像设备分包采购中标公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "price": {"value": "7000000", "currency": "CNY"},
                    "bidder": {"name_raw": "经销商甲有限公司"},
                    "awarded_items": [{"name": {"value": "3.0T磁共振"}, "brand": {"value": "联影"}}],
                }],
            },
            {
                "lot_key": "2",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "price": {"value": "3000000", "currency": "CNY"},
                    "bidder": {"name_raw": "经销商乙有限公司"},
                    "awarded_items": [{"name": {"value": "螺旋CT"}, "brand": {"value": "西门子"}}],
                }],
            },
        ],
    }
    m2 = extract_search_metadata_fields(tier2_fact)
    by_b2 = {e["brand"]: e for e in m2["brand_entries"]}
    assert by_b2["联影"]["attribution_basis"] == "bid_result"
    assert by_b2["联影"]["award_amount_cny"] == 7000000.0
    assert by_b2["西门子"]["award_amount_cny"] == 3000000.0

    # Tier 1 >1.05x overflow guard falls back cleanly to Tier 3 equal_split
    overflow_fact = {
        "id": "ntc_01W17C20000000000000000003",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某医院迈瑞与飞利浦设备采购中标公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "award_amount": {"value": "1000000", "currency": "CNY"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "某代理有限公司"},
                "awarded_items": [{
                    "name": {"value": "迈瑞彩超"},
                    "brand": {"value": "迈瑞"},
                    "quantity": {"value": "5"},
                    "unit_price": {"value": "800000", "currency": "CNY"},
                }],
            }],
        }],
    }
    m3 = extract_search_metadata_fields(overflow_fact)
    by_b3 = {e["brand"]: e for e in m3["brand_entries"]}
    assert by_b3["迈瑞"]["attribution_basis"] == "equal_split"
    assert by_b3["迈瑞"]["award_amount_cny"] == 500000.0
    assert by_b3["飞利浦"]["award_amount_cny"] == 500000.0

    # Unpriced brand notice still emits brand_entries so nested counts never drop unpriced docs
    unpriced_fact = {
        "id": "ntc_01W17C20000000000000000004",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "华为交换机采购招标公告"},
    }
    m4 = extract_search_metadata_fields(unpriced_fact)
    assert m4["brand_entries"] == [{"brand": "华为", "attribution_basis": "equal_split"}]


def test_wave18a3_brand_entries_single_lot_and_coverage_guards():
    """Wave 18A.3: single-lot notices and <85% partial prices must fall back to equal_split, and full >=85% maps conserve total."""
    from miaoqia.domain_intelligence.domain.notice_projection import extract_search_metadata_fields

    # 1. Single-lot budget_cny with partial lot.items brand + title brands -> equal_split 1/3 each (never 100%/0%/0%)
    single_lot_budget = {
        "id": "ntc_01W18A30000000000000000001",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某医院联影CT与飞利浦DR及迈瑞监护仪采购招标公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "budget": {"value": "30000000", "currency": "CNY"},
        "lots": [{
            "lot_key": "1",
            "budget": {"value": "30000000", "currency": "CNY"},
            "items": [{"name": {"value": "迈瑞监护仪"}, "brand_required": {"value": "迈瑞"}}],
        }],
    }
    m1 = extract_search_metadata_fields(single_lot_budget)
    by_b1 = {e["brand"]: e for e in m1["brand_entries"]}
    assert set(by_b1) == {"联影", "飞利浦", "迈瑞"}
    for b in ("联影", "飞利浦", "迈瑞"):
        assert by_b1[b]["attribution_basis"] == "equal_split"
        assert by_b1[b]["budget_cny"] == 10000000.0

    # 2. Single-lot single-winner award with partial awarded_items -> equal_split 1/2 each
    single_lot_award = {
        "id": "ntc_01W18A30000000000000000002",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某院联影及GE影像设备采购中标公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "award_amount": {"value": "12000000", "currency": "CNY"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "price": {"value": "12000000", "currency": "CNY"},
                "bidder": {"name_raw": "代理商甲有限公司"},
                "awarded_items": [{"name": {"value": "联影CT"}, "brand": {"value": "联影"}}],
            }],
        }],
    }
    m2 = extract_search_metadata_fields(single_lot_award)
    by_b2 = {e["brand"]: e for e in m2["brand_entries"]}
    assert by_b2["联影"]["attribution_basis"] == "equal_split"
    assert by_b2["联影"]["award_amount_cny"] == 6000000.0
    assert by_b2["GE"]["award_amount_cny"] == 6000000.0

    # 3. Tiny accessory unit_price (<85% total) must NOT dump 99% residual onto uncovered brand
    tiny_item_fact = {
        "id": "ntc_01W18A30000000000000000003",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "华为及新华三网络设备采购中标公告"},
        "award_amount": {"value": "10000000", "currency": "CNY"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "集成商有限公司"},
                "awarded_items": [{
                    "name": {"value": "华为光模块"},
                    "brand": {"value": "华为"},
                    "quantity": {"value": "10"},
                    "unit_price": {"value": "500", "currency": "CNY"},
                }],
            }],
        }],
    }
    m3 = extract_search_metadata_fields(tiny_item_fact)
    by_b3 = {e["brand"]: e for e in m3["brand_entries"]}
    assert by_b3["华为"]["attribution_basis"] == "equal_split"
    assert by_b3["华为"]["award_amount_cny"] == 5000000.0
    assert by_b3["新华三"]["award_amount_cny"] == 5000000.0

    # 4. 90% coverage across all covered brands scales proportionally so sum == total (10,000,000)
    scaled_fact = {
        "id": "ntc_01W18A30000000000000000004",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "医疗设备分包中标公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "award_amount": {"value": "10000000", "currency": "CNY"},
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "price": {"value": "6000000", "currency": "CNY"},
                    "bidder": {"name_raw": "经销商A有限公司"},
                    "awarded_items": [{"name": {"value": "联影CT"}, "brand": {"value": "联影"}}],
                }],
            },
            {
                "lot_key": "2",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "price": {"value": "3000000", "currency": "CNY"},
                    "bidder": {"name_raw": "经销商B有限公司"},
                    "awarded_items": [{"name": {"value": "GE彩超"}, "brand": {"value": "GE"}}],
                }],
            },
        ],
    }
    m4 = extract_search_metadata_fields(scaled_fact)
    total_aw = sum(e["award_amount_cny"] for e in m4["brand_entries"])
    assert abs(total_aw - 10000000.0) <= 0.02
    assert m4["brand_entries"][0]["attribution_basis"] == "bid_result"


def test_wave18b_single_source_oem_unmask_and_disqualification_filter():
    """Wave 18B: unmask single_source_supplier, harvest OEM owner_brands_for_org, and filter disqualification text."""
    from miaoqia.domain_intelligence.domain.notice_projection import extract_search_metadata_fields
    from miaoqia.domain_intelligence.domain.views import _lot_brands

    ss_fact = {
        "id": "ntc_01W18B00000000000000000001",
        "version": 1,
        "notice_type": "single_source",
        "title": {"value": "某医院彩超维保单一来源采购"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "single_source_supplier": {"name_raw": "深圳迈瑞生物医疗电子股份有限公司北京分公司"},
        "lots": [{
            "lot_key": "1",
            "requirements": [
                {"kind": "qualification", "text": {"value": "具备医疗器械生产或经营资质"}},
                {"kind": "qualification", "text": {"value": "甲公司未按照招标文件要求提供证明，资格审查不通过"}},
            ],
        }],
    }
    meta = extract_search_metadata_fields(ss_fact)
    assert "迈瑞" in meta["brands"]
    assert meta["requirements"] == ["具备医疗器械生产或经营资质"]
    assert "迈瑞" in _lot_brands(ss_fact["lots"][0], ss_fact, is_medical=True)

    aw_oem = {
        "id": "ntc_01W18B00000000000000000002",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "政务云核心交换机采购中标公告"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "华为技术有限公司"},
            }],
        }],
    }
    aw_meta = extract_search_metadata_fields(aw_oem)
    assert "华为" in aw_meta["brands"]
    assert "华为" in _lot_brands(aw_oem["lots"][0], aw_oem, is_medical=False)

    cand_req = {
        "id": "ntc_01W18B00000000000000000003",
        "version": 1,
        "notice_type": "candidate",
        "title": {"value": "某设备采购中标候选人公示"},
        "lots": [{
            "lot_key": "1",
            "requirements": [{"kind": "qualification", "text": {"value": "具备一级资质"}}],
        }],
    }
    assert "requirements" not in extract_search_metadata_fields(cand_req)


def test_milestone_b2_two_grain_projection_entries_and_failover(plane):
    """Milestone B2 Slice B2.2: Two-Grain projection entries (winner/buyer/brand), tight dedup_roles, and in-memory failover recompute."""
    from miaoqia.domain_intelligence.api.search_projection import DiscoveryDecision
    from miaoqia.domain_intelligence.application.award_lines import backfill_award_lines
    from miaoqia.domain_intelligence.application.search_projection import (
        Projection,
        _build_two_grain_search_entries,
    )

    # 1. Pure builder checks consortium pro-rata, lot budget split, 1/K joint buyer split, brand booleans, and tight dedup_roles.
    tg = _build_two_grain_search_entries(
        [
            {
                "line_id": "awl_01AAAAAAAAAAAAAAAAAAAAAAA1",
                "lot_key_norm": "1",
                "stage": "award",
                "is_project_active": True,
                "is_stage_active": True,
                "is_budget_active": False,
                "buyer_names": ["甲方医院", "乙方卫健局"],
                "buyer_org_ids": ["org_01AAAAAAAAAAAAAAAAAAAAAAA1", "org_01AAAAAAAAAAAAAAAAAAAAAAA2"],
                "winner_name": "牵头建工集团",
                "winner_org_id": "org_01AAAAAAAAAAAAAAAAAAAAAAA3",
                "winner_role": "winner",
                "consortium_size": 2,
                "is_lead": True,
                "budget_cny": 1000000,
                "full_lot_award_cny": 900000,
                "pro_rata_amount_cny": 600000,
                "effective_amount_cny": 600000,
            },
            {
                "line_id": "awl_01AAAAAAAAAAAAAAAAAAAAAAA2",
                "lot_key_norm": "1",
                "stage": "award",
                "is_project_active": True,
                "is_stage_active": True,
                "is_budget_active": True,
                "buyer_names": ["甲方医院", "乙方卫健局"],
                "buyer_org_ids": ["org_01AAAAAAAAAAAAAAAAAAAAAAA1", "org_01AAAAAAAAAAAAAAAAAAAAAAA2"],
                "winner_name": "协同设备公司",
                "winner_org_id": "org_01AAAAAAAAAAAAAAAAAAAAAAA4",
                "winner_role": "consortium_member",
                "consortium_size": 2,
                "is_lead": False,
                "full_lot_award_cny": 900000,
                "pro_rata_amount_cny": 300000,
                "effective_amount_cny": 300000,
            },
        ],
        [
            {
                "brand": "华为",
                "attribution_basis": "item",
                "is_project_active": True,
                "is_stage_active": True,
                "is_budget_active": True,
                "award_amount_cny": 900000,
                "effective_amount_cny": 900000,
            }
        ],
    )
    assert tg["dedup_roles"] == ["budget_active", "cluster_rep", "stage_rep"]
    assert "award_rep" not in tg["dedup_roles"] and "budget_rep" not in tg["dedup_roles"]
    assert tg["buyers"] == ["甲方医院", "乙方卫健局"]
    assert len(tg["winner_entries"]) == 2
    assert tg["winner_entries"][0]["consortium_role"] == "lead"
    assert tg["winner_entries"][0]["budget_cny"] == 500000.0
    assert tg["winner_entries"][1]["consortium_role"] == "member"
    assert tg["winner_entries"][1]["budget_cny"] == 500000.0
    assert abs(sum(e["pro_rata_amount_cny"] for e in tg["winner_entries"]) - 900000.0) <= 0.01
    # 2 activity groups x 2 buyers = 4 buyer_entities rows; across active award rows, each buyer receives 1/2 = 450000.0 total
    assert len(tg["buyer_entities"]) == 4
    active_be = [b for b in tg["buyer_entities"] if b["is_project_active"]]
    assert len(active_be) == 4
    assert sum(b["award_amount_cny"] for b in active_be if b["buyer_name"] == "甲方医院") == 450000.0
    assert sum(b["award_amount_cny"] for b in active_be if b["buyer_name"] == "乙方卫健局") == 450000.0
    assert len(tg["brand_entries"]) == 1 and tg["brand_entries"][0]["is_budget_active"] is True

    # 2. Real-PG Projection + dom_award_lines batch load + in-memory failover recompute on source revoke.
    class _StaticPolicy:
        def __init__(self, approved: frozenset[str]):
            self.approved = approved

        def resolve(self, source_ids: frozenset[str], *, deadline: float) -> DiscoveryDecision:
            return DiscoveryDecision(epoch=1, approved=self.approved & source_ids)

    art_hf = replace(
        corpus_artifact(CORPUS / "official-building-tender-20261026"),
        source_id="hefei-ggzy-engineer",
        source_key="b2-hf-1",
        rights_tags=["public:hefei-ggzy-engineer"],
    )
    art_ah = replace(
        corpus_artifact(CORPUS / "official-building-award-20261026"),
        source_id="anhui-ggzy-construction",
        source_key="b2-ah-1",
        rights_tags=["public:anhui-ggzy-construction"],
    )
    with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
        rh = plane[2].ingest(conn, art_hf).revisions[0]
        ra = plane[2].ingest(conn, art_ah).revisions[0]
    _materialize(plane, plane[3].extractions.revision(rh))
    _materialize(plane, plane[3].extractions.revision(ra))
    with reqctx.use(reqctx.service("test")):
        backfill_award_lines(plane[1], excluded_sources=frozenset())

    events = _facts_events(plane)
    hf_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and e["data"]["rights_tags"] == ["public:hefei-ggzy-engineer"])
    ah_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and e["data"]["rights_tags"] == ["public:anhui-ggzy-construction"])

    hf_fid = hf_ev["data"]["fact_id"]
    ah_fid = ah_ev["data"]["fact_id"]
    both_proj = Projection(plane[1], _StaticPolicy(frozenset({"hefei-ggzy-engineer", "anhui-ggzy-construction"})))
    with reqctx.use(WORKER):
        both_muts = {
            m["ref"]["id"]: m
            for m in both_proj.prepare(ah_ev, deadline=time.monotonic() + 5).mutations
            if m["ref"]["kind"] == "notice"
        }
    ah_mut = both_muts[ah_fid]
    hf_mut_before = both_muts[hf_fid]
    assert set(ah_mut["dedup_roles"]) <= {"cluster_rep", "stage_rep", "budget_active"}
    assert "cluster_rep" in ah_mut["dedup_roles"]
    assert "cluster_rep" not in hf_mut_before["dedup_roles"]

    # Revoke anhui-ggzy-construction -> hefei tender flips to cluster_rep + is_project_active=True in memory!
    hf_only_proj = Projection(plane[1], _StaticPolicy(frozenset({"hefei-ggzy-engineer"})))
    with reqctx.use(WORKER):
        hf_after_muts = {
            m["ref"]["id"]: m
            for m in hf_only_proj.prepare(hf_ev, deadline=time.monotonic() + 5).mutations
            if m["ref"]["kind"] == "notice"
        }
    hf_mut_after = hf_after_muts[hf_fid]
    assert "cluster_rep" in hf_mut_after["dedup_roles"]
    assert any(b.get("is_project_active") for b in hf_mut_after.get("buyer_entities", ()))


def test_b23_pruning_active_amounts_and_stage_dup_failover_parity(plane):
    """B2.3: inactive nested rows are pruned, partial multi-lot emits active_*_cny, and inquiry dup failover matches award_lines 100%."""
    from miaoqia.domain_intelligence.application.award_lines import sync_award_lines_for_notice
    from miaoqia.domain_intelligence.application.search_projection import (
        Projection,
        _build_two_grain_search_entries,
    )
    from miaoqia.domain_intelligence.api.search_projection import DiscoveryDecision

    # 1a) Dead nested row pruning: completely superseded/content-dup notice omits nested arrays & active_*_cny
    dead = _build_two_grain_search_entries(
        [
            {
                "line_id": "awl_01BBBBBBBBBBBBBBBBBBBB01",
                "lot_key_norm": "1",
                "stage": "award",
                "is_project_active": False,
                "is_stage_active": False,
                "is_budget_active": False,
                "buyer_names": ["某医院"],
                "buyer_org_ids": ["org_01BBBBBBBBBBBBBBBBBBBB01"],
                "winner_name": "已失效中标商",
                "winner_org_id": "org_01BBBBBBBBBBBBBBBBBBBB02",
                "winner_role": "winner",
                "pro_rata_amount_cny": 500000,
                "effective_amount_cny": 500000,
                "budget_cny": 600000,
            }
        ],
        [
            {
                "brand": "品牌X",
                "attribution_basis": "item",
                "is_project_active": False,
                "is_stage_active": False,
                "is_budget_active": False,
                "award_amount_cny": 500000,
            }
        ],
    )
    assert dead["dedup_roles"] == []
    assert "winner_entries" not in dead
    assert "buyer_entities" not in dead
    assert "brand_entries" not in dead
    assert "active_award_amount_cny" not in dead
    assert "active_budget_cny" not in dead

    # 1b) Partially superseded multi-lot notice emits active_*_cny over ONLY active lines
    partial = _build_two_grain_search_entries(
        [
            {
                "line_id": "awl_01BBBBBBBBBBBBBBBBBBBB02",
                "lot_key_norm": "1",
                "stage": "award",
                "is_project_active": True,
                "is_stage_active": True,
                "is_budget_active": True,
                "buyer_name": "某中心",
                "buyer_org_id": "org_01BBBBBBBBBBBBBBBBBBBB03",
                "winner_name": "一标段胜出方",
                "winner_org_id": "org_01BBBBBBBBBBBBBBBBBBBB04",
                "winner_role": "winner",
                "pro_rata_amount_cny": 1000000,
                "effective_amount_cny": 1000000,
                "budget_cny": 1200000,
                "max_price_cny": 1150000,
            },
            {
                "line_id": "awl_01BBBBBBBBBBBBBBBBBBBB03",
                "lot_key_norm": "2",
                "stage": "award",
                "is_project_active": False,
                "is_stage_active": False,
                "is_budget_active": False,
                "buyer_name": "某中心",
                "buyer_org_id": "org_01BBBBBBBBBBBBBBBBBBBB03",
                "winner_name": "二标段已被合同替代方",
                "winner_org_id": "org_01BBBBBBBBBBBBBBBBBBBB05",
                "winner_role": "winner",
                "pro_rata_amount_cny": 500000,
                "effective_amount_cny": 500000,
                "budget_cny": 700000,
                "max_price_cny": 650000,
            },
        ],
        [],
    )
    assert partial["active_award_amount_cny"] == 1000000.0
    assert partial["active_effective_amount_cny"] == 1000000.0
    assert partial["active_budget_cny"] == 1200000.0
    assert partial["active_max_price_cny"] == 1150000.0
    assert [w["winner_name"] for w in partial["winner_entries"]] == ["一标段胜出方"]

    # 2) Real-PG parity on inquiry (content_dup) vs tender donor across approved vs revoked donor source
    class _Policy:
        def __init__(self, approved):
            self.approved = approved

        def resolve(self, source_ids, *, deadline):
            return DiscoveryDecision(epoch=1, approved=self.approved & source_ids)

    art_donor = replace(
        corpus_artifact(CORPUS / "official-building-tender-20261026"),
        source_id="hefei-ggzy-engineer",
        source_key="b23-sp-donor",
        rights_tags=["public:hefei-ggzy-engineer"],
    )
    art_inq = replace(
        corpus_artifact(CORPUS / "official-building-tender-20261026"),
        source_id="anhui-ggzy-construction",
        source_key="b23-sp-inq",
        rights_tags=["public:anhui-ggzy-construction"],
    )
    with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
        rd = plane[2].ingest(conn, art_donor).revisions[0]
        ri = plane[2].ingest(conn, art_inq).revisions[0]
    rev_d = plane[3].extractions.revision(rd)
    rev_i = plane[3].extractions.revision(ri)
    inq_facts = list(rev_i.facts)
    inq_facts[0] = {**inq_facts[0], "notice_type": "inquiry"}
    rev_i = replace(rev_i, facts=tuple(inq_facts))
    [fd] = _materialize(plane, rev_d)
    [fi] = _materialize(plane, rev_i)
    from miaoqia.kernel import ids
    pcl_shared = ids.new("pcl")
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        for sql_stmt in (
            "DELETE FROM dom_project_cluster_members WHERE fact_id IN (:f1, :f2)",
            "DELETE FROM dom_project_clusters WHERE cluster_id NOT IN (SELECT DISTINCT cluster_id FROM dom_project_cluster_members)",
            "DELETE FROM dom_award_lines WHERE fact_id IN (:f1, :f2)",
            "DELETE FROM dom_award_brand_lines WHERE fact_id IN (:f1, :f2)",
            "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
            "VALUES (:cid, 'b23-sp-dup', 'works', '34', false, 2, :f1)",
            "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, is_content_dup, confidence) "
            "VALUES (:cid, :f1, 'hefei-ggzy-engineer', 2, 'title', false, 0.9), "
            "(:cid, :f2, 'anhui-ggzy-construction', 2, 'title', true, 0.9)",
        ):
            conn.execute(text(sql_stmt), {"cid": pcl_shared, "f1": fd["id"], "f2": fi["id"]})
        sync_award_lines_for_notice(conn, fd, source_id="hefei-ggzy-engineer", cluster_id=pcl_shared, is_content_dup=False)
        sync_award_lines_for_notice(conn, fi, source_id="anhui-ggzy-construction", cluster_id=pcl_shared, is_content_dup=True)

    events = _facts_events(plane)
    inq_ev = next(e for e in events if e["data"]["fact_id"] == fi["id"])

    both_proj = Projection(plane[1], _Policy(frozenset({"hefei-ggzy-engineer", "anhui-ggzy-construction"})))
    with reqctx.use(WORKER):
        muts_both = {
            m["ref"]["id"]: m
            for m in both_proj.prepare(inq_ev, deadline=time.monotonic() + 5).mutations
            if m["ref"]["kind"] == "notice"
        }
    assert muts_both[fi["id"]]["dedup_roles"] == []
    assert muts_both[fi["id"]].get("is_content_dup") is True
    assert "buyer_entities" not in muts_both[fi["id"]]

    fail_proj = Projection(plane[1], _Policy(frozenset({"anhui-ggzy-construction"})))
    with reqctx.use(WORKER):
        muts_fail = {
            m["ref"]["id"]: m
            for m in fail_proj.prepare(inq_ev, deadline=time.monotonic() + 5).mutations
            if m["ref"]["kind"] == "notice"
        }
    assert sorted(muts_fail[fi["id"]]["dedup_roles"]) == ["budget_active", "cluster_rep", "stage_rep"]
    assert muts_fail[fi["id"]].get("is_content_dup") is False


def test_e2_3_it_subcategory_tags_and_e2_2_eligibility_precision():
    """E2.3 & E2.2: deterministic IT subcategory semantic_tags + Article 22 vs disqualification precision."""
    from miaoqia.domain_intelligence.domain.notice_projection import (
        derive_it_subcategory_tags,
        extract_search_metadata_fields,
        is_disqualification_reason_text,
    )

    # Disqualification precision parity with llm_verified & Go dataplane
    assert is_disqualification_reason_text(
        "在“信用中国”网站查询，无被列入失信被执行人及其他不符合《中华人民共和国政府采购法》第二十二条规定条件的信用记录"
    ) is False
    assert is_disqualification_reason_text("须提供类似业绩合同，未提供者不得分") is False
    assert is_disqualification_reason_text("资格审查不通过，未提供不分包声明") is True  # ntc_01M99TNVH7YCGCMTNPYTKA2YC1

    # IT subcategories
    assert "IT-商用成品软件" in derive_it_subcategory_tags("某单位WPS正版办公软件及达梦数据库采购项目", [], ["it_software"], "goods")
    assert "IT-软件开发" in derive_it_subcategory_tags("某医院AI电子病历软件开发与信创改造项目", [], ["it_software"], "services")
    assert "IT-硬件算力网络" in derive_it_subcategory_tags("某中心GPU服务器及交换机采购项目", [], ["it_software"], "goods")
    assert "IT-系统集成与机房" in derive_it_subcategory_tags("某政务中心机房建设与视频监控系统集成", [], ["security_weak_current"], "works")
    assert "IT-安全与运维" in derive_it_subcategory_tags("某厅网络安全等级保护测评及信息系统运维服务", [], ["it_software"], "services")
    assert derive_it_subcategory_tags("某医院超声诊断仪采购项目", [], ["medical_equipment"], "goods") == []

    meta = extract_search_metadata_fields({
        "id": "ntc_01M89W00000000000000000099",
        "notice_type": "tender",
        "procurement_category": "goods",
        "title": {"value": "某市政务大模型开发与GPU服务器集群及正版软件采购项目"},
        "subject_categories": [{"category": {"code": "it_software"}}],
        "semantic_tags": [{"tag": "接受联合体"}, {"tag": "IT-软件开发"}],
        "lots": [{
            "requirements": [
                {"kind": "credit", "text": {"value": "无被列入失信被执行人及其他不符合《中华人民共和国政府采购法》第二十二条规定条件的信用记录"}},
                {"kind": "qualification", "text": {"value": "资格审查不通过，未提供不分包声明"}},  # ntc_01M99TNVH7YCGCMTNPYTKA2YC1
            ],
        }],
    })
    assert "IT-软件开发" in meta["semantic_tags"]
    assert "IT-硬件算力网络" in meta["semantic_tags"]
    assert "IT-商用成品软件" in meta["semantic_tags"]
    assert "接受联合体" in meta["semantic_tags"]
    assert meta["semantic_tags"].count("IT-软件开发") == 1
    assert meta["requirements"] == [
        "无被列入失信被执行人及其他不符合《中华人民共和国政府采购法》第二十二条规定条件的信用记录",
    ]

    cons_meta = extract_search_metadata_fields({
        "id": "ntc_01M89W00000000000000000098",
        "notice_type": "tender",
        "procurement_category": "goods",
        "title": {"value": "某医院一次性医用耗材及体外诊断试剂采购项目"},
        "subject_categories": [{"category": {"code": "medical_consumables"}}],
        "lots": [{
            "lot_key": "1",
            "items": [{"name": {"value": "检验试剂"}, "brand_required": {"value": "迈瑞医疗"}}],
        }],
    })
    assert cons_meta["categories"] == ["medical_consumables"]
    assert cons_meta["brands"] == ["迈瑞"]


def test_wave20_cluster_sibling_pid_and_reopened_stage_non_clobber_real_pg(plane, pg_factory):
    """Wave 20 B1: search_projection inherits unique pure-public sibling project_id & preserves reopened project stage."""
    import copy
    import dataclasses
    from datetime import datetime, timezone
    from miaoqia.domain_intelligence.application import clusters
    from miaoqia.kernel import ids

    dsns, operator_dsn = pg_factory(), pg_factory()
    db.migrate(dsns["owner"], ACQ_MIGRATIONS)
    reader_name = urlsplit(dsns["app"]).username
    operator_name = urlsplit(operator_dsn["app"]).username
    provision(dsns["owner"], reader_name, operator_name)
    with psycopg.connect(dsns["owner"]) as conn:
        for sid in ("hefei-ggzy-engineer", "anhui-ggzy-construction"):
            conn.execute("INSERT INTO acq_sources(source_id,handler,access) VALUES (%s,'test:Handler','{}') ON CONFLICT DO NOTHING", (sid,))
    reader = Registry(dsns["app"])
    try:
        with reqctx.use(CTX):
            reader.ensure_reader()

        # Part A: buyerless pending notice inherits unique pure-public cluster sibling project_id
        art_t = replace(
            corpus_artifact(CORPUS / "official-building-tender-20261026"),
            source_id="hefei-ggzy-engineer", source_key="w20-sp-1",
            rights_tags=["public:hefei-ggzy-engineer"],
        )
        art_a = replace(
            corpus_artifact(CORPUS / "official-building-award-20261026"),
            source_id="anhui-ggzy-construction", source_key="w20-sp-2",
            rights_tags=["public:anhui-ggzy-construction"],
        )
        with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
            rt = plane[2].ingest(conn, art_t).revisions[0]
            ra = plane[2].ingest(conn, art_a).revisions[0]
        rev_t = plane[3].extractions.revision(rt)
        rev_a_part = plane[3].extractions.revision(ra)
        ra_title = ((rev_a_part.facts[0].get("title") or {}).get("value") or "").strip()
        f_t_pending = copy.deepcopy(list(rev_t.facts))
        t_prov = copy.deepcopy(f_t_pending[0]["title"]["prov"])
        f_t_pending[0]["notice_type"] = "amendment"
        f_t_pending[0].pop("buyer", None)
        f_t_pending[0].pop("project_code", None)
        f_t_pending[0].pop("notice_code", None)
        f_t_pending[0]["title"] = {"value": "更正公告", "prov": t_prov}
        f_t_pending[0]["amendment"] = {
            "amends_notice_ids": [],
            "changes": [],
            "original_reference": {"value": ra_title, "prov": t_prov},
        }
        rev_t_pending = dataclasses.replace(rev_t, facts=tuple(f_t_pending))
        _materialize(plane, rev_t_pending)
        _materialize(plane, rev_a_part)

        import types
        from miaoqia.domain_intelligence.application import backfill

        ext_reader = types.SimpleNamespace(
            revision=lambda ref: rev_t_pending if ref == rev_t_pending.id else plane[3].extractions.revision(ref)
        )
        with reqctx.use(reqctx.service("domain-intelligence")):
            clusters.backfill_clusters(plane[1], batch_size=50)

        events = _facts_events(plane)
        hf_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:hefei-ggzy-engineer" in e["data"]["rights_tags"])
        ah_ev = next(e for e in events if e["data"]["fact_id"].startswith("ntc_") and "public:anhui-ggzy-construction" in e["data"]["rights_tags"])
        hf_id, ah_id = hf_ev["data"]["fact_id"], ah_ev["data"]["fact_id"]
        with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
            ah_pid = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :f"), {"f": ah_id}).scalar_one()
        handle = route(owner(plane[1], RegistryDiscoveryPolicy(reader, ["hefei-ggzy-engineer", "anhui-ggzy-construction"])))
        # Without a confirmed PG link, search_projection must NOT fabricate a phantom cluster sibling project_id.
        mut_before = next(m for m in _mutations(handle, hf_ev) if m["ref"]["id"] == hf_id)
        assert mut_before.get("project_id") is None

        # Once PG relinking confirms the cluster sibling into the project, both PG and OS emit ah_pid.
        with reqctx.use(reqctx.service("domain-intelligence")):
            backfill.relink_pending_notices(plane[1], ext_reader, batch_size=50, force_recheck=True)
        with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
            hf_pid = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :f"), {"f": hf_id}).scalar_one()
        assert hf_pid == ah_pid
        mut_h = next(m for m in _mutations(handle, hf_ev) if m["ref"]["id"] == hf_id)
        assert mut_h.get("project_id") == ah_pid

        # Part B: legitimately reopened project (award Oct 05 + re-tender 二次招标 Nov 01) keeps project_stage='announced'
        rev_a = plane[3].extractions.revision(ra)
        prov = copy.deepcopy(rev_a.facts[0]["title"]["prov"])
        f_aw2 = copy.deepcopy(rev_a.facts[0])
        f_aw2["project_code"] = {"value": "W20-REOPEN-001", "prov": prov}
        f_aw2["buyer"] = {"name_raw": "合肥市某三甲医院", "prov": prov}
        f_aw2["title"] = {"value": "合肥市某三甲医院CT采购中标公告", "prov": prov}
        f_aw2["published_at"] = {"value": "2026-10-05T08:00:00Z", "precision": "second", "prov": prov}
        rev_aw2 = dataclasses.replace(rev_a, id=ids.new("exr"), source_key="w20-reopen-aw", facts=(f_aw2,))
        _materialize(plane, rev_aw2)

        f_re = copy.deepcopy(rev_t.facts[0])
        f_re["project_code"] = {"value": "W20-REOPEN-001", "prov": prov}
        f_re["buyer"] = {"name_raw": "合肥市某三甲医院", "prov": prov}
        f_re["title"] = {"value": "合肥市某三甲医院CT采购二次招标公告", "prov": prov}
        f_re["published_at"] = {"value": "2026-11-01T08:00:00Z", "precision": "second", "prov": prov}
        rev_re = dataclasses.replace(rev_t, id=ids.new("exr"), source_id="anhui-ggzy-construction", rights_tags=("public:anhui-ggzy-construction",), source_key="w20-reopen-tender", observed_at=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc), facts=(f_re,))
        (re_ntc,) = _materialize(plane, rev_re)

        events2 = _facts_events(plane)
        re_ev = next(e for e in events2 if e["data"]["fact_id"] == re_ntc["id"])
        mut_re = next(m for m in _mutations(handle, re_ev) if m["ref"]["id"] == re_ntc["id"])
        assert mut_re["project_stage"] == "announced"
    finally:
        reader.close()


def test_m21_sme_unreserved_negation_and_catalog_code_mapping():
    """M2.1: 未预留 marks sme_reserved=False and gov-procurement-catalog A0232 maps to goods + medical_equipment."""
    from miaoqia.domain_intelligence.domain.notice_projection import extract_notice_current, extract_search_metadata_fields

    fact = {
        "id": "ntc_" + "9" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某市医院彩超采购项目招标公告"},
        "observed_at": "2026-12-10T08:00:00Z",
        "recorded_at": "2026-12-10T08:00:00Z",
        "lots": [{
            "lot_key": "1",
            "conditions": {"sme_policy": {"value": "本项目未预留份额专门面向中小企业采购"}},
            "items": [{
                "name": {"value": "便携式彩超"},
                "categories": [{"scheme": "gov-procurement-catalog", "code": "A023201"}],
            }],
        }],
    }
    meta = extract_search_metadata_fields(fact)
    cur = extract_notice_current(fact, source_id="anhui-ggzy")
    assert meta["sme_reserved"] is False
    assert "sme_policies" not in meta
    assert meta["procurement_category"] == cur["procurement_category"] == "goods"
    assert "medical_equipment" in meta["categories"]
    assert "medical_equipment" in cur["categories"]


def test_e_parity_non_target_lot_amount_never_inflates_single_target_brand():
    """Fujian CT: lot 1 (安科 4111.8万, non-target) + lot 3 (GE 1.614亿) -> GE gets 161,400,000, not 202,518,000."""
    from miaoqia.domain_intelligence.domain.notice_projection import extract_search_metadata_fields

    fact = {
        "id": "ntc_" + "8" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "福建省医疗设备集采中标结果公告"},
        "subject_categories": [{"category": {"code": "medical_equipment"}}],
        "award_amount": {"value": "202518000", "currency": "CNY"},
        "lots": [
            {
                "lot_key": "1",
                "name": {"value": "合同包1 16排CT（安科）"},
                "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "price": {"value": "41118000", "currency": "CNY"},
                    "bidder": {"name_raw": "深圳安科高技术股份有限公司"},
                }],
            },
            {
                "lot_key": "3",
                "name": {"value": "合同包3 超高端CT"},
                "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "price": {"value": "161400000", "currency": "CNY"},
                    "bidder": {"name_raw": "福建国药器械有限公司"},
                    "awarded_items": [{"name": {"value": "CT机"}, "brand": {"value": "GE"}}],
                }],
            },
        ],
    }
    meta = extract_search_metadata_fields(fact)
    assert len(meta["brand_entries"]) == 1
    ge_ent = meta["brand_entries"][0]
    assert ge_ent["brand"] == "GE"
    assert ge_ent["attribution_basis"] == "bid_result"
    assert ge_ent["award_amount_cny"] == 161400000.0
    assert ge_ent["effective_amount_cny"] == 161400000.0


def test_batch_f5_unit_rate_sum_rejection_and_emall_method_parity():
    from miaoqia.domain_intelligence.domain.notice_projection import (
        _cny_decimal,
        extract_search_metadata_fields,
    )

    assert _cny_decimal({"value": "20720", "currency": "CNY", "raw": "投标单价合计报价：20720（元）"}) is None
    assert _cny_decimal({"value": "20720", "currency": "CNY", "raw": "单价合计：20720元"}) is None
    assert float(_cny_decimal({"value": "50000", "currency": "CNY", "raw": "单价：100元/项 合计：50000元"})) == 50000.0

    fact = {
        "id": "ntc_" + "9" * 26,
        "version": 1,
        "notice_type": "tender",
        "method": "comparison",
        "title": {"value": "某机关网上超市办公设备直购项目"},
        "lots": [],
    }
    meta = extract_search_metadata_fields(fact)
    assert meta["method"] == "e_mall"


def test_m41_live_current_priority_over_retracted_and_orphan_outbox(plane, export):
    """M4.1 (5C): projection prefers live cur.project_id over retracted pp_* links, and retract_orphan_projects emits outbox refresh."""
    from sqlalchemy import text
    from miaoqia.domain_intelligence.application import backfill
    from miaoqia.kernel import ids, reqctx

    handle, _, _ = export
    rev_t = _ingest(plane, "tender", [f"public:{SOURCE}"])
    f_t = deepcopy(list(rev_t.facts))
    prov = deepcopy(f_t[0]["title"]["prov"])
    f_t[0]["project_code"] = {"value": "M41-PROJ-5C-001", "prov": prov}
    rev_t2 = replace(rev_t, id=ids.new("exr"), source_key="m41-5c-live", facts=tuple(f_t))
    _materialize(plane, rev_t2)

    events = _facts_events(plane)
    ev_ntc = next(e for e in reversed(events) if e["data"]["object_type"] == "tendering.notice")
    live_pp = next(e for e in reversed(events) if e["data"]["object_type"] == "tendering.procurement_project")["subject"]
    ntc_id = ev_ntc["subject"]

    # Seed a stale retracted pp_* in dom_notice_link_resolutions while dom_proc_notices_current holds live_pp.
    stale_pp = ids.new("pp")
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        conn.execute(
            text("""
                INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                VALUES (:pid, 'INF-PROC', 'tendering.procurement_project', :sid, 'm41-stale-pp', 0, 1)
            """),
            {"pid": stale_pp, "sid": SOURCE},
        )
        conn.execute(
            text("""
                INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at)
                VALUES (:pid, 1, '{"id":"pp_dummy","stage":"announced","notice_ids":[],"buyer":{"name_raw":"X"},"title":{"value":"Y"}}'::jsonb, 'sha256:' || repeat('e', 64), '1.5.0', :snp, :rev, '["/id"]'::jsonb, CAST(:rtags AS jsonb), now(), now())
            """),
            {"pid": stale_pp, "snp": rev_t2.snapshot_ref, "rev": rev_t2.id, "rtags": f'["public:{SOURCE}"]'},
        )
        conn.execute(
            text("""
                INSERT INTO dom_fact_retractions(fact_id, fact_version, snapshot_ref, revision_ref, reason_code, retracted_at)
                VALUES (:pid, 1, :snp, :rev, 'project_consolidated', now())
            """),
            {"pid": stale_pp, "snp": rev_t2.snapshot_ref, "rev": rev_t2.id},
        )
        conn.execute(
            text("""
                INSERT INTO dom_notice_link_resolutions(notice_id, notice_version, rule_version, project_id, status, reason)
                VALUES (:nid, 1, 'procurement-project@9.9.9', :spid, 'confirmed', '{}'::jsonb)
            """),
            {"nid": ntc_id, "spid": stale_pp},
        )

    muts = _mutations(handle, ev_ntc)
    assert muts and muts[0]["project_id"] == live_pp

    # Seed an orphan non-retracted project still referenced by dom_project_dependencies -> retract_orphan_projects must emit outbox refresh for ntc_id
    orphan_pp = ids.new("pp")
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        before_outbox = conn.execute(
            text("SELECT count(*) FROM kernel_outbox WHERE envelope->>'type' = 'domain.fact.upserted.v1' AND envelope->'data'->>'fact_id' = :nid"),
            {"nid": ntc_id},
        ).scalar_one()
        conn.execute(
            text("""
                INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                VALUES (:pid, 'INF-PROC', 'tendering.procurement_project', :sid, 'm41-orphan-pp', 0, 1)
            """),
            {"pid": orphan_pp, "sid": SOURCE},
        )
        conn.execute(
            text("""
                INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at)
                VALUES (:pid, 1, CAST(:content AS jsonb), 'sha256:' || repeat('f', 64), '1.5.0', :snp, :rev, '["/id"]'::jsonb, CAST(:rtags AS jsonb), now(), now())
            """),
            {
                "pid": orphan_pp,
                "content": f'{{"id":"{orphan_pp}","version":1,"info_domain":"INF-PROC","object_type":"tendering.procurement_project","snapshot_ref":"{rev_t2.snapshot_ref}","revision_ref":"{rev_t2.id}","rights_tags":["public:{SOURCE}"],"classification":"public","observed_at":"2026-12-01T00:00:00Z","recorded_at":"2026-12-01T00:00:00Z","stage":"announced","notice_ids":[],"buyer":{{"name_raw":"X"}},"title":{{"value":"Y"}}}}',
                "snp": rev_t2.snapshot_ref,
                "rev": rev_t2.id,
                "rtags": f'["public:{SOURCE}"]',
            },
        )
        conn.execute(
            text("""
                INSERT INTO dom_project_dependencies(project_id, project_version, notice_id, notice_version)
                VALUES (:pid, 1, :nid, 1)
            """),
            {"pid": orphan_pp, "nid": ntc_id},
        )

    with reqctx.use(reqctx.service("domain-intelligence")):
        ret_res = backfill.retract_orphan_projects(plane[1], batch_size=50)
    assert ret_res["retracted"] >= 1
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        after_outbox = conn.execute(
            text("SELECT count(*) FROM kernel_outbox WHERE envelope->>'type' = 'domain.fact.upserted.v1' AND envelope->'data'->>'fact_id' = :nid"),
            {"nid": ntc_id},
        ).scalar_one()
    assert after_outbox > before_outbox


def test_r30_derive_trading_system_fallbacks():
    """R30 E8/F: deterministic Canon trading_system derivation (zero-fabrication)."""
    from miaoqia.domain_intelligence.domain.notice_projection import derive_trading_system

    assert derive_trading_system({"trading_system": "soe_procurement"}, source_id="zhejiang-government-procurement") == "soe_procurement"
    assert derive_trading_system({}, source_id="zhejiang-government-procurement") == "government_procurement"
    assert derive_trading_system({}, source_id="sichuan-ggzy-construction") == "construction_bidding"
    assert derive_trading_system({}, source_id="china-tower-cg") == "soe_procurement"
    assert derive_trading_system({"procurement_category": "works"}, source_id="national-public-resources") == "construction_bidding"
    # Zero-fabrication: bare goods/services on national-public-resources or unlisted bank portals stay None.
    assert derive_trading_system({"procurement_category": "goods"}, source_id="national-public-resources") is None
    assert derive_trading_system({"procurement_category": "goods"}, source_id="some-commercial-bank-portal") is None
    # Precedence: GP cues beat construction cues when a notice is a GP competitive consultation for works.
    assert derive_trading_system(
        {"title": {"value": "某项目工程施工总承包政府采购竞争性磋商公告"}},
        source_id="national-public-resources",
    ) == "government_procurement"
    assert derive_trading_system(
        {"project_code": {"value": "GXZC2026-G1-010001-JYZX"}},
        source_id="guangxi-ggzy",
    ) == "government_procurement"
    assert derive_trading_system(
        {"title": {"value": "某医院信息化服务竞争性磋商公告"}},
        source_id="guangxi-ggzy",
    ) == "government_procurement"
    assert derive_trading_system(
        {"title": {"value": "某高速路段施工总承包招标公告"}},
        source_id="national-public-resources",
    ) == "construction_bidding"


def test_project_links_and_search_projection_share_candidate_effective_amount_ssot():
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.domain_intelligence.domain.notice_projection import derive_project_effective_amount_cny

    # 1. Empty-amount candidate_published project with tender (max_price=897390000) + candidate (cr1=870826500)
    pp_max = {
        "id": "pp_01M9G47131PCV9K6E2WC5AZ6QJ",
        "stage": "candidate_published",
        "notice_ids": ["ntc_tender", "ntc_cand"],
        "notice_refs": [{"id": "ntc_tender", "version": 1}, {"id": "ntc_cand", "version": 1}],
    }
    m_tender = {
        "notice_type": "tender",
        "max_price": {"value": "897390000", "currency": "CNY"},
    }
    m_cand_1 = {
        "notice_type": "candidate",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {"stage": "candidate", "rank": 1, "price_kind": "total", "price": {"value": "870826500", "currency": "CNY"}},
                ],
            }
        ],
    }
    assert derive_project_effective_amount_cny(pp_max, [m_tender, m_cand_1]) == 897390000.0
    links_max = Queries._finalize_project_links(
        {"ntc_cand": ("pp_01M9G47131PCV9K6E2WC5AZ6QJ", pp_max)},
        {("ntc_tender", 1): m_tender, ("ntc_cand", 1): m_cand_1},
    )
    assert links_max["ntc_cand"]["project_effective_amount_cny"] == 897390000.0

    # 2. Budget-present candidate_published project prefers budget over candidate_rank1_amount_cny
    pp_bgt = {
        "id": "pp_01M91CBRVM8J33HGBFNHZ21HE5",
        "stage": "candidate_published",
        "budget": {"value": "6548294.85", "currency": "CNY"},
        "notice_ids": ["ntc_cand_bgt"],
        "notice_refs": [{"id": "ntc_cand_bgt", "version": 1}],
    }
    m_cand_2 = {
        "notice_type": "candidate",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {"stage": "candidate", "rank": 1, "price_kind": "total", "price": {"value": "5821859.72", "currency": "CNY"}},
                ],
            }
        ],
    }
    assert derive_project_effective_amount_cny(pp_bgt, [m_cand_2]) == 6548294.85
    links_bgt = Queries._finalize_project_links(
        {"ntc_cand_bgt": ("pp_01M91CBRVM8J33HGBFNHZ21HE5", pp_bgt)},
        {("ntc_cand_bgt", 1): m_cand_2},
    )
    assert links_bgt["ntc_cand_bgt"]["project_effective_amount_cny"] == 6548294.85

    # 3. Empty-amount candidate_published project with only candidate uses candidate_rank1_amount_cny
    pp_only = {
        "id": "pp_01ONLYCAND0000000000000000",
        "stage": "candidate_published",
        "notice_ids": ["ntc_only_cand"],
        "notice_refs": [{"id": "ntc_only_cand", "version": 1}],
    }
    assert derive_project_effective_amount_cny(pp_only, [m_cand_2]) == 5821859.72
    links_only = Queries._finalize_project_links(
        {"ntc_only_cand": ("pp_01ONLYCAND0000000000000000", pp_only)},
        {("ntc_only_cand", 1): m_cand_2},
    )
    assert links_only["ntc_only_cand"]["project_effective_amount_cny"] == 5821859.72

    # 4. pp with lots[0].max_price (pp_01M9FY5N81WQB5G6XAR4N95EQ1 shape) prefers pp lot amount over last member
    from miaoqia.domain_intelligence.domain.notice_projection import (
        extract_fact_amounts_cny,
        extract_search_metadata_fields,
    )

    pp_lot_max = {
        "id": "pp_01M9FY5N81WQB5G6XAR4N95EQ1",
        "stage": "candidate_published",
        "lots": [
            {
                "lot_key": "1",
                "status": "candidate_published",
                "max_price": {"value": "68980000", "currency": "CNY"},
            }
        ],
        "notice_ids": ["ntc_last"],
        "notice_refs": [{"id": "ntc_last", "version": 1}],
    }
    m_last = {
        "notice_type": "candidate",
        "max_price": {"value": "67000000", "currency": "CNY"},
    }
    assert derive_project_effective_amount_cny(pp_lot_max, [m_last]) == 68980000.0
    links_lot_max = Queries._finalize_project_links(
        {"ntc_last": ("pp_01M9FY5N81WQB5G6XAR4N95EQ1", pp_lot_max)},
        {("ntc_last", 1): m_last},
    )
    assert links_lot_max["ntc_last"]["project_effective_amount_cny"] == 68980000.0
    # Parity check between lightweight extract_fact_amounts_cny and full extract_search_metadata_fields
    for sample in (pp_lot_max, pp_bgt, m_tender, m_cand_1):
        full_meta = extract_search_metadata_fields(sample)
        lite = extract_fact_amounts_cny(sample)
        for ak in ("budget_cny", "max_price_cny", "award_amount_cny", "candidate_rank1_amount_cny", "effective_amount_cny"):
            assert lite.get(ak) == full_meta.get(ak), f"{ak} mismatch: {lite} vs {full_meta}"


def test_extract_search_metadata_fields_752_bidders_fast_and_masks_buyer():
    from miaoqia.domain_intelligence.domain.notice_projection import (
        _collect_brand_mask_orgs,
        extract_search_metadata_fields,
    )

    bid_results = [
        {
            "stage": "candidate",
            "rank": i + 1,
            "is_winner": False,
            "bidder": {"name_raw": f"第{i}测试工程建设集团有限公司"},
        }
        for i in range(752)
    ]
    fact = {
        "notice_type": "candidate",
        "title": {"value": "某人民医院医共体建设项目（迈瑞）中标候选人公示"},
        "buyer": {"name_raw": "某市安防工程建设集团有限公司"},
        "lots": [{"lot_key": "1", "bid_results": bid_results}],
    }
    t0 = time.monotonic()
    meta = extract_search_metadata_fields(fact)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5, f"Expected <0.5s for 752 candidate bidders, got {elapsed:.3f}s"
    assert isinstance(meta, dict)
    # Verify brand-mask haystack preserves unconditional buyer masking even with >30 candidates
    masked = _collect_brand_mask_orgs(fact, haystack=fact["title"]["value"])
    assert "某市安防工程建设集团有限公司" in masked



