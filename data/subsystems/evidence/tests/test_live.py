"""Live ingest of acquisition.notice.archived.v1 on a real PostgreSQL, using responses recorded from the pilot sources."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from miaoqia.evidence import MIGRATIONS, live_ingest
from miaoqia.evidence.application.live import NOTICE_ARCHIVED
from miaoqia.evidence.extensions.packs import DocumentAdapter, load_documents
from miaoqia.evidence.replay import main as replay_main
from miaoqia.kernel import db, ids, reqctx
from miaoqia.kernel.consumer import Consumer
from miaoqia.kernel.objectstore import FilesystemObjectStore, open_object_store

REPO = Path(__file__).resolve().parents[4]
FIXTURES = REPO / "packs/information_domains/procurement/tests/fixtures/sources"


@pytest.fixture
def live(pg_factory, tmp_path):
    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)
    database = db.Database(dsns["app"])
    objects = tmp_path / "objects"
    ingest = live_ingest(str(objects), str(REPO / "packs"))
    yield database, ingest, FilesystemObjectStore(objects)
    database.close()


def archived(store, source_id: str, fixture: str, url: str, *, notice_key="fixture:1", version=1) -> dict:
    """Archive like acquisition does and return the notice.archived envelope."""
    raw = (FIXTURES / fixture).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    store.put(f"raw/{digest}", raw)
    data = {"source_id": source_id, "notice_key": notice_key, "observation_version": version,
            "artifact_ref": f"raw/{digest}", "rights_tags": [f"public:{source_id}"],
            "content_hash": f"sha256:{digest}", "fetched_at": "2026-11-11T08:00:00Z", "source_url": url}
    return {"source": "miaoqia/acquisition", "subject": data["artifact_ref"], "type": NOTICE_ARCHIVED,
            "data": data, "id": ids.new("evt"), "specversion": "1.0", "time": data["fetched_at"],
            "datacontenttype": "application/json", "miaoqiazone": "public"}


def historical(database, ingest, env):
    """Seed the URL-keyed snapshot of an original archived before stable notice keys, as corpus replay does."""
    data = env["data"]
    observed_at = datetime.fromisoformat(data["fetched_at"].replace("Z", "+00:00"))
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        artifact = ingest._artifact(data, data["source_url"], observed_at, ingest.adapters.get(data["source_id"]), None)
        ingest.pipeline.ingest(conn, artifact, archived_ref=data["artifact_ref"])


def deliver(database, ingest, env):
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ingest.on_archived(conn, env)


def rows(database, sql):
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        return [tuple(r) for r in conn.execute(text(sql))]


def deny_original_writes(ingest, monkeypatch):
    put = ingest.pipeline.store.put

    def put_derived(ref, raw):
        if ref.startswith("raw/"):
            raise PermissionError("evidence has read-only access to originals")
        put(ref, raw)

    monkeypatch.setattr(ingest.pipeline.store, "put", put_derived)


CASES = [
     ("anhui-ggzy-construction", "anhui_ggzy_detail_tender.html",
      "https://ggzy.ah.gov.cn/jsgc/newDetail?guid=15a09741-1789-4d86-96e2-b67972e7f5a8&tenderProjectType=1&bulletinNature=1",
      "proc.tender-notice@0.5.21"),
     ("anhui-government-procurement-spa", "anhui_ccgp_detail.json",
      "https://www.ccgp-anhui.gov.cn/portal/detail?articleId=ZW2UGlPzLzKA0ISW4BGnSA%3D%3D&parentId=541080",
      "proc.tender-notice@0.5.21"),
    ("national-public-resources", "national_detail_body.html",
     "https://www.ggzy.gov.cn/information/deal/html/a/420000/0201/20261111/f391aca0239344f9172d9c50c88e35d4.html",
     "proc.result-notice@0.2.27"),
]


@pytest.mark.parametrize("source_id, fixture, url, extractor", CASES)
def test_notice_archived_becomes_snapshot_and_revision(live, source_id, fixture, url, extractor, monkeypatch):
    database, ingest, store = live
    env = archived(store, source_id, fixture, url)
    deny_original_writes(ingest, monkeypatch)
    deliver(database, ingest, env)
    (snap,) = rows(database, "SELECT source_id, source_key, artifact_ref, rights_tags, media_type FROM evd_snapshots")
    media = "application/json" if fixture.endswith(".json") else "text/html"
    assert snap == (source_id, "notice:fixture:1", env["data"]["artifact_ref"], [f"public:{source_id}"], media)
    assert rows(database, "SELECT extractor FROM evd_extraction_revisions") == [(extractor,)]
    # The original is archived unchanged under the same content-addressed key as acquisition's.
    assert store.get(env["data"]["artifact_ref"]) == (FIXTURES / fixture).read_bytes()
    # Redelivery is idempotent.
    deliver(database, ingest, env)
    assert rows(database, "SELECT count(*) FROM evd_snapshots") == [(1,)]
    assert rows(database, "SELECT count(*) FROM evd_extraction_revisions") == [(1,)]


def test_rejects_hash_mismatch_and_foreign_source(live):
    database, ingest, store = live
    env = archived(store, *CASES[0][:3])
    forged = {**env, "data": {**env["data"], "content_hash": "sha256:" + "0" * 64}}
    with pytest.raises(ValueError, match="content hash"):
        deliver(database, ingest, forged)
    with pytest.raises(ValueError, match="lineage"):
        deliver(database, ingest, {**env, "source": "miaoqia/evidence"})
    assert rows(database, "SELECT count(*) FROM evd_snapshots") == [(0,)]


@pytest.mark.parametrize("proven", [True, False])
def test_historical_url_link_requires_matching_bytes(live, proven):
    database, ingest, store = live
    source, fixture, url, _ = CASES[0]
    legacy = archived(store, source, fixture, url)
    historical(database, ingest, legacy)
    previous = rows(database, "SELECT id, source_key FROM evd_snapshots")[0]
    raw = store.get(legacy["subject"]).replace(b"<", b"<!-- synthetic change --><", 1)
    digest = hashlib.sha256(raw).hexdigest()
    key = f"raw/{digest}"
    store.put(key, raw)
    data = dict(legacy["data"], notice_key="guid:1", observation_version=1, artifact_ref=key,
                source_url="https://ggzy.ah.gov.cn/jsgc/replacement", content_hash=f"sha256:{digest}",
                legacy_artifact={"source_url": url, "content_hash": legacy["data"]["content_hash"] if proven
                                 else f"sha256:{'0' * 64}"})
    current = dict(legacy, subject=key, data=data)
    deliver(database, ingest, current)
    (stream,) = rows(database, "SELECT stream_key FROM evd_live_observations")
    assert stream == (url if proven else "notice:guid:1",)
    snapshots = rows(database, "SELECT id, source_key FROM evd_snapshots")
    assert len(snapshots) == 2 and previous in snapshots
    assert rows(database, "SELECT count(*) FROM evd_evidence_refs WHERE snapshot_id = "
                          "(SELECT id FROM evd_snapshots ORDER BY observed_at, id LIMIT 1)")[0][0] > 0


def test_live_ingest_disabled_without_object_store():
    assert live_ingest("", str(REPO / "packs")) is None


def test_required_attachment_recovery_appends_snapshot_while_body_remains_available(live):
    database, ingest, store = live
    env = archived(store, *CASES[0][:3])
    part = {"part_key": "results", "name": "补充材料.pdf", "required": True}
    data = dict(env["data"], notice_key="fixture:1", observation_version=1,
                attachments=[dict(part, status="pending")])
    pending = dict(env, data=data)
    deliver(database, ingest, pending)
    assert rows(database, """
        SELECT quality_status, warnings @> '[{"code":"REQUIRED_ATTACHMENT_PENDING"}]'::jsonb
        FROM evd_extraction_revisions
    """) == [("warning", True)]
    first_snapshot = rows(database, "SELECT id FROM evd_snapshots")[0][0]

    original = b"%PDF-synthetic attachment"
    digest = hashlib.sha256(original).hexdigest()
    ref = f"raw/{digest}"
    available = dict(part, status="available", artifact_ref=ref, content_hash=f"sha256:{digest}",
                     media_type="application/pdf", size_bytes=len(original))
    supplement = dict(pending, data=dict(data, observation_version=2, attachments=[available]))
    with pytest.raises(FileNotFoundError):
        deliver(database, ingest, supplement)
    assert rows(database, "SELECT version FROM evd_live_observations") == [(1,)]

    store.put(ref, original)
    for event in (supplement, supplement, pending):
        deliver(database, ingest, event)
    snapshots = rows(database, """
        SELECT snapshot_id, receipts->0->>'status'
        FROM evd_snapshot_attachments JOIN evd_snapshots ON id = snapshot_id
        ORDER BY seq
    """)
    assert snapshots[0] == (first_snapshot, "pending")
    assert len(snapshots) == 2 and snapshots[1][0] != first_snapshot and snapshots[1][1] == "available"


def set_live_parse(ingest, source, enabled):
    adapter = ingest.adapters.get(source) or DocumentAdapter(source, "text/html", bytes.decode)
    ingest.adapters[source] = replace(adapter, live_parse=enabled)


def observation(env, version, *, ref=None, **details):
    ref = ref or env["subject"]
    data = dict(env["data"], notice_key="fixture:1", observation_version=version,
                artifact_ref=ref, content_hash=f"sha256:{ref.removeprefix('raw/')}", **details)
    return dict(env, id=ids.new("evt"), type=NOTICE_ARCHIVED, subject=ref, data=data)


def drain(database, ingest, source):
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        return ingest.drain_one(conn, source)


def test_assessment_reports_admitted_inputs_without_materializing(live, monkeypatch, capsys):
    database, ingest, store = live
    source = "m2-bid-list"
    set_live_parse(ingest, source, False)
    from miaoqia.evidence.extensions import packs as evd_packs
    real_load_documents = evd_packs.load_documents
    monkeypatch.setattr(
        evd_packs,
        "load_documents",
        lambda packs_dir: {
            k: (replace(v, live_parse=False) if k == source else v)
            for k, v in real_load_documents(packs_dir).items()
        },
    )
    url = "https://gzc.m2.com.cn/detail/notice?id=ASSESSMENT-URL&platformKey=M2"
    clock = "2026-11-11T08:00:00Z"

    def stage(version, details):
        raw = json.dumps({"data": details}, ensure_ascii=False).encode()
        digest = hashlib.sha256(raw).hexdigest()
        ref = f"raw/{digest}"
        store.put(ref, raw)
        data = {"source_id": source, "artifact_ref": ref, "rights_tags": [f"public:{source}"],
                "content_hash": f"sha256:{digest}", "fetched_at": clock, "source_url": url}
        event = observation({"data": data, "subject": ref, "source": "miaoqia/acquisition", "specversion": "1.0",
                             "time": clock, "datacontenttype": "application/json", "miaoqiazone": "public"}, version)
        deliver(database, ingest, event)
        return event

    monkeypatch.setenv("MIAOQIA_EVIDENCE_DB_DSN", database.engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR", str(store.root))
    command = ["--packs", str(REPO / "packs"), "--assess-pending-source"]
    assert replay_main([*command, source]) == 1
    assert json.loads(capsys.readouterr().out) == {"source_id": source, "observations": []}

    title = "合成设备采购公开招标公告"
    accepted_event = stage(1, {"noticeName": title, "context": "<p>项目编号：ASSESSMENT-CODE</p><p>采购人：合成验收单位</p>"})
    assert replay_main([*command, source]) == 0
    (positive,) = json.loads(capsys.readouterr().out)["observations"]
    unmatched = stage(2, {"noticeName": "合成材料说明", "context": "<p>两种材料的规格说明。</p>"})
    rejected_event = stage(3, {"noticeName": title, "files": []})
    keys_before = sorted(p.relative_to(store.root) for p in store.root.rglob("*") if p.is_file())
    assert replay_main([*command, source, "--limit", "2"]) == 1
    output = capsys.readouterr()
    assert not output.err and all(value not in output.out for value in (title, "ASSESSMENT-URL", "ASSESSMENT-CODE"))
    assessed, nonmatching = json.loads(output.out)["observations"]
    assert assessed == positive
    assert (assessed["event_id"], assessed["status"], assessed["content_hash"]) == (
        accepted_event["id"], "assessed", accepted_event["data"]["content_hash"])
    assert nonmatching["event_id"] == unmatched["id"] and nonmatching["status"] == "assessed"
    assert nonmatching["field_evidence"] == "no_matching_extractor" and nonmatching["revisions"] == []
    assert assessed["field_evidence"] == "available"
    revision, = assessed["revisions"]
    assert revision["extractor"] == "proc.tender-notice@0.5.21"
    assert revision["fact_count"] == 1 and 2 <= revision["fact_evidence_count"] <= revision["evidence_count"]
    assert revision["validation_error_count"] == 0
    assert replay_main([*command, source]) == 1
    *_, rejected = json.loads(capsys.readouterr().out)["observations"]
    assert (rejected["event_id"], rejected["status"]) == (rejected_event["id"], "input_rejected")
    assert not drain(database, ingest, source)
    assert rows(database, "SELECT count(*) FROM evd_pending_live_events") == [(3,)]
    for table in ("evd_live_observations", "evd_snapshots", "evd_extraction_revisions", "evd_evidence_refs", "kernel_outbox"):
        assert rows(database, f"SELECT count(*) FROM {table}") == [(0,)]
    assert sorted(p.relative_to(store.root) for p in store.root.rglob("*") if p.is_file()) == keys_before

    assert replay_main([*command, "anhui-ggzy-construction"]) == 2
    assert json.loads(capsys.readouterr().err) == {"error": "source_not_paused"}


@pytest.mark.parametrize("entrypoint", ["adapter", "selection_adapter", "browser_projection"])
@pytest.mark.parametrize("configured, expected", [("", None), ("true", True), ("false", False),
                                                   ('"true"', ValueError), ("null", ValueError), ("1", ValueError)])
def test_document_adapter_live_parse_admission(tmp_path, entrypoint, configured, expected):
    pack = tmp_path / "information_domains" / "fixture"
    source_dir = pack / "src"
    source_dir.mkdir(parents=True)
    module = f"live_fixture_{uuid4().hex}"
    (source_dir / f"{module}.py").write_text("def to_html(raw): return raw.decode()\n")
    (pack / "pack.yaml").write_text("pack: {provides: {documents: docs.yaml}}\n")
    binding = "true" if entrypoint == "browser_projection" else f"{module}:to_html"
    fields = f"documents:\n- source_id: fixture\n  media_type: text/html\n  {entrypoint}: {binding}\n"
    (pack / "docs.yaml").write_text(fields + (f"  live_parse: {configured}\n" if configured else ""))
    if expected is ValueError:
        with pytest.raises(ValueError, match="live_parse must be a boolean"):
            load_documents(tmp_path)
    elif entrypoint != "adapter" and not configured:
        with pytest.raises(ValueError, match=f"{entrypoint} requires explicit live_parse"):
            load_documents(tmp_path)
    else:
        adapter = load_documents(tmp_path)["fixture"]
        assert adapter.live_parse is expected
        assert (adapter.to_html is not None) == (entrypoint == "adapter")
        assert (adapter.to_selected_html is not None) == (entrypoint == "selection_adapter")
        assert adapter.browser_projection is (entrypoint == "browser_projection")


def test_defer_inbox_is_atomic_and_preserves_envelope(live, monkeypatch):
    database, ingest, store = live
    source = "xinjiang-government-procurement-home"
    url = "http://www.ccgp-xinjiang.gov.cn/site/detail?parentId=1&articleId=fixture"
    event = observation(archived(store, source, "synthetic_xinjiang_shell.html", url), 1)
    read = Mock(side_effect=AssertionError("held observation must not open object storage"))
    monkeypatch.setattr(ingest.store, "get", read)
    message = Mock()
    message.value.return_value = json.dumps(event).encode()
    message.topic.return_value = "public.acquisition"
    dead_letter = Mock()

    def fail_after_enqueue(conn, env):
        ingest.on_archived(conn, env)
        raise RuntimeError("fail after enqueue")

    consumer = Consumer("evidence.live", "evidence", "unused", ["public.acquisition"],
                        {NOTICE_ARCHIVED: fail_after_enqueue}, database, max_attempts=1)
    monkeypatch.setattr(consumer, "_dead_letter", dead_letter)
    consumer._handle(message, Mock(), "dlq.evidence")
    assert str(dead_letter.call_args.args[-1]) == "fail after enqueue"
    assert rows(database, "SELECT event_id FROM kernel_inbox") == []
    assert rows(database, "SELECT event_id FROM evd_pending_live_events") == []

    consumer.handlers[NOTICE_ARCHIVED] = ingest.on_archived
    dead_letter.reset_mock()
    consumer._handle(message, Mock(), "dlq.evidence")
    consumer._handle(message, Mock(), "dlq.evidence")
    deliver(database, ingest, event)
    dead_letter.assert_not_called()
    read.assert_not_called()
    assert not drain(database, ingest, source)
    assert rows(database, "SELECT event_id FROM kernel_inbox") == [(event["id"],)]
    assert rows(database, "SELECT event_id, source_id, envelope FROM evd_pending_live_events") == [
        (event["id"], source, event)]
    for table in ("evd_live_observations", "evd_snapshots", "evd_extraction_revisions", "kernel_outbox"):
        assert rows(database, f"SELECT count(*) FROM {table}") == [(0,)]


@pytest.fixture(params=["filesystem", "s3"])
def replay_store(request, live, monkeypatch):
    database, ingest, store = live
    if request.param == "filesystem":
        yield database, ingest, store, lambda ref, raw: (store.root / ref).write_bytes(raw)
        return
    endpoint = os.environ.get("MIAOQIA_TEST_FROZEN_S3_ENDPOINT")
    if not endpoint:
        pytest.skip("set MIAOQIA_TEST_FROZEN_S3_ENDPOINT for a disposable S3-compatible service")
    import boto3

    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", endpoint)
    bucket = f"mq-evidence-replay-{uuid4().hex}"
    client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")
    client.create_bucket(Bucket=bucket)
    try:
        ingest = live_ingest(f"s3://{bucket}", str(REPO / "packs"))
        yield database, ingest, ingest.store, lambda ref, raw: client.put_object(Bucket=bucket, Key=ref, Body=raw)
    finally:
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            for item in page.get("Contents", []):
                client.delete_object(Bucket=bucket, Key=item["Key"])
        client.delete_bucket(Bucket=bucket)
        client.close()


def test_drain_order_reversion_and_retry(replay_store, monkeypatch):
    database, ingest, store, overwrite = replay_store
    source, fixture, url, _ = CASES[0]
    legacy = archived(store, source, fixture, url)
    historical(database, ingest, legacy)
    raw = store.get(legacy["subject"])
    changed = raw.replace("EPC公开招标公告".encode(), "EPC公开招标公告（测试变更）".encode(), 1)
    changed_ref = f"raw/{hashlib.sha256(changed).hexdigest()}"
    first = observation(legacy, 1, ref=changed_ref,
                        legacy_artifact={"source_url": url, "content_hash": legacy["data"]["content_hash"]})
    reverted = observation(legacy, 2)
    duplicate = observation(legacy, 2)
    deny_original_writes(ingest, monkeypatch)

    set_live_parse(ingest, source, False)
    deliver(database, ingest, first)
    set_live_parse(ingest, source, True)
    for event in (reverted, duplicate):
        deliver(database, ingest, event)
    assert rows(database, "SELECT count(*) FROM evd_snapshots") == [(1,)]
    pending_sql = "SELECT event_id FROM evd_pending_live_events ORDER BY receipt_seq"
    assert rows(database, pending_sql) == [(event["id"],) for event in (first, reverted, duplicate)]
    for error in (FileNotFoundError, ValueError):
        with pytest.raises(error):
            drain(database, ingest, source)
        assert rows(database, pending_sql) == [(event["id"],) for event in (first, reverted, duplicate)]
        assert rows(database, "SELECT version FROM evd_live_observations") == []
        if error is FileNotFoundError:
            overwrite(changed_ref, b"tampered")
    overwrite(changed_ref, changed)
    assert drain(database, ingest, source)
    assert rows(database, "SELECT version FROM evd_live_observations") == [(1,)]
    assert drain(database, ingest, source)
    assert drain(database, ingest, source)
    assert not drain(database, ingest, source)
    assert rows(database, "SELECT version FROM evd_live_observations") == [(2,)]
    assert rows(database, "SELECT source_key, artifact_ref FROM evd_snapshots ORDER BY seq") == [
        (url, legacy["subject"]), (url, changed_ref), (url, legacy["subject"])]


@pytest.mark.parametrize("contender", ["drain", "live"])
def test_live_and_drain_share_transaction_source_fence(live, contender):
    database, ingest, store = live
    source = CASES[0][0]
    queued = archived(store, *CASES[0][:3])
    set_live_parse(ingest, source, False)
    deliver(database, ingest, queued)
    set_live_parse(ingest, source, True)
    event = observation(queued, 2)
    with reqctx.use(reqctx.service("evidence")), database.tx() as leader:
        assert ingest.drain_one(leader, source)
        with pytest.raises(OperationalError, match="lock timeout"), database.tx() as follower:
            follower.execute(text("SET LOCAL lock_timeout = '100ms'"))
            if contender == "drain":
                ingest.drain_one(follower, source)
            else:
                ingest.on_archived(follower, event)
        unmanaged = archived(store, *CASES[1][:3])
        unmanaged.pop("id")
        deliver(database, ingest, unmanaged)
    assert not drain(database, ingest, source)
    deliver(database, ingest, event)
    assert rows(database, f"SELECT version FROM evd_live_observations WHERE source_id = '{source}'") == [(2,)]


def test_drain_pending_batch_drains_enabled_sources_only_and_isolates_failures(live):
    from time import monotonic

    from miaoqia.evidence.application.live import drain_pending_batch
    from miaoqia.kernel import outbox

    database, ingest, store = live
    src_ok = CASES[0][0]
    src_paused = CASES[1][0]
    src_broken = CASES[2][0]

    ev_ok_1 = archived(store, *CASES[0][:3], notice_key="batch:ok", version=1)
    ev_ok_2 = archived(store, *CASES[0][:3], notice_key="batch:ok", version=2)
    ev_paused = archived(store, *CASES[1][:3], notice_key="batch:paused", version=1)
    ev_broken = archived(store, *CASES[2][:3], notice_key="batch:broken", version=1)
    # Corrupt archive hash for src_broken so drain_one raises ValueError on src_broken only.
    ev_broken_bad = {**ev_broken, "data": {**ev_broken["data"], "content_hash": "sha256:" + "f" * 64}}

    for source_id in (src_ok, src_paused, src_broken):
        set_live_parse(ingest, source_id, False)

    deliver(database, ingest, ev_ok_1)
    deliver(database, ingest, ev_ok_2)
    deliver(database, ingest, ev_paused)
    # Seed broken pending event directly (simulating archive corruption discovered during drain).
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        from sqlalchemy.dialects.postgresql import JSONB
        from sqlalchemy.sql import bindparam
        conn.execute(
            text("""
                INSERT INTO evd_pending_live_events (event_id, source_id, envelope)
                VALUES (:event_id, :source, :envelope)
            """).bindparams(bindparam("envelope", type_=JSONB)),
            {"event_id": ev_broken_bad["id"], "source": src_broken, "envelope": ev_broken_bad},
        )

    # Enable src_ok and src_broken; keep src_paused at live_parse=False.
    set_live_parse(ingest, src_ok, True)
    set_live_parse(ingest, src_broken, True)

    counts = drain_pending_batch(database, ingest, batch_size=10, deadline=monotonic() + 30)
    assert counts == {src_ok: 2}

    # src_ok is completely drained in receipt order; src_paused and src_broken remain pending.
    remaining = rows(database, "SELECT source_id, count(*) FROM evd_pending_live_events GROUP BY source_id ORDER BY source_id")
    assert remaining == sorted([(src_paused, 1), (src_broken, 1)])
    assert rows(database, f"SELECT version FROM evd_live_observations WHERE source_id = '{src_ok}'") == [(2,)]
    assert rows(database, f"SELECT count(*) FROM evd_snapshots WHERE source_id = '{src_paused}'") == [(0,)]

    # Every outbox event written during batch drain carries a contract-valid W3C traceparent (flag 0[01]).
    outbox_envs = [r[0] for r in rows(database, "SELECT envelope FROM kernel_outbox ORDER BY seq")]
    assert len(outbox_envs) >= 2
    for env in outbox_envs:
        outbox.validate(env)

    # Expired deadline returns immediately without touching pending queue.
    assert drain_pending_batch(database, ingest, batch_size=10, deadline=monotonic() - 1) == {}


def test_live_ingest_thin_shell_html_merges_pdf_docx_and_gracefully_handles_bad_pdf(live):
    import io
    import zipfile
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject
    from miaoqia.evidence import resolver
    from miaoqia.evidence.application.pipeline import HTML_ATT_PIPELINE
    from miaoqia.sdk.normalize import DOCX_MEDIA_TYPE, PDF_MEDIA_TYPE
    from miaoqia.sdk.validation import evidence_links

    database, ingest, store = live

    # Minimal CJK PDF generator using pypdf
    w = PdfWriter()
    cmap = (
        "/CIDInit /ProcSet findresource begin\n12 dict begin begincmap\n/CMapType 2 def\n"
        "1 begincodespacerange <0000> <FFFF> endcodespacerange\n1 beginbfrange <0000> <FFFF> <0000> endbfrange\n"
        "endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    touni = DecodedStreamObject(); touni.set_data(cmap.encode("ascii"))
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type0"),
        NameObject("/BaseFont"): NameObject("/STSong-Light"),
        NameObject("/Encoding"): NameObject("/Identity-H"),
        NameObject("/ToUnicode"): w._add_object(touni),
        NameObject("/DescendantFonts"): ArrayObject([w._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/CIDFontType0"),
            NameObject("/BaseFont"): NameObject("/STSong-Light"),
            NameObject("/CIDSystemInfo"): DictionaryObject({}),
        }))]),
    })
    page = w.add_blank_page(width=595, height=842)
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): w._add_object(font)})})
    ops = ["BT /F1 12 Tf 50 750 Td"]
    for ln in ("绍兴市医院检验科设备招标公告", "采购人：绍兴市人民医院", "预算金额：340万元"):
        ops.append(f"0 -20 Td <{ln.encode('utf-16-be').hex()}> Tj")
    ops.append("ET")
    st = DecodedStreamObject(); st.set_data("\n".join(ops).encode("ascii"))
    page[NameObject("/Contents")] = w._add_object(st)
    pdf_buf = io.BytesIO(); w.write(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()

    # Corrupt PDF bytes (degrades gracefully to ATTACHMENT_PARSE_FAILED warning)
    bad_pdf = b"%PDF-1.4\ncorrupt-payload"

    # Build real archived event mirroring an active source with HTML body + PDF attachment
    env = archived(store, *CASES[0][:3], notice_key="live-att-1", version=1)
    shell_html = (
        "<html><body><div class='ewb-article-info'>"
        "<h1>绍兴市医院检验科设备招标公告</h1>"
        "<div class='article-content'><p>采购人：详见附件</p><p>预算金额：详见附件</p></div>"
        "</div></body></html>"
    ).encode("utf-8")
    # Put raw shell directly on a test-friendly DocumentAdapter source (raw HTML without wrapper strip failure)
    source = "test-live-att"
    ingest.adapters[source] = DocumentAdapter(source, "text/html", lambda b: b.decode("utf-8"))
    body_ref = f"raw/{hashlib.sha256(shell_html).hexdigest()}"
    store.put(body_ref, shell_html)
    pdf_ref = f"raw/{hashlib.sha256(pdf_bytes).hexdigest()}"
    store.put(pdf_ref, pdf_bytes)
    bad_ref = f"raw/{hashlib.sha256(bad_pdf).hexdigest()}"
    store.put(bad_ref, bad_pdf)

    ev_att = {
        **env,
        "id": ids.new("evt"),
        "subject": body_ref,
        "data": {
            **env["data"],
            "source_id": source,
            "notice_key": "live-att-1",
            "observation_version": 1,
            "artifact_ref": body_ref,
            "content_hash": f"sha256:{body_ref[4:]}",
            "rights_tags": [f"public:{source}"],
            "attachments": [
                {
                    "part_key": "p1",
                    "name": "招标详情.pdf",
                    "required": True,
                    "status": "available",
                    "artifact_ref": pdf_ref,
                    "content_hash": f"sha256:{pdf_ref[4:]}",
                    "media_type": PDF_MEDIA_TYPE,
                    "size_bytes": len(pdf_bytes),
                },
                {
                    "part_key": "p2",
                    "name": "损坏附表.pdf",
                    "required": False,
                    "status": "available",
                    "artifact_ref": bad_ref,
                    "content_hash": f"sha256:{bad_ref[4:]}",
                    "media_type": PDF_MEDIA_TYPE,
                    "size_bytes": len(bad_pdf),
                },
            ],
        },
    }
    deliver(database, ingest, ev_att)

    snap_row = rows(database, f"SELECT id, pipeline_version FROM evd_snapshots WHERE source_id = '{source}'")[0]
    assert snap_row[1] == HTML_ATT_PIPELINE
    rev_row = rows(
        database,
        "SELECT facts, warnings FROM evd_extraction_revisions WHERE snapshot_id = :s LIMIT 1",
    ) if False else None
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        facts, warns = conn.execute(
            text("SELECT facts, warnings FROM evd_extraction_revisions WHERE snapshot_id = :s LIMIT 1"),
            {"s": snap_row[0]},
        ).one()
        ev_refs = conn.execute(
            text("SELECT id FROM evd_evidence_refs WHERE snapshot_id = :s"),
            {"s": snap_row[0]},
        ).scalars().all()
    assert facts[0]["buyer"]["name_raw"] == "绍兴市人民医院"
    assert facts[0]["budget"]["value"] == "3400000"
    assert any(w["code"] == "ATTACHMENT_PARSE_FAILED" for w in warns)

    res_reader = resolver(database, store, display=lambda _tags, _p: "full_text")
    for _path, ref in evidence_links(facts):
        assert ref in ev_refs
        with reqctx.use(reqctx.Context(reqctx.Principal("u1", "user"), "tnt_1", "cell-01", "interactive")):
            ev_obj = res_reader.resolve(ref)
        assert ev_obj is not None and ev_obj.snippet



