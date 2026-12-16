"""独立数据清洗与增强流水线测试：迁移 0002、阶段 A 历史重提取、阶段 B LLM 清洗与下游物化。"""
from __future__ import annotations

import copy
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import psycopg
import pytest
from opentelemetry import context as otel_context
from sqlalchemy import text

from miaoqia.evidence import MIGRATIONS
from miaoqia.evidence.application.cleaning import (
    DEFAULT_CLEANER_VERSION,
    clean_snapshots_with_llm,
    cleaning_stats,
    reextract_legacy_snapshots,
    reextract_rule_upgrades,
)
from miaoqia.evidence.application.live import root_traceparent
from miaoqia.evidence.application.pipeline import Artifact, Pipeline
from miaoqia.evidence.extensions import packs
from miaoqia.evidence.infrastructure.llm_proposer import (
    OpenAICompatibleProposer,
    ProposalOutcome,
    build_cleaner_proposer_from_env,
)
from miaoqia.evidence.infrastructure.store import SqlExtractions
from miaoqia.kernel import db, reqctx, tracing
from miaoqia.kernel.objectstore import FilesystemObjectStore
from miaoqia.sdk import Document
from miaoqia.sdk.normalize import html_to_document
from miaoqia.sdk.validation import evidence_links

REPO = Path(__file__).resolve().parents[4]
PACKS = REPO / "packs"


@pytest.fixture
def cleaning_env(pg_factory, tmp_path):
    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)
    database = db.Database(dsns["app"])
    store = FilesystemObjectStore(tmp_path / "objects")
    pipeline = Pipeline(store, packs.load(PACKS))
    yield database, store, pipeline, dsns
    database.close()


def _ingest(database: db.Database, pipeline: Pipeline, art: Artifact):
    with reqctx.use(reqctx.service("evidence")):
        token = otel_context.attach(tracing.context_from(root_traceparent()))
        try:
            with database.tx() as conn:
                return pipeline.ingest(conn, art)
        finally:
            otel_context.detach(token)


def test_migration_0002_upgrade_downgrade_roundtrip(pg_factory):
    from alembic import command
    from alembic.config import Config

    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)

    # evd_app can read/write evd_cleaning_runs via default privileges.
    with psycopg.connect(dsns["app"]) as conn:
        assert conn.execute("SELECT count(*) FROM evd_cleaning_runs").fetchone()[0] == 0

    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", dsns["owner"])
    command.downgrade(cfg, "0001")
    with psycopg.connect(dsns["owner"]) as conn:
        exists = conn.execute(
            "SELECT to_regclass('public.evd_cleaning_runs')"
        ).fetchone()[0]
        assert exists is None

    command.upgrade(cfg, "head")
    with psycopg.connect(dsns["app"]) as conn:
        assert conn.execute("SELECT count(*) FROM evd_cleaning_runs").fetchone()[0] == 0


def test_proposer_with_usage_and_env_builder(monkeypatch):
    def _sse_completed(payload: dict) -> bytes:
        text_json = json.dumps(payload, ensure_ascii=False)
        resp_obj = {
            "id": "resp_clean_1",
            "object": "response",
            "created_at": 1700000000,
            "model": "gpt-6.1-terra",
            "status": "completed",
            "output": [{
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text_json, "annotations": []}],
            }],
            "usage": {
                "input_tokens": 123,
                "output_tokens": 45,
                "output_tokens_details": {"reasoning_tokens": 18},
                "total_tokens": 168,
            },
        }
        return (
            f"event: response.created\ndata: {json.dumps({'type': 'response.created', 'sequence_number': 0, 'response': {**resp_obj, 'status': 'in_progress', 'output': []}})}\n\n"
            f"event: response.completed\ndata: {json.dumps({'type': 'response.completed', 'sequence_number': 1, 'response': resp_obj})}\n\n"
        ).encode("utf-8")

    def _sse_overloaded() -> bytes:
        err = {
            "type": "error",
            "error": {
                "code": "server_is_overloaded",
                "type": "service_unavailable_error",
                "message": "Our servers are currently overloaded.",
            },
        }
        return f"event: error\ndata: {json.dumps(err)}\n\n".encode("utf-8")

    full_candidate = {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "procurement_category": "services",
        "trading_system": None,
        "method": None,
        "title_quote": "测试标题",
        "amendment_summary_quote": None,
        "notice_code_quote": None,
        "project_code_quote": None,
        "approval_code_quote": None,
        "funding_source_quote": None,
        "buyer_quote": None,
        "buyer_uscc_quote": None,
        "agency_quote": None,
        "agency_uscc_quote": None,
        "project_owner_quote": None,
        "project_owner_uscc_quote": None,
        "single_source_supplier_quote": None,
        "single_source_supplier_uscc_quote": None,
        "budget_quote": None,
        "max_price_quote": None,
        "award_amount_quote": None,
        "published_at_quote": None,
        "location_quote": None,
        "result_details_pending_quote": None,
        "contacts": [],
        "subject_categories": [],
        "flexible_attributes": [],
        "semantic_tags": [],
        "search_keywords": [],
        "decision_brief": None,
        "contract": None,
        "lots": [],
    }
    responses = [
        (200, "text/event-stream", _sse_overloaded()),
        (200, "text/event-stream", _sse_completed(full_candidate)),
        (502, "application/json", json.dumps({"error": "persistent bad gateway"}).encode("utf-8")),
        (502, "application/json", json.dumps({"error": "persistent bad gateway"}).encode("utf-8")),
    ]
    call_idx = {"n": 0}
    seen_headers: list[dict[str, str]] = []
    seen_bodies: list[dict] = []
    seen_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw_req = self.rfile.read(length) if length > 0 else b"{}"
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            seen_bodies.append(json.loads(raw_req.decode("utf-8")))
            seen_paths.append(self.path)
            idx = call_idx["n"]
            call_idx["n"] += 1
            code, ctype, body = responses[idx]
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}/v1"
        proposer = OpenAICompatibleProposer(
            base_url=base, api_key="test-key", model="gpt-6.1-terra",
            timeout_seconds=10.0, reasoning_effort="medium",
            max_retries=1, retry_backoff_seconds=0.0, min_interval_seconds=0.0,
        )
        doc = Document({
            "snapshot_ref": "snp_" + "A" * 26,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [{"index": 0, "kind": "heading", "text": "测试标题"}],
        })
        # First request gets SSE server_is_overloaded, automatically retries and succeeds!
        ok = proposer.propose_with_usage(doc)
        assert ok.status == "ok"
        assert ok.candidate is not None and ok.candidate["title_quote"] == "测试标题"
        assert ok.prompt_tokens == 123
        assert ok.completion_tokens == 45
        assert ok.reasoning_tokens == 18
        assert ok.latency_ms >= 0
        assert seen_paths[0] == "/v1/responses"
        assert seen_bodies[0]["reasoning"] == {"effort": "medium"}
        assert seen_bodies[0]["store"] is False
        assert seen_bodies[0]["text"]["format"]["type"] == "json_schema"
        assert seen_bodies[0]["text"]["format"]["strict"] is True
        schema_str = json.dumps(seen_bodies[0]["text"]["format"]["schema"])
        for expected_key in (
            "requirements",
            "authorization_required",
            "awarded_items",
            "imported_products_quote",
            "agent_participation_quote",
            "grade_required_quote",
        ):
            assert expected_key in schema_str
        assert "<untrusted_document>" in seen_bodies[0]["input"]
        assert call_idx["n"] == 2

        # Persistent 502 exhausts retry budget cleanly.
        err = proposer.propose_with_usage(doc)
        assert err.status == "error"
        assert err.candidate is None
        assert err.error == "http_502"
        assert call_idx["n"] == 4
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)

    monkeypatch.setenv("MIAOQIA_LLM_CLEAN_ENABLED", "true")
    monkeypatch.setenv("MIAOQIA_LLM_CLEAN_BASE_URL", "https://relay.example.invalid/v1")
    monkeypatch.setenv("MIAOQIA_LLM_CLEAN_API_KEY", "dummy")
    monkeypatch.setenv("MIAOQIA_LLM_CLEAN_MODEL", "gpt-6.1-terra")
    monkeypatch.setenv("MIAOQIA_LLM_CLEAN_REASONING_EFFORT", "medium")
    monkeypatch.setenv("MIAOQIA_LLM_CLEAN_TIMEOUT_SECONDS", "60")
    built = build_cleaner_proposer_from_env()
    assert built is not None
    assert built.endpoint == "https://relay.example.invalid/v1/responses"
    assert built.model == "gpt-6.1-terra"
    assert built.reasoning_effort == "medium"
    assert built.timeout_seconds == 60.0

    monkeypatch.delenv("MIAOQIA_LLM_CLEAN_MODEL", raising=False)
    monkeypatch.delenv("MIAOQIA_LLM_CLEAN_TIMEOUT_SECONDS", raising=False)
    default_built = build_cleaner_proposer_from_env()
    assert default_built is not None
    assert default_built.model == "gpt-6.1-terra"
    assert default_built.timeout_seconds == 120.0


def test_stage_a_reextract_legacy_snapshots(cleaning_env):
    database, store, pipeline, _dsns = cleaning_env
    html = """
    <html><body>
      <h1>某市市政道路改造工程公开招标公告</h1>
      <p>项目编号：SZ-2026-0099</p>
      <p>采购人：某市市政工程建设中心</p>
      <p>预算金额：620 万元</p>
    </body></html>
    """
    raw = html.encode("utf-8")
    legacy_doc = html_to_document(
        html, "snp_" + "0" * 26, "https://example.gov.cn/legacy/1", pipeline_version="doc.html-dev@0.1.0"
    )
    first = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="https://example.gov.cn/legacy/1",
            media_type="text/html",
            raw=raw,
            rights_tags=("public-official-review",),
            observed_at=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
            source_url="https://example.gov.cn/legacy/1",
            normalized=legacy_doc,
        ),
    )
    assert first.snapshot_created

    adapters = packs.load_documents(PACKS)
    res1 = reextract_legacy_snapshots(database, store, pipeline, adapters, limit=10)
    assert res1.scanned == 1
    assert res1.reextracted == 1
    assert res1.new_revisions >= 1
    assert res1.errors == 0

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        latest = conn.execute(
            text("""
                SELECT seq, pipeline_version FROM evd_snapshots
                WHERE source_id = 'ccgp-central' AND source_key = 'https://example.gov.cn/legacy/1'
                ORDER BY seq DESC LIMIT 1
            """)
        ).first()
    assert latest == (2, "doc.html@1.0.0")

    # Second run is idempotent: no legacy snapshots remain.
    res2 = reextract_legacy_snapshots(database, store, pipeline, adapters, limit=10)
    assert res2.scanned == 0
    assert res2.reextracted == 0


def test_stage_b_llm_cleaning_end_to_end_and_materialization(cleaning_env, pg_factory):
    from miaoqia.domain_intelligence import MIGRATIONS as DOM_MIGRATIONS
    from miaoqia.domain_intelligence.application.facts import Materializer

    database, store, pipeline, dsns = cleaning_env
    now = datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc)

    # 1. Matched rule tender missing buyer, budget, and subject_categories.
    s1 = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:clean-enrich-1",
            media_type="text/html",
            raw="""<html><body>
              <h1>某区医院智慧医疗信息化软件采购招标公告</h1>
              <p>实施主体为某区卫生健康局，拟投入资金 450 万元，实施地位于浙江省杭州市。</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/1",
        ),
    )
    assert len(s1.revisions) == 1

    # 2. Unmatched page (no standard notice marker) -> 0 deterministic revisions -> LLM standalone extraction.
    s2 = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:clean-unmatched-2",
            media_type="text/html",
            raw="""<html><body>
              <h1>2026年校园物业保洁服务项目发包信息</h1>
              <p>发包单位：某市第一中学</p>
              <p>预计费用：120 万元</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/2",
        ),
    )
    assert len(s2.revisions) == 0

    # 3. Non-procurement admin page -> 0 deterministic revisions -> LLM classifies non_procurement.
    s3 = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:clean-noise-3",
            media_type="text/html",
            raw="""<html><body>
              <h1>关于2026年国庆节放假安排的通知</h1>
              <p>本交易中心将于10月1日至10月7日放假调休。</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/3",
        ),
    )
    assert len(s3.revisions) == 0

    # 4. Snapshot that errors on first attempt and succeeds on --retry-errors.
    s4 = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:clean-retry-4",
            media_type="text/html",
            raw="""<html><body>
              <h1>某园区工业设备维保服务发包说明</h1>
              <p>发包方：某高新区开发集团</p>
              <p>预算：88 万元</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/4",
        ),
    )
    assert len(s4.revisions) == 0

    retry_fail = {"once": True}

    class StubProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            heading = doc.blocks[0]["text"]
            if "智慧医疗信息化软件" in heading:
                return ProposalOutcome(
                    candidate={
                        "notice_type": "tender",
                        "procurement_category": "services",
                        "trading_system": "government_procurement",
                        "title_quote": heading,
                        "buyer_quote": "某区卫生健康局",
                        "budget_quote": "450 万元",
                        "location_quote": "浙江省杭州市",
                        "subject_categories": [
                            {"code": "it_software", "evidence_quote": "智慧医疗信息化软件"},
                        ],
                    },
                    status="ok",
                    model=self.model,
                    prompt_tokens=200,
                    completion_tokens=80,
                    latency_ms=420,
                )
            if "校园物业保洁服务" in heading:
                return ProposalOutcome(
                    candidate={
                        "notice_type": "tender",
                        "procurement_category": "services",
                        "title_quote": heading,
                        "buyer_quote": "某市第一中学",
                        "budget_quote": "120 万元",
                        "subject_categories": [
                            {"code": "property_service", "evidence_quote": "物业保洁服务"},
                        ],
                    },
                    status="ok",
                    model=self.model,
                    prompt_tokens=180,
                    completion_tokens=70,
                    latency_ms=350,
                )
            if "国庆节放假" in heading:
                return ProposalOutcome(
                    candidate={"non_procurement": True},
                    status="ok",
                    model=self.model,
                    prompt_tokens=100,
                    completion_tokens=15,
                    latency_ms=210,
                )
            if "工业设备维保服务" in heading:
                if retry_fail["once"]:
                    retry_fail["once"] = False
                    return ProposalOutcome(
                        candidate=None, status="error", model=self.model, latency_ms=100, error="http_502"
                    )
                return ProposalOutcome(
                    candidate={
                        "notice_type": "tender",
                        "title_quote": heading,
                        "buyer_quote": "某高新区开发集团",
                        "budget_quote": "88 万元",
                        "subject_categories": [
                            {"code": "industrial_equipment", "evidence_quote": "工业设备"},
                        ],
                    },
                    status="ok",
                    model=self.model,
                    prompt_tokens=150,
                    completion_tokens=60,
                    latency_ms=300,
                )
            raise AssertionError(f"unexpected heading: {heading}")

    summary1 = clean_snapshots_with_llm(database, store, PACKS, StubProposer(), limit=10)
    assert summary1.scanned == 4
    assert summary1.cleaned == 2
    assert summary1.non_procurement == 1
    assert summary1.errors == 1
    assert summary1.prompt_tokens == 480
    assert summary1.completion_tokens == 165
    # s1 gets T+0 rule subject_categories (it_software) which is preserved; s2 gets LLM subject_categories.
    assert summary1.fields_added.get("subject_categories") == 1

    # Without retry_errors, second run scans nothing.
    summary2 = clean_snapshots_with_llm(database, store, PACKS, StubProposer(), limit=10, retry_errors=False)
    assert summary2.scanned == 0

    # With retry_errors=True, s4 retries and succeeds!
    summary3 = clean_snapshots_with_llm(database, store, PACKS, StubProposer(), limit=10, retry_errors=True)
    assert summary3.scanned == 1
    assert summary3.cleaned == 1
    assert summary3.errors == 0

    # Check telemetry stats.
    stats = cleaning_stats(database)
    assert stats["by_status"]["cleaned"]["count"] == 3
    assert stats["by_status"]["non_procurement"]["count"] == 1
    assert stats["total_prompt_tokens"] == 630
    assert stats["total_completion_tokens"] == 225
    assert stats["legacy_snapshots_remaining"] == 0

    # End-to-end verification with real domain-intelligence Materializer:
    # Materialize rule revision (version 1) then cleaned revision (version 2) for s1!
    dom_dsns = pg_factory()
    db.migrate(dom_dsns["owner"], DOM_MIGRATIONS)
    dom_db = db.Database(dom_dsns["app"])
    extractions = SqlExtractions(dsns["app"])
    try:
        mat = Materializer(extractions)
        rule_rev = extractions.revision(s1.revisions[0])
        with reqctx.use(reqctx.service("test")), database.tx() as conn:
            cleaned_rev_id = conn.execute(
                text("SELECT revision_id FROM evd_cleaning_runs WHERE snapshot_id = :s AND cleaner_version = :v"),
                {"s": s1.snapshot_ref, "v": DEFAULT_CLEANER_VERSION},
            ).scalar_one()
        cleaned_rev = extractions.revision(cleaned_rev_id)

        # Verify cleaned revision has zero orphan ev_ refs!
        referenced = {ref for _, ref in evidence_links(list(cleaned_rev.facts))}
        assert referenced

        with reqctx.use(reqctx.service("domain-intelligence")):
            token = otel_context.attach(tracing.context_from(root_traceparent()))
            try:
                with dom_db.tx() as dconn:
                    v1 = mat.materialize(dconn, rule_rev)
                    assert len(v1) == 1 and v1[0]["version"] == 1
                    v2 = mat.materialize(dconn, cleaned_rev)
                    assert len(v2) == 1 and v2[0]["version"] == 2
                    row = dconn.execute(
                        text("""
                            SELECT buyer_name, budget_cny, region_code, categories
                            FROM dom_proc_notices_current WHERE fact_id = :fid
                        """),
                        {"fid": v2[0]["id"]},
                    ).first()
            finally:
                otel_context.detach(token)

        assert row is not None
        assert row[0] == "某区卫生健康局"
        assert str(row[1]) in ("4500000", "4500000.00")
        assert row[2] == "330100"
        assert row[3] == ["it_software"]
    finally:
        extractions.close()
        dom_db.close()


def test_clean_preserves_required_attachment_pending_and_records_persist_error(cleaning_env, monkeypatch):
    from miaoqia.evidence.application import cleaning as cleaning_mod
    from miaoqia.evidence.application.pipeline import Attachment

    database, store, pipeline, _dsns = cleaning_env
    now = datetime(2026, 11, 24, 7, 0, tzinfo=timezone.utc)

    # 1. Snapshot with a required pending attachment must keep REQUIRED_ATTACHMENT_PENDING & quality_status='warning'.
    s_att = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:clean-pending-att-1",
            media_type="text/html",
            raw="""<html><body>
              <h1>某市医疗设备采购项目招标公告</h1>
              <p>实施主体为某市第一医院，详见附件。</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/att1",
            attachments=(Attachment(part_key="spec.pdf", required=True, status="pending", name="招标文件.pdf"),),
        ),
    )

    # 2. Snapshot whose persist step raises -> must record status='error' in evd_cleaning_runs so it won't loop infinitely.
    s_err = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:clean-persist-err-2",
            media_type="text/html",
            raw="""<html><body>
              <h1>某园区配电改造工程发包公告</h1>
              <p>发包单位：某园区供电公司</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/err2",
        ),
    )

    # 3. Separate snapshot with a synthetic revision containing JSON null `lots` to verify candidate SQL safety.
    s_null = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:clean-json-null-3",
            media_type="text/html",
            raw="""<html><body>
              <h1>某园区绿化养护发包说明</h1>
              <p>发包单位：某园区管委会</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/null3",
        ),
    )
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                VALUES (:id, :sid, 'proc.null-test@0.1.0', 'INF-PROC', '0.1.0',
                        CAST('[{"notice_type": "award", "lots": null}]' AS jsonb), 'warning', CAST('[]' AS jsonb))
            """),
            {"id": "exr_" + "9" * 26, "sid": s_null.snapshot_ref},
        )

    orig_persist = cleaning_mod._persist_cleaned_revision

    def flaky_persist(*args, **kwargs):
        if kwargs.get("snapshot_id") == s_err.snapshot_ref:
            raise RuntimeError("simulated db error")
        return orig_persist(*args, **kwargs)

    monkeypatch.setattr(cleaning_mod, "_persist_cleaned_revision", flaky_persist)

    calls: list[str] = []

    class StubProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            heading = doc.blocks[0]["text"]
            calls.append(heading)
            if "医疗设备" in heading:
                return ProposalOutcome(
                    candidate={
                        "notice_type": "tender",
                        "title_quote": heading,
                        "buyer_quote": "某市第一医院",
                        "subject_categories": [{"code": "medical_equipment", "evidence_quote": "医疗设备"}],
                    },
                    status="ok",
                    model=self.model,
                    prompt_tokens=90,
                    completion_tokens=30,
                    latency_ms=100,
                )
            return ProposalOutcome(
                candidate={
                    "notice_type": "tender",
                    "title_quote": heading,
                    "buyer_quote": "某园区供电公司",
                    "subject_categories": [{"code": "electrical_power", "evidence_quote": "配电改造"}],
                },
                status="ok",
                model=self.model,
                prompt_tokens=80,
                completion_tokens=25,
                latency_ms=110,
            )

    summary = clean_snapshots_with_llm(database, store, PACKS, StubProposer(), limit=10)
    assert summary.cleaned == 1
    assert summary.errors == 1

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        att_rev = conn.execute(
            text("""
                SELECT r.quality_status, r.warnings
                FROM evd_cleaning_runs cr
                JOIN evd_extraction_revisions r ON r.id = cr.revision_id
                WHERE cr.snapshot_id = :sid AND cr.cleaner_version = :ver
            """),
            {"sid": s_att.snapshot_ref, "ver": DEFAULT_CLEANER_VERSION},
        ).first()
        err_run = conn.execute(
            text("""
                SELECT status, error, prompt_tokens FROM evd_cleaning_runs
                WHERE snapshot_id = :sid AND cleaner_version = :ver
            """),
            {"sid": s_err.snapshot_ref, "ver": DEFAULT_CLEANER_VERSION},
        ).first()

    assert att_rev is not None
    assert att_rev[0] == "warning"
    assert any(w.get("code") == "REQUIRED_ATTACHMENT_PENDING" for w in att_rev[1])

    assert err_run is not None
    assert err_run[0] == "error"
    assert err_run[1] == "persist_failed: RuntimeError"
    assert err_run[2] == 80

    # Non-retry rerun must NOT re-call the LLM for the failed snapshot!
    prev_calls = len(calls)
    rerun = clean_snapshots_with_llm(database, store, PACKS, StubProposer(), limit=10, retry_errors=False)
    assert rerun.scanned == 0
    assert len(calls) == prev_calls


def test_stage_0_reextract_rule_upgrades_and_daily_token_budget(cleaning_env):
    database, store, pipeline, _dsns = cleaning_env
    now = datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc)

    # Ingest a bfjsjt-style tender using an empty-extractor pipeline (simulating prior unmatched snapshot).
    bare_pipeline = Pipeline(store, [])
    snap = _ingest(
        database,
        bare_pipeline,
        Artifact(
            source_id="bfjsjt-tender",
            source_key="notice:bfjsjt-rule-1",
            media_type="text/html",
            raw="""<html><body>
              <h1>三利房屋-胡杨河市派出所建设项目物资集采辅材任务 去报名</h1>
              <p>招标编号：CGRW-2026-006969</p>
              <p>需求单位：新疆三利建筑有限责任公司->房屋施工部</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://zb.bfjsjt.com/detail/1",
        ),
    )
    assert len(snap.revisions) == 0

    # Stage 0B rule re-extraction picks up the new deterministic rule with 0 LLM tokens!
    upgraded = reextract_rule_upgrades(database, store, pipeline, limit=20)
    assert upgraded.scanned == 1
    assert upgraded.reextracted == 1
    assert upgraded.new_revisions == 1
    assert upgraded.errors == 0

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        fact = conn.execute(
            text("SELECT facts->0 FROM evd_extraction_revisions WHERE snapshot_id = :sid"),
            {"sid": snap.snapshot_ref},
        ).scalar_one()
    assert fact["notice_type"] == "tender"
    assert fact["buyer"]["name_raw"] == "新疆三利建筑有限责任公司"
    assert fact["location"]["code"] == "659010"

    # Second run is idempotent.
    again = reextract_rule_upgrades(database, store, pipeline, limit=20)
    assert again.scanned == 0

    # Daily token budget = 0 stops immediately before calling proposer.
    called = {"n": 0}

    def fail_if_called(_doc):
        called["n"] += 1
        raise AssertionError("proposer must not be called when daily_token_budget is exhausted")

    budget_res = clean_snapshots_with_llm(database, store, PACKS, fail_if_called, limit=5, daily_token_budget=0)
    assert budget_res.budget_exhausted is True
    assert budget_res.scanned == 0
    assert called["n"] == 0

    # Verify reasoning_effort="minimal" is rejected by OpenAICompatibleProposer.
    with pytest.raises(ValueError, match="reasoning_effort"):
        OpenAICompatibleProposer(
            base_url="https://relay.example.invalid/v1",
            api_key="k",
            model="gpt-6.1-terra",
            reasoning_effort="minimal",
        )


def test_reextract_rule_upgrades_not_starved_by_newer_unmatched_and_is_procurement_false(cleaning_env):
    from datetime import timedelta

    database, store, pipeline, _dsns = cleaning_env
    bare_pipeline = Pipeline(store, [])
    base_time = datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)

    # Older upgradeable snapshot (t = base_time)
    old_snap = _ingest(
        database,
        bare_pipeline,
        Artifact(
            source_id="bfjsjt-tender",
            source_key="notice:old-upgradeable",
            media_type="text/html",
            raw="""<html><body>
              <h1>三利房屋-胡杨河市建设项目物资集采钢材任务 去报名</h1>
              <p>需求单位：新疆三利建筑有限责任公司->施工部</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=base_time,
            source_url="https://zb.bfjsjt.com/old",
        ),
    )
    # 5 newer unmatched noise snapshots (t > base_time) outnumbering limit=1!
    for i in range(5):
        _ingest(
            database,
            bare_pipeline,
            Artifact(
                source_id="ccgp-central",
                source_key=f"notice:newer-noise-{i}",
                media_type="text/html",
                raw=f"<html><body><h1>关于系统维护升级通知{i}</h1><p>今晚停机维护。</p></body></html>".encode("utf-8"),
                rights_tags=("public-official-review",),
                observed_at=base_time + timedelta(hours=i + 1),
                source_url=f"https://example.gov.cn/noise/{i}",
            ),
        )

    # Even with limit=1, keyset pagination MUST NOT starve the older upgradeable snapshot!
    upgraded = reextract_rule_upgrades(database, store, pipeline, limit=1)
    assert upgraded.reextracted == 1
    assert upgraded.new_revisions == 1
    assert upgraded.scanned >= 6

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        rev_count = conn.execute(
            text("SELECT count(*) FROM evd_extraction_revisions WHERE snapshot_id = :sid"),
            {"sid": old_snap.snapshot_ref},
        ).scalar_one()
    assert rev_count == 1

    # Also verify is_procurement_notice=False classifies noise snapshots as non_procurement.
    class NoiseProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            return ProposalOutcome(
                candidate={"is_procurement_notice": False},
                status="ok",
                model=self.model,
                prompt_tokens=50,
                completion_tokens=10,
                latency_ms=50,
            )

    clean_res = clean_snapshots_with_llm(database, store, PACKS, NoiseProposer(), limit=2, daily_token_budget=100_000)
    assert clean_res.non_procurement == 2
    assert clean_res.cleaned == 0


def test_migration_0003_cleaning_leases_roundtrip(pg_factory):
    from alembic import command
    from alembic.config import Config

    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)

    with psycopg.connect(dsns["app"]) as conn:
        assert conn.execute("SELECT count(*) FROM evd_cleaning_leases").fetchone()[0] == 0

    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", dsns["owner"])
    command.downgrade(cfg, "0002")
    with psycopg.connect(dsns["owner"]) as conn:
        assert conn.execute("SELECT to_regclass('public.evd_cleaning_leases')").fetchone()[0] is None

    command.upgrade(cfg, "head")
    with psycopg.connect(dsns["app"]) as conn:
        assert conn.execute("SELECT count(*) FROM evd_cleaning_leases").fetchone()[0] == 0


def test_concurrent_workers_and_distributed_leases(cleaning_env):
    import time
    from concurrent.futures import ThreadPoolExecutor

    database, store, pipeline, _dsns = cleaning_env
    now = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc)

    # 1. Ingest 6 incomplete notices to test overlapping multi-runner + multi-worker concurrency.
    snaps = []
    for i in range(6):
        s = _ingest(
            database,
            pipeline,
            Artifact(
                source_id="ccgp-central",
                source_key=f"notice:concurrent-{i}",
                media_type="text/html",
                raw=f"""<html><body>
                  <h1>2026年第{i}批智慧园区弱电智能化维保发包信息</h1>
                  <p>发包方：某市高新发展集团{i}分公司</p>
                  <p>预算费用：{100 + i * 10} 万元</p>
                </body></html>""".encode("utf-8"),
                rights_tags=("public-official-review",),
                observed_at=now,
                source_url=f"https://example.gov.cn/concurrent/{i}",
            ),
        )
        snaps.append(s)

    seen_lock = threading.Lock()
    seen_snapshots: list[str] = []
    in_flight = 0
    max_in_flight = 0

    class ConcurrentProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            nonlocal in_flight, max_in_flight
            with seen_lock:
                seen_snapshots.append(doc.snapshot_ref)
                in_flight += 1
                if in_flight > max_in_flight:
                    max_in_flight = in_flight
            try:
                time.sleep(0.06)
                heading = doc.blocks[0]["text"]
                idx = heading.split("第", 1)[1].split("批", 1)[0]
                return ProposalOutcome(
                    candidate={
                        "is_procurement_notice": True,
                        "notice_type": "tender",
                        "title_quote": heading,
                        "buyer_quote": f"某市高新发展集团{idx}分公司",
                        "budget_quote": f"{100 + int(idx) * 10} 万元",
                        "subject_categories": [
                            {"code": "security_weak_current", "evidence_quote": "弱电智能化"},
                        ],
                    },
                    status="ok",
                    model=self.model,
                    prompt_tokens=120,
                    completion_tokens=50,
                    latency_ms=60,
                )
            finally:
                with seen_lock:
                    in_flight -= 1

    # Run TWO overlapping cleaner runners simultaneously, each with workers=3!
    with ThreadPoolExecutor(max_workers=2) as runners:
        f1 = runners.submit(
            clean_snapshots_with_llm,
            database, store, PACKS, ConcurrentProposer(),
            limit=6, workers=3, lease_ttl_seconds=120, owner_id="runner-a",
        )
        f2 = runners.submit(
            clean_snapshots_with_llm,
            database, store, PACKS, ConcurrentProposer(),
            limit=6, workers=3, lease_ttl_seconds=120, owner_id="runner-b",
        )
        r1, r2 = f1.result(), f2.result()

    # Every snapshot must be called EXACTLY ONCE across both overlapping runners!
    assert len(seen_snapshots) == 6
    assert len(set(seen_snapshots)) == 6
    assert r1.cleaned + r2.cleaned == 6
    assert r1.errors + r2.errors == 0
    assert max_in_flight >= 2
    assert cleaning_stats(database)["active_leases"] == 0

    # 2. Active lease blocks claim; expired lease is atomically taken over and released.
    s_active = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:lease-active",
            media_type="text/html",
            raw="""<html><body>
              <h1>2026年校园安防监控维保发包信息</h1>
              <p>发包方：某市实验小学</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/lease-active",
        ),
    )
    s_expired = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:lease-expired",
            media_type="text/html",
            raw="""<html><body>
              <h1>2026年数据中心软件系统运维发包信息</h1>
              <p>发包方：某市信息中心</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/lease-expired",
        ),
    )
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO evd_cleaning_leases (snapshot_id, cleaner_version, owner_id, claimed_at, expires_at)
                VALUES
                    (:active_id, :ver, 'other-live-worker', now(), now() + interval '5 minutes'),
                    (:expired_id, :ver, 'dead-worker', now() - interval '10 minutes', now() - interval '1 minute')
            """),
            {"active_id": s_active.snapshot_ref, "expired_id": s_expired.snapshot_ref, "ver": DEFAULT_CLEANER_VERSION},
        )

    assert cleaning_stats(database)["active_leases"] == 1
    lease_called: list[str] = []

    class SimpleLeaseProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            lease_called.append(doc.snapshot_ref)
            heading = doc.blocks[0]["text"]
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "title_quote": heading,
                    "buyer_quote": "某市信息中心",
                    "subject_categories": [{"code": "it_software", "evidence_quote": "软件系统"}],
                },
                status="ok",
                model=self.model,
                prompt_tokens=100,
                completion_tokens=40,
                latency_ms=20,
            )

    res_lease = clean_snapshots_with_llm(database, store, PACKS, SimpleLeaseProposer(), limit=10, workers=2)
    assert lease_called == [s_expired.snapshot_ref]
    assert res_lease.cleaned == 1
    # Active lease owned by other-live-worker remains untouched; expired lease was cleaned and deleted.
    assert cleaning_stats(database)["active_leases"] == 1

    # 3. Budget exhaustion mid-batch releases all unstarted leases cleanly.
    s_b1 = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:budget-rel-1",
            media_type="text/html",
            raw="""<html><body><h1>2026年办公耗材集采发包信息</h1><p>发包方：某局办公室</p></body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/b1",
        ),
    )
    s_b2 = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:budget-rel-2",
            media_type="text/html",
            raw="""<html><body><h1>2026年办公桌椅采购发包信息</h1><p>发包方：某局后勤处</p></body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/b2",
        ),
    )
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        used_so_far = int(conn.execute(
            text("SELECT coalesce(sum(prompt_tokens + completion_tokens), 0) FROM evd_cleaning_runs WHERE cleaned_at >= date_trunc('day', now())")
        ).scalar_one())

    b_res = clean_snapshots_with_llm(
        database,
        store,
        PACKS,
        SimpleLeaseProposer(),
        limit=2,
        workers=1,
        daily_token_budget=used_so_far + 100,
    )
    assert b_res.scanned == 1
    assert b_res.budget_exhausted is True
    # Only the unrelated other-live-worker lease remains; neither s_b1 nor s_b2 holds a stuck lease.
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        stuck = conn.execute(
            text("SELECT count(*) FROM evd_cleaning_leases WHERE snapshot_id = ANY(:sids)"),
            {"sids": [s_b1.snapshot_ref, s_b2.snapshot_ref]},
        ).scalar_one()
    assert stuck == 0


def test_cleaning_lease_edge_cases_and_no_clobber(cleaning_env, monkeypatch):
    from miaoqia.evidence.application import cleaning as cleaning_mod

    database, store, pipeline, _dsns = cleaning_env
    now = datetime(2026, 11, 25, 5, 0, tzinfo=timezone.utc)

    # 1. Negative validation bounds for workers and lease_ttl_seconds.
    for bad_workers in (0, -1, 17, True):
        with pytest.raises(ValueError, match="workers"):
            clean_snapshots_with_llm(database, store, PACKS, lambda _d: None, limit=1, workers=bad_workers)
    for bad_ttl in (0, 29, 3601, True):
        with pytest.raises(ValueError, match="lease_ttl_seconds"):
            clean_snapshots_with_llm(database, store, PACKS, lambda _d: None, limit=1, lease_ttl_seconds=bad_ttl)

    # 2. Mid-batch budget exhaustion with workers > 1, zero DB connection checked out during LLM call,
    #    and zero orphan leases left behind.
    snaps = []
    for i in range(4):
        snaps.append(
            _ingest(
                database,
                pipeline,
                Artifact(
                    source_id="ccgp-central",
                    source_key=f"notice:multi-budget-{i}",
                    media_type="text/html",
                    raw=f"""<html><body>
                      <h1>2026年第{i}批数据中心运维服务发包信息</h1>
                      <p>发包方：某市信息中心{i}处</p>
                    </body></html>""".encode("utf-8"),
                    rights_tags=("public-official-review",),
                    observed_at=now,
                    source_url=f"https://example.gov.cn/mb/{i}",
                ),
            )
        )

    tx_depth = threading.local()
    orig_tx = database.tx

    import contextlib

    @contextlib.contextmanager
    def tracked_tx(*args, **kwargs):
        tx_depth.n = getattr(tx_depth, "n", 0) + 1
        try:
            with orig_tx(*args, **kwargs) as conn:
                yield conn
        finally:
            tx_depth.n -= 1

    monkeypatch.setattr(database, "tx", tracked_tx)
    tx_depth_during_llm: list[int] = []

    class HeavyBudgetProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            tx_depth_during_llm.append(getattr(tx_depth, "n", 0))
            heading = doc.blocks[0]["text"]
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "title_quote": heading,
                    "buyer_quote": "某市信息中心0处" if "第0批" in heading else heading[:6],
                    "subject_categories": [{"code": "it_software", "evidence_quote": "数据中心运维"}],
                },
                status="ok",
                model=self.model,
                prompt_tokens=600,
                completion_tokens=400,
                latency_ms=10,
            )

    res_mb = clean_snapshots_with_llm(
        database, store, PACKS, HeavyBudgetProposer(),
        limit=4, workers=2, daily_token_budget=900,
    )
    assert res_mb.budget_exhausted is True
    assert res_mb.scanned < 4
    assert tx_depth_during_llm and all(d == 0 for d in tx_depth_during_llm)
    assert cleaning_stats(database)["active_leases"] == 0

    # 3. Late/raced worker calling _record_cleaning_run or _persist_cleaned_revision must NEVER clobber
    #    a terminal 'cleaned' row in evd_cleaning_runs.
    cleaned_snap = snaps[0].snapshot_ref
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        before_row = conn.execute(
            text("""
                SELECT status, revision_id, fields_added, prompt_tokens
                FROM evd_cleaning_runs WHERE snapshot_id = :sid AND cleaner_version = :ver
            """),
            {"sid": cleaned_snap, "ver": DEFAULT_CLEANER_VERSION},
        ).first()
    if before_row is None or before_row[0] != "cleaned":
        # Pick whichever snapshot actually finished as 'cleaned'.
        with reqctx.use(reqctx.service("test")), database.tx() as conn:
            row = conn.execute(
                text("""
                    SELECT snapshot_id, status, revision_id, fields_added, prompt_tokens
                    FROM evd_cleaning_runs WHERE status = 'cleaned' AND cleaner_version = :ver LIMIT 1
                """),
                {"ver": DEFAULT_CLEANER_VERSION},
            ).first()
            assert row is not None
            cleaned_snap = row[0]
            before_row = row[1:]

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        cleaning_mod._record_cleaning_run(
            conn,
            snapshot_id=cleaned_snap,
            cleaner_version=DEFAULT_CLEANER_VERSION,
            status="skipped",
            revision_id=before_row[1],
            fields_added=[],
            prompt_tokens=1,
            completion_tokens=1,
            error="revision_already_exists",
        )
        cleaning_mod._record_cleaning_run(
            conn,
            snapshot_id=cleaned_snap,
            cleaner_version=DEFAULT_CLEANER_VERSION,
            status="error",
            error="persist_failed: IntegrityError",
        )
        after_row = conn.execute(
            text("""
                SELECT status, revision_id, fields_added, prompt_tokens
                FROM evd_cleaning_runs WHERE snapshot_id = :sid AND cleaner_version = :ver
            """),
            {"sid": cleaned_snap, "ver": DEFAULT_CLEANER_VERSION},
        ).first()
    assert after_row == before_row

    # 4. Unexpected exception raised mid-batch still releases all remaining leases cleanly.
    def boom_process(*_args, **_kwargs):
        raise RuntimeError("unexpected worker crash")

    monkeypatch.setattr(cleaning_mod, "_process_candidate", boom_process)
    with pytest.raises(RuntimeError, match="unexpected worker crash"):
        clean_snapshots_with_llm(database, store, PACKS, HeavyBudgetProposer(), limit=4, workers=2)
    assert cleaning_stats(database)["active_leases"] == 0


def test_priority4_enriches_sparse_metadata_on_rule_complete_tender(cleaning_env):
    """Rule-matched tender with buyer+budget+subject_categories but missing procurement_category/requirements/conditions is enriched at Priority 4."""
    database, store, pipeline, dsns = cleaning_env
    now = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)

    snap = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:prio4-enrich-1",
            media_type="text/html",
            raw="""<html><body>
              <h1>某市教育局智慧校园软件平台公开招标公告</h1>
              <p>采购人：某市教育局</p>
              <p>预算金额：260万元</p>
              <p>采购范围：全市中小学教学管理云平台建设；专门面向中小企业采购</p>
              <p>资格要求：具备软件企业认定证书；需提供原厂授权书</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/prio4-1",
        ),
    )
    assert len(snap.revisions) == 1

    class EnrichProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "procurement_category": "services",
                    "trading_system": "government_procurement",
                    "title_quote": doc.blocks[0]["text"],
                    "subject_categories": [{"code": "it_software", "evidence_quote": "智慧校园软件平台"}],
                    "lots": [{
                        "lot_key": "1",
                        "authorization_required": True,
                        "requirements": [{"kind": "qualification", "text_quote": "具备软件企业认定证书"}],
                        "conditions": {
                            "scope_quote": "全市中小学教学管理云平台建设",
                            "sme_policy_quote": "专门面向中小企业采购",
                        },
                        "deadlines": [],
                        "items": [],
                        "bid_results": [],
                    }],
                },
                status="ok",
                model=self.model,
                prompt_tokens=120,
                completion_tokens=60,
                latency_ms=200,
            )

    summary = clean_snapshots_with_llm(database, store, PACKS, EnrichProposer(), limit=5)
    assert summary.scanned == 1
    assert summary.cleaned == 1
    assert summary.errors == 0
    assert "lots.requirements" in summary.fields_added
    assert "lots.authorization_required" in summary.fields_added
    assert "lots.conditions" in summary.fields_added

    extractions = SqlExtractions(dsns["app"])
    try:
        rev = extractions.revision(summary.revisions[0])
        fact = rev.facts[0]
        assert fact["buyer"]["prov"]["method"] == "rule"
        assert fact["lots"][0]["authorization_required"] is True
        assert fact["lots"][0]["requirements"][0]["text"]["value"] == "具备软件企业认定证书"
        assert fact["lots"][0]["conditions"]["sme_policy"]["value"] == "专门面向中小企业采购"
    finally:
        extractions.close()


def test_slice2b_priority5_audit_diff_and_dev_prod_mode(cleaning_env, monkeypatch):
    from miaoqia.evidence.clean import _env_clean_mode, _env_daily_budget, _env_workers

    monkeypatch.setenv("MIAOQIA_LLM_CLEAN_MODE", "dev")
    monkeypatch.delenv("MIAOQIA_LLM_CLEAN_DAILY_TOKEN_BUDGET", raising=False)
    monkeypatch.delenv("MIAOQIA_LLM_CLEAN_WORKERS", raising=False)
    assert _env_clean_mode() == "dev" and _env_daily_budget("dev") == 2_000_000 and _env_workers("dev") == 4
    monkeypatch.setenv("MIAOQIA_LLM_CLEAN_MODE", "prod")
    assert _env_clean_mode() == "prod" and _env_daily_budget("prod") is None and _env_workers("prod") == 8
    monkeypatch.setenv("MIAOQIA_LLM_CLEAN_DAILY_TOKEN_BUDGET", "0")
    assert _env_daily_budget("prod") == 0

    database, store, pipeline, dsns = cleaning_env
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    snap = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:prio5-audit-1",
            media_type="text/html",
            raw="""<html><body>
              <h1>某三甲医院手术室信息化系统公开招标公告</h1>
              <p>采购人：某三甲医院</p>
              <p>预算金额：350万元</p>
              <p>质保期：原厂3年全免费质保</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/prio5-1",
        ),
    )
    assert len(snap.revisions) == 1

    class TieredProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "title_quote": doc.blocks[0]["text"],
                    "buyer_quote": "某三甲医院",
                    "budget_quote": "350万元",
                    "procurement_category": "services",
                    "trading_system": "government_procurement",
                    "subject_categories": [{"code": "it_software", "evidence_quote": "信息化系统"}],
                    "flexible_attributes": [{"key": "质保期", "value": "3年全免费质保", "evidence_quote": "原厂3年全免费质保"}],
                    "semantic_tags": [{"tag": "三甲医院", "evidence_quote": "某三甲医院"}, {"tag": "智慧医疗", "evidence_quote": "信息化系统"}],
                    "decision_brief": {"summary": "某三甲医院招标手术室信息化系统，预算350万元，含3年全保。", "evidence_quote": "预算金额：350万元"},
                    "lots": [{"lot_key": "1", "items": [], "requirements": [], "deadlines": [], "bid_results": []}],
                },
                status="ok",
                model=self.model,
                prompt_tokens=200,
                completion_tokens=90,
                reasoning_tokens=30,
                latency_ms=320,
            )

    summary = clean_snapshots_with_llm(database, store, PACKS, TieredProposer(), limit=5, mode="prod")
    assert summary.cleaned == 1
    assert summary.reasoning_tokens == 30
    assert set(summary.fields_added) >= {"flexible_attributes", "semantic_tags", "decision_brief"}

    stats = cleaning_stats(database)
    assert stats["total_reasoning_tokens"] == 30
    assert stats["by_mode"]["prod"]["count"] == 1
    assert stats["rule_llm_audit"]["agree"] >= 2
    assert stats["rule_llm_audit"]["llm_fill"] >= 1
    assert stats["verification_tiers"]["l2"]["accepted"] == 1
    assert stats["verification_tiers"]["l3"]["accepted"] == 3
    assert DEFAULT_CLEANER_VERSION == "proc.llm-cleaner@0.9.0"


def test_priority2_dirty_legacy_reclean_and_priority4_expanded_verticals(cleaning_env):
    """Dirty 0.4.0 auth_required rows get Priority 2 ahead of CT/Huawei Priority 4 and Priority 6."""
    from datetime import timedelta

    from miaoqia.evidence.application import cleaning as cleaning_mod
    from miaoqia.kernel import ids, reqctx

    database, store, pipeline, _ = cleaning_env
    base_time = datetime.now(timezone.utc) - timedelta(days=45)

    def _seed(key: str, title: str, *, obs_offset_h: int = 0) -> str:
        s = _ingest(
            database,
            pipeline,
            Artifact(
                source_id="ccgp-central",
                source_key=key,
                media_type="text/html",
                raw=f"<html><body><h1>{title}</h1><p>采购人：某测试医院</p></body></html>".encode("utf-8"),
                rights_tags=("public-official-review",),
                observed_at=base_time + timedelta(hours=obs_offset_h),
                source_url=f"https://example.gov.cn/{key}",
            ),
        )
        return s.snapshot_ref

    s_p6 = _seed("p6-backfill", "普通办公桌椅采购澄清公告", obs_offset_h=5)
    s_p4 = _seed("p4-ct", "高端CT及华为交换机采购项目中标结果公告", obs_offset_h=1)
    s_p4_old_award = _seed("p4-old-award", "普通物业服务中标结果公告", obs_offset_h=3)
    s_p2_auth = _seed("p2-auth", "某通勤班车采购项目招标公告", obs_offset_h=2)

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        for sid, fact in (
            (s_p6, {
                "id": "ntc_p6", "version": 1, "notice_type": "clarification",
                "title": {"value": "普通办公桌椅采购澄清公告"},
                "buyer": {"name_raw": "某测试医院"},
                "procurement_category": "goods", "trading_system": "government_procurement",
                "subject_categories": [{"category": {"code": "office_supplies"}}],
            }),
            (s_p4_old_award, {
                "id": "ntc_p4_old", "version": 1, "notice_type": "award",
                "title": {"value": "普通物业服务中标结果公告"},
                "buyer": {"name_raw": "某测试单位"},
                "procurement_category": "services", "trading_system": "government_procurement",
                "subject_categories": [{"category": {"code": "property_service"}}],
                "lots": [{"lot_key": "1", "bid_results": [{"id": "b0", "stage": "award", "bidder": {"name_raw": "丙公司"}}]}],
            }),
            (s_p4, {
                "id": "ntc_p4", "version": 1, "notice_type": "award",
                "title": {"value": "高端CT及华为交换机采购项目中标结果公告"},
                "buyer": {"name_raw": "某测试医院"},
                "procurement_category": "goods", "trading_system": "government_procurement",
                "subject_categories": [{"category": {"code": "it_software"}}],
                "lots": [{"lot_key": "1", "bid_results": [{"id": "b2", "stage": "award", "bidder": {"name_raw": "乙公司"}}]}],
            }),
            (s_p2_auth, {
                "id": "ntc_p2", "version": 1, "notice_type": "tender",
                "title": {"value": "某通勤班车采购项目招标公告"},
                "buyer": {"name_raw": "某测试医院"},
                "budget": {"value": "100000", "currency": "CNY"},
                "procurement_category": "services", "trading_system": "soe_procurement",
                "subject_categories": [{"category": {"code": "vehicles_fuel"}}],
                "decision_brief": {"summary": "旧版通勤班车误标授权摘要"},
                "semantic_tags": [{"tag": "班车"}],
                "lots": [{"lot_key": "1", "authorization_required": True, "items": [{"id": "i1", "name": {"value": "班车"}}]}],
            }),
        ):
            conn.execute(
                text("""
                    INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                    VALUES (:id, :sid, 'proc.llm-cleaner@0.4.0', 'INF-PROC', '0.1.0', CAST(:f AS jsonb), 'ok', '[]'::jsonb)
                """),
                {"id": ids.new("exr"), "sid": sid, "f": json.dumps([fact], ensure_ascii=False)},
            )

    with reqctx.use(reqctx.service(cleaning_mod.NAME)):
        claimed = cleaning_mod._claim_candidates(
            database,
            limit=4,
            cleaner_version=DEFAULT_CLEANER_VERSION,
            retry_errors=False,
            source_id=None,
            owner_id="test-owner",
            lease_ttl_seconds=60,
        )
    order = [(row[0], row[9]) for row in claimed]
    assert [sid for sid, _ in order] == [s_p2_auth, s_p4_old_award, s_p4, s_p6], order
    assert [prio for _, prio in order] == [2, 4, 4, 6], order


def test_slice3b_junk_winner_priority2_and_missing_search_keywords_claim(cleaning_env):
    from datetime import timedelta
    from miaoqia.evidence.application import cleaning as cleaning_mod
    from miaoqia.kernel import ids, reqctx

    database, store, pipeline, _ = cleaning_env
    base_time = datetime.now(timezone.utc) - timedelta(days=20)

    def _seed(key: str, title: str, offset_h: int) -> str:
        s = _ingest(
            database,
            pipeline,
            Artifact(
                source_id="ccgp-central",
                source_key=key,
                media_type="text/html",
                raw=f"<html><body><h1>{title}</h1></body></html>".encode("utf-8"),
                rights_tags=("public-official-review",),
                observed_at=base_time + timedelta(hours=offset_h),
                source_url=f"https://example.gov.cn/{key}",
            ),
        )
        return s.snapshot_ref

    s_junk = _seed("junk-award", "某工程施工中标结果公示", 1)
    s_060 = _seed("missing-kw-060", "某办公软件采购招标公告", 2)
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        for sid, ext, fact in (
            (s_junk, "proc.result-notice@0.1.0", {
                "id": "ntc_junk", "version": 1, "notice_type": "award",
                "title": {"value": "某工程施工中标结果公示"},
                "buyer": {"name_raw": "全椒县住建局"},
                "procurement_category": "works", "trading_system": "construction_bidding",
                "subject_categories": [{"category": {"code": "construction_engineering"}}],
                "decision_brief": {"summary": "摘要有中标公司"},
                "semantic_tags": [{"tag": "公开招标"}],
                "search_keywords": [{"keyword": "施工"}],
                "lots": [{"lot_key": "1", "bid_results": [{"id": "b1", "stage": "award", "bidder": {"name_raw": "名称"}}]}],
            }),
            (s_060, "proc.llm-cleaner@0.6.0", {
                "id": "ntc_060", "version": 1, "notice_type": "tender",
                "title": {"value": "某办公软件采购招标公告"},
                "buyer": {"name_raw": "某测试局"},
                "budget": {"value": "500000", "currency": "CNY"},
                "procurement_category": "goods", "trading_system": "government_procurement",
                "subject_categories": [{"category": {"code": "it_software"}}],
                "decision_brief": {"summary": "旧版0.6.0摘要"},
                "semantic_tags": [{"tag": "软件采购"}],
                "lots": [{"lot_key": "1", "items": [{"id": "i1", "name": {"value": "软件"}}]}],
            }),
        ):
            conn.execute(
                text("""
                    INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                    VALUES (:id, :sid, :ext, 'INF-PROC', '0.1.0', CAST(:f AS jsonb), 'ok', '[]'::jsonb)
                """),
                {"id": ids.new("exr"), "sid": sid, "ext": ext, "f": json.dumps([fact], ensure_ascii=False)},
            )

    with reqctx.use(reqctx.service(cleaning_mod.NAME)):
        claimed = cleaning_mod._claim_candidates(
            database,
            limit=5,
            cleaner_version=DEFAULT_CLEANER_VERSION,
            retry_errors=False,
            source_id=None,
            owner_id="test-owner",
            lease_ttl_seconds=60,
        )
    by_sid = {row[0]: row[9] for row in claimed}
    assert by_sid[s_junk] == 2
    assert by_sid[s_060] == 4


def test_slice4b_priority0_fast_lane_adaptive_effort_and_validation_label(cleaning_env):
    from datetime import timedelta
    from pydantic import BaseModel, ConfigDict, ValidationError
    from miaoqia.evidence.application import cleaning as cleaning_mod
    from miaoqia.evidence.infrastructure.llm_proposer import (
        OpenAICompatibleProposer,
        _sanitize_exception_label,
    )
    from miaoqia.kernel import ids, reqctx

    database, _, pipeline, _ = cleaning_env
    now_utc = datetime.now(timezone.utc)

    def _seed_at(key: str, title: str, obs_at: datetime) -> str:
        s = _ingest(
            database,
            pipeline,
            Artifact(
                source_id="ccgp-central",
                source_key=key,
                media_type="text/html",
                raw=f"<html><body><h1>{title}</h1></body></html>".encode("utf-8"),
                rights_tags=("public-official-review",),
                observed_at=obs_at,
                source_url=f"https://example.gov.cn/{key}",
            ),
        )
        return s.snapshot_ref

    s_stale_p1 = _seed_at("stale-p1", "历史未匹配采购需求说明", now_utc - timedelta(days=10))
    s_fresh_rule = _seed_at("fresh-rule", "近期医疗设备项目需求清单", now_utc - timedelta(hours=2))
    s_fresh_cleaned_old = _seed_at("fresh-060", "近期已用0.6.0清洗项目需求清单", now_utc - timedelta(hours=1))

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                VALUES (:id, :sid, :ext, 'INF-PROC', '0.1.0', CAST(:f AS jsonb), 'ok', '[]'::jsonb)
            """),
            {
                "id": ids.new("exr"),
                "sid": s_fresh_rule,
                "ext": "proc.tender-notice@0.5.3",
                "f": json.dumps([{
                    "id": "ntc_fresh_rule", "version": 1, "notice_type": "tender",
                    "title": {"value": "近期医疗设备招标公告"},
                    "buyer": {"name_raw": "某市医院"},
                    "budget": {"value": "1000000", "currency": "CNY"},
                    "procurement_category": "goods", "trading_system": "government_procurement",
                    "subject_categories": [{"category": {"code": "medical_equipment"}}],
                    "lots": [{"lot_key": "1", "items": [{"id": "i1", "name": {"value": "设备"}}]}],
                }], ensure_ascii=False),
            },
        )
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                VALUES (:id, :sid, :ext, 'INF-PROC', '0.1.0', CAST(:f AS jsonb), 'ok', '[]'::jsonb)
            """),
            {
                "id": ids.new("exr"),
                "sid": s_fresh_cleaned_old,
                "ext": "proc.llm-cleaner@0.6.0",
                "f": json.dumps([{
                    "id": "ntc_fresh_060", "version": 1, "notice_type": "tender",
                    "title": {"value": "近期已用0.6.0清洗公告"},
                    "buyer": {"name_raw": "某测试局"},
                    "budget": {"value": "500000", "currency": "CNY"},
                    "procurement_category": "goods", "trading_system": "government_procurement",
                    "subject_categories": [{"category": {"code": "it_software"}}],
                    "decision_brief": {"summary": "0.6.0摘要"},
                    "semantic_tags": [{"tag": "软件"}],
                    "lots": [{"lot_key": "1", "items": [{"id": "i1", "name": {"value": "软件"}}]}],
                }], ensure_ascii=False),
            },
        )

    with reqctx.use(reqctx.service(cleaning_mod.NAME)):
        claimed = cleaning_mod._claim_candidates(
            database,
            limit=5,
            cleaner_version=DEFAULT_CLEANER_VERSION,
            retry_errors=False,
            source_id=None,
            owner_id="test-owner",
            lease_ttl_seconds=60,
        )
    order = [(row[0], row[9]) for row in claimed]
    assert order[0] == (s_fresh_rule, 0), f"expected recent uncleaned snapshot in Priority 0 first: {order}"
    by_sid = dict(order)
    assert by_sid[s_stale_p1] == 1
    assert by_sid[s_fresh_cleaned_old] == 4  # already cleaned by proc.llm-cleaner@* -> never re-enters P0

    # Adaptive reasoning_effort='auto': sends 'low' for short simple docs, 'medium' for long or >=6-row tables.
    seen_efforts: list[str] = []

    class EffortHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw_req = self.rfile.read(length) if length > 0 else b"{}"
            seen_efforts.append(json.loads(raw_req.decode("utf-8"))["reasoning"]["effort"])
            payload = {
                "is_procurement_notice": False, "notice_type": None,
                "procurement_category": None, "trading_system": None, "method": None,
                "title_quote": None, "amendment_summary_quote": None,
                "notice_code_quote": None, "project_code_quote": None,
                "approval_code_quote": None, "funding_source_quote": None,
                "buyer_quote": None, "buyer_uscc_quote": None,
                "agency_quote": None, "agency_uscc_quote": None,
                "project_owner_quote": None, "project_owner_uscc_quote": None,
                "single_source_supplier_quote": None, "single_source_supplier_uscc_quote": None,
                "budget_quote": None, "max_price_quote": None, "award_amount_quote": None,
                "published_at_quote": None, "location_quote": None,
                "result_details_pending_quote": None,
                "contacts": [], "subject_categories": [], "flexible_attributes": [],
                "semantic_tags": [], "search_keywords": [], "decision_brief": None,
                "contract": None, "lots": [],
            }
            resp_obj = {
                "id": "resp_effort",
                "object": "response",
                "created_at": 1700000000,
                "model": "gpt-6.1-terra",
                "status": "completed",
                "output": [{
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": json.dumps(payload), "annotations": []}],
                }],
            }
            body = (
                f"event: response.created\ndata: {json.dumps({'type': 'response.created', 'sequence_number': 0, 'response': {**resp_obj, 'status': 'in_progress', 'output': []}})}\n\n"
                f"event: response.completed\ndata: {json.dumps({'type': 'response.completed', 'sequence_number': 1, 'response': resp_obj})}\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), EffortHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        proposer = OpenAICompatibleProposer(
            base_url=f"http://127.0.0.1:{srv.server_port}/v1",
            api_key="test-key",
            model="gpt-6.1-terra",
            timeout_seconds=10.0,
            reasoning_effort="auto",
            max_retries=0,
            min_interval_seconds=0.0,
        )
        short_doc = Document({
            "snapshot_ref": "snp_" + "B" * 26,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [{"index": 0, "kind": "heading", "text": "短公告标题"}],
        })
        long_doc = Document({
            "snapshot_ref": "snp_" + "C" * 26,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [{"index": 0, "kind": "paragraph", "text": "采购内容正文说明。" * 450}],
        })
        table_doc = Document({
            "snapshot_ref": "snp_" + "D" * 26,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [{
                "index": 0, "kind": "table",
                "rows": [[{"text": f"row-{i}"}] for i in range(6)],
            }],
        })
        assert proposer.propose_with_usage(short_doc).status == "ok"
        assert proposer.propose_with_usage(long_doc).status == "ok"
        assert proposer.propose_with_usage(table_doc).status == "ok"
        assert seen_efforts == ["low", "medium", "medium"]
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)

    # ValidationError label captures field path only without leaking raw document text.
    class _DummySchema(BaseModel):
        model_config = ConfigDict(extra="forbid")
        title_quote: str

    try:
        _DummySchema.model_validate({"title_quote": 12345})
    except ValidationError as exc:
        label = _sanitize_exception_label(exc)
        assert label == "ValidationError:title_quote"
        assert "12345" not in label


def test_llm_proposer_validation_error_bounded_retry_and_sanitized_logs(caplog):
    import logging
    from pydantic import BaseModel, ConfigDict, ValidationError
    from miaoqia.evidence.infrastructure.llm_proposer import (
        _sanitize_exception_label,
        _validation_error_diagnostic,
    )

    class _DummySchema(BaseModel):
        model_config = ConfigDict(extra="forbid")
        title_quote: str

    try:
        _DummySchema.model_validate_json("{SECRET_RAW_TEXT")
    except ValidationError as exc:
        assert _sanitize_exception_label(exc) == "ValidationError:json_invalid"
        schema_title, loc, err_type = _validation_error_diagnostic(exc)
        assert schema_title == "_DummySchema"
        assert loc == "root"
        assert err_type == "json_invalid"
        assert "SECRET_RAW_TEXT" not in schema_title + loc + err_type

    ok_payload = {
        "is_procurement_notice": False, "notice_type": None,
        "procurement_category": None, "trading_system": None, "method": None,
        "title_quote": None, "amendment_summary_quote": None,
        "notice_code_quote": None, "project_code_quote": None,
        "approval_code_quote": None, "funding_source_quote": None,
        "buyer_quote": None, "buyer_uscc_quote": None,
        "agency_quote": None, "agency_uscc_quote": None,
        "project_owner_quote": None, "project_owner_uscc_quote": None,
        "single_source_supplier_quote": None, "single_source_supplier_uscc_quote": None,
        "budget_quote": None, "max_price_quote": None, "award_amount_quote": None,
        "published_at_quote": None, "location_quote": None,
        "result_details_pending_quote": None,
        "contacts": [], "subject_categories": [], "flexible_attributes": [],
        "semantic_tags": [], "search_keywords": [], "decision_brief": None,
        "contract": None, "lots": [],
    }
    resp_ok = {
        "id": "resp_val_ok",
        "object": "response",
        "created_at": 1700000000,
        "model": "gpt-6.1-terra",
        "status": "completed",
        "output": [{
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": json.dumps(ok_payload), "annotations": []}],
        }],
    }
    state = {"calls": 0, "fail_until": 1}

    class ValidationHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(ln)
            state["calls"] += 1
            if state["calls"] <= state["fail_until"]:
                bad_resp = {
                    "id": "resp_val_ok",
                    "object": "response",
                    "created_at": 1700000000,
                    "model": "gpt-6.1-terra",
                    "status": "completed",
                    "output": [{
                        "id": "msg_bad",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": '{"truncated_SENSITIVE_LEAK": 1', "annotations": []}],
                    }],
                }
                body = (
                    f"event: response.created\ndata: {json.dumps({'type': 'response.created', 'sequence_number': 0, 'response': {**resp_ok, 'status': 'in_progress', 'output': []}})}\n\n"
                    f"event: response.completed\ndata: {json.dumps({'type': 'response.completed', 'sequence_number': 1, 'response': bad_resp})}\n\n"
                ).encode("utf-8")
            else:
                body = (
                    f"event: response.created\ndata: {json.dumps({'type': 'response.created', 'sequence_number': 0, 'response': {**resp_ok, 'status': 'in_progress', 'output': []}})}\n\n"
                    f"event: response.completed\ndata: {json.dumps({'type': 'response.completed', 'sequence_number': 1, 'response': resp_ok})}\n\n"
                ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), ValidationHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        doc = Document({
            "snapshot_ref": "snp_" + "E" * 26,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [{"index": 0, "kind": "heading", "text": "采购公告 SENSITIVE_DOC_BODY"}],
        })
        proposer = OpenAICompatibleProposer(
            base_url=f"http://127.0.0.1:{srv.server_port}/v1",
            api_key="secret-api-key",
            model="gpt-6.1-terra",
            timeout_seconds=10.0,
            reasoning_effort="low",
            max_retries=4,
            retry_backoff_seconds=0.0,
            min_interval_seconds=0.0,
        )
        with caplog.at_level(logging.WARNING, logger="miaoqia.evidence.llm_proposer"):
            out = proposer.propose_with_usage(doc)
        assert out.status == "ok"
        assert state["calls"] == 2
        assert any("responses stream validation error" in r.message and "last_event=response.created" in r.message for r in caplog.records)
        combined = "\n".join(r.message for r in caplog.records)
        assert "SENSITIVE_LEAK" not in combined
        assert "SENSITIVE_DOC_BODY" not in combined
        assert "secret-api-key" not in combined

        # Persistent ValidationError is bounded at min(2, max_retries) = 2 retries -> 3 total attempts.
        caplog.clear()
        state["calls"] = 0
        state["fail_until"] = 99
        out_err = proposer.propose_with_usage(doc)
        assert out_err.status == "error"
        assert out_err.error.startswith("ValidationError:")
        assert state["calls"] == 3
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def test_reextract_rule_upgrades_include_unmatched_and_cli_flags(cleaning_env, monkeypatch):
    from datetime import timedelta
    from miaoqia.evidence import clean as clean_cli
    from miaoqia.kernel import ids

    database, store, pipeline, _dsns = cleaning_env
    bare_pipeline = Pipeline(store, [])
    base_time = datetime(2026, 11, 22, 8, 0, tzinfo=timezone.utc)

    # 1) Unmatched 0-revision snapshot -> must be skipped when include_unmatched=False.
    snap_zero = _ingest(
        database,
        bare_pipeline,
        Artifact(
            source_id="bfjsjt-tender",
            source_key="notice:unmatched-zero",
            media_type="text/html",
            raw="""<html><body>
              <h1>三利房屋-测试物资集采任务 去报名</h1>
              <p>需求单位：新疆三利建筑有限责任公司->施工部</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=base_time,
            source_url="https://zb.bfjsjt.com/zero",
        ),
    )

    # 2) Snapshot having ONLY a proc.llm-cleaner@0.7.0 revision -> must ALSO be skipped when include_unmatched=False.
    snap_llm_only = _ingest(
        database,
        bare_pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:llm-only-skip",
            media_type="text/html",
            raw="<html><body><h1>系统维护公告</h1><p>停机维护。</p></body></html>".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=base_time + timedelta(minutes=1),
            source_url="https://example.gov.cn/llm-only",
        ),
    )

    # 3) Snapshot having an older deterministic rule extractor (proc.tender-notice@0.5.0) -> MUST be scanned & upgraded!
    snap_old_rule = _ingest(
        database,
        bare_pipeline,
        Artifact(
            source_id="bfjsjt-tender",
            source_key="notice:old-rule-upgrade",
            media_type="text/html",
            raw="""<html><body>
              <h1>三利房屋-胡杨河市老规则升级建设项目物资集采钢材任务 去报名</h1>
              <p>招标编号：CGRW-2026-009999</p>
              <p>需求单位：新疆三利建筑有限责任公司->物资部</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=base_time + timedelta(minutes=2),
            source_url="https://zb.bfjsjt.com/detail/999",
        ),
    )

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        for sid, extractor_ref, doc_key in (
            (snap_llm_only.snapshot_ref, "proc.llm-cleaner@0.7.0", "notice:llm-only-skip"),
            (snap_old_rule.snapshot_ref, "proc.tender-notice@0.5.0", "notice:old-rule-upgrade"),
        ):
            payload = {
                "info_domain": "INF-PROC",
                "notice_type": "tender",
                "title": {"value": f"占位标题-{doc_key}"},
            }
            conn.execute(
                text("""
                    INSERT INTO evd_extraction_revisions (
                        id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings
                    ) VALUES (
                        :id, :sid, :ext, 'INF-PROC', '0.1.0', CAST(:facts AS jsonb), 'ok', '[]'::jsonb
                    )
                """),
                {
                    "id": ids.new("exr"),
                    "sid": sid,
                    "ext": extractor_ref,
                    "facts": json.dumps([payload]),
                },
            )

    summary = reextract_rule_upgrades(database, store, pipeline, limit=20, include_unmatched=False)
    assert summary.scanned == 1
    assert summary.reextracted == 1
    assert summary.new_revisions == 1

    # Second run with include_unmatched=False immediately scans 0 snapshots!
    second = reextract_rule_upgrades(database, store, pipeline, limit=20, include_unmatched=False)
    assert second.scanned == 0
    assert second.reextracted == 0

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        zero_cnt = conn.execute(
            text("SELECT count(*) FROM evd_extraction_revisions WHERE snapshot_id = :sid"),
            {"sid": snap_zero.snapshot_ref},
        ).scalar_one()
        llm_only_exts = conn.execute(
            text("SELECT extractor FROM evd_extraction_revisions WHERE snapshot_id = :sid"),
            {"sid": snap_llm_only.snapshot_ref},
        ).scalars().all()
    assert zero_cnt == 0
    assert llm_only_exts == ["proc.llm-cleaner@0.7.0"]

    # CLI defaults include_unmatched=False and respects --include-unmatched.
    seen_flags: list[bool] = []
    monkeypatch.setenv("MIAOQIA_EVIDENCE_DB_DSN", _dsns["app"])
    monkeypatch.setenv("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR", str(store.root))
    monkeypatch.setattr(
        clean_cli,
        "reextract_rule_upgrades",
        lambda *_args, **kwargs: (seen_flags.append(bool(kwargs.get("include_unmatched"))), summary)[1],
    )
    assert clean_cli.main(["--reextract-rules", "--limit", "10"]) == 0
    assert clean_cli.main(["--reextract-rules", "--limit", "10", "--include-unmatched"]) == 0
    assert seen_flags == [False, True]


def test_clean_080_uses_rule_base_over_070_and_retracts_pure_llm_non_procurement(cleaning_env):
    """0.8.0 ignores prior LLM 0.7.0 hallucinations when a rule base exists, and supersedes pure-LLM non-proc snapshots cleanly."""
    from miaoqia.evidence.application import cleaning as cleaning_mod
    from miaoqia.kernel import ids, reqctx

    database, store, pipeline, _ = cleaning_env
    base_time = datetime(2026, 11, 20, tzinfo=timezone.utc)

    # Case A: snapshot with BOTH deterministic rule revision (0.5.4) and polluted 0.7.0 LLM revision
    s_rule_and_070 = _ingest(
        database,
        bare_pipeline := pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:rule-plus-070",
            media_type="text/html",
            raw=(
                "<html><body>"
                "<h1>某医院HIS系统及核心机房运维项目招标公告</h1>"
                "<p>采购人：某市第一人民医院</p>"
                "<p>发布日期：2026-11-20</p>"
                "<p>项目预算：200万元。</p>"
                "</body></html>"
            ).encode("utf-8"),
            rights_tags=("public:ccgp-central",),
            observed_at=base_time,
            source_url="https://example.gov.cn/rule-plus-070",
        ),
    )

    # Case B: pure-LLM 0.7.0 snapshot with NO rule revision, now judged non_procurement by 0.8.0
    bare_no_ext = Pipeline(store, [])
    s_pure_070 = _ingest(
        database,
        bare_no_ext,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:pure-070-nonproc",
            media_type="text/html",
            raw="<html><body><h1>系统停机维护通知</h1><p>今晚升级维护。</p></body></html>".encode("utf-8"),
            rights_tags=("public:ccgp-central",),
            observed_at=base_time,
            source_url="https://example.gov.cn/pure-070-nonproc",
        ),
    )

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        # Pollute s_rule_and_070 with a 0.7.0 LLM revision containing legacy medical_equipment bleed
        ev_rows = conn.execute(
            text("SELECT id, snapshot_id, pipeline_version, locator, quote_hash FROM evd_evidence_refs WHERE snapshot_id = :s"),
            {"s": s_rule_and_070.snapshot_ref},
        ).all()
        title_ev = ev_rows[0][0]
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                VALUES (:id, :sid, 'proc.llm-cleaner@0.7.0', 'INF-PROC', '1.10.9', CAST(:facts AS jsonb), 'ok', '[]'::jsonb)
            """),
            {
                "id": ids.new("exr"),
                "sid": s_rule_and_070.snapshot_ref,
                "facts": json.dumps([{
                    "notice_type": "tender",
                    "title": {"value": "某医院HIS系统及核心机房运维项目招标公告", "prov": {"evidence_ref": title_ev, "method": "rule", "confidence": 1.0, "extractor": "proc.tender-notice@0.5.4"}},
                    "buyer": {"name_raw": "某市第一人民医院", "prov": {"evidence_ref": title_ev, "method": "model", "confidence": 0.9, "extractor": "proc.llm-cleaner@0.7.0"}},
                    "subject_categories": [
                        {"category": {"scheme": "miaoqia:procurement-subject", "scheme_version": "1.0.0", "code": "medical_equipment", "confidence": 0.8}, "prov": {"evidence_ref": title_ev, "method": "model", "confidence": 0.8, "extractor": "proc.llm-cleaner@0.7.0"}, "scope": "notice_subject", "source_field": "/title/value"},
                    ],
                }], ensure_ascii=False),
            },
        )
        # Seed s_pure_070 with ONLY a 0.7.0 revision (status='suspect' or missing key field so claim picks it up, OR missing decision_brief -> priority 4)
        p_ev = ids.new("ev")
        conn.execute(
            text("""
                INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                VALUES (:id, :sid, 'doc.html@1.0.0', CAST(:loc AS jsonb), :qh)
            """),
            {"id": p_ev, "sid": s_pure_070.snapshot_ref, "loc": json.dumps({"block": 0, "char_start": 0, "char_end": 8}), "qh": "sha256:" + "0" * 64},
        )
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                VALUES (:id, :sid, 'proc.llm-cleaner@0.7.0', 'INF-PROC', '1.10.9', CAST(:facts AS jsonb), 'warning', CAST(:warn AS jsonb))
            """),
            {
                "id": ids.new("exr"),
                "sid": s_pure_070.snapshot_ref,
                "facts": json.dumps([{
                    "notice_type": "tender",
                    "title": {"value": "系统停机维护通知", "prov": {"evidence_ref": p_ev, "method": "model", "confidence": 0.8, "extractor": "proc.llm-cleaner@0.7.0"}},
                }], ensure_ascii=False),
                "warn": json.dumps([{"code": "MISSING_KEY_FIELD", "field_path": "/buyer", "message": "missing"}]),
            },
        )

    def _wave4_proposer(doc):
        t = doc.blocks[0]["text"]
        if "系统停机维护通知" in t:
            return {"is_procurement_notice": False, "non_procurement": True}
        return {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": "某医院HIS系统及核心机房运维项目招标公告",
            "buyer_quote": "某市第一人民医院",
            "procurement_category": "services",
            "trading_system": "government_procurement",
            "subject_categories": [
                {"code": "it_software", "evidence_quote": "HIS系统及核心机房运维项目"},
                {"code": "medical_equipment", "evidence_quote": "某医院HIS系统及核心机房运维项目招标公告"},
            ],
            "decision_brief": {"summary": "某市第一人民医院招标HIS系统及核心机房运维项目，预算200万元。", "evidence_quote": "某医院HIS系统及核心机房运维项目招标公告"},
            "search_keywords": [{"keyword": "HIS", "evidence_quote": "HIS系统及核心机房运维项目"}],
        }

    summary = clean_snapshots_with_llm(
        database, store, PACKS, _wave4_proposer, limit=10, mode="prod", cleaner_version="proc.llm-cleaner@0.9.0"
    )
    assert summary.cleaned == 1
    assert summary.non_procurement == 1

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        # Check Case A: 0.9.0 superseded 0.7.0 cleanly, pruned medical_equipment, kept rule base + it_software
        rev_a = conn.execute(
            text("SELECT extractor, facts, quality_status FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY created_at DESC, id DESC LIMIT 1"),
            {"s": s_rule_and_070.snapshot_ref},
        ).one()
        assert rev_a[0] == "proc.llm-cleaner@0.9.0"
        codes_a = [sc["category"]["code"] for sc in rev_a[1][0]["subject_categories"]]
        assert "medical_equipment" not in codes_a and "it_software" in codes_a

        # Check Case B: 0.9.0 superseded pure-0.7.0 non-procurement with facts=[], quality_status='suspect'
        rev_b = conn.execute(
            text("SELECT extractor, facts, quality_status FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY created_at DESC, id DESC LIMIT 1"),
            {"s": s_pure_070.snapshot_ref},
        ).one()
        assert rev_b[0] == "proc.llm-cleaner@0.9.0"
        assert rev_b[1] == []
        assert rev_b[2] == "suspect"
        assert cleaning_mod.DEFAULT_CLEANER_VERSION == "proc.llm-cleaner@0.9.0"


def test_wave6_restore_llm_overlays_zero_tokens_and_cli(cleaning_env, monkeypatch):
    """Wave 6-0: zero-token restore_llm_overlays recovers overwritten @0.6.0 model fields without re-importing rule junk."""
    from miaoqia.evidence import clean as clean_cli
    from miaoqia.evidence.application import cleaning as cleaning_mod
    from miaoqia.evidence.application.cleaning import reextract_rule_upgrades, restore_llm_overlays
    from miaoqia.evidence.application.pipeline import Artifact, Pipeline
    from miaoqia.evidence.extensions import packs as ext_packs
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.validation import evidence_links

    database, store, pipeline, dsns = cleaning_env
    html = (
        "<html><body>"
        "<h1>合肥市某智慧安防改造项目中标结果公告</h1>"
        "<p>采购人：合肥市公安局  项目编号：HF-2026-W6</p>"
        "<p>预算金额：3000000元</p>"
        "<p>中标人：中电科数字科技有限公司</p>"
        "</body></html>"
    )
    art = Artifact(
        source_id="anhui-ggzy-construction",
        source_key="notice:wave6-overlay",
        media_type="text/html",
        raw=html.encode("utf-8"),
        rights_tags=("public:anhui-ggzy-construction",),
        observed_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    pipeline = Pipeline(store, ext_packs.load(PACKS))
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing = pipeline.ingest(conn, art)
    sid = ing.snapshot_ref

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        doc_ref = conn.execute(text("SELECT document_ref FROM evd_snapshots WHERE id = :s"), {"s": sid}).scalar_one()
        doc_dict = json.loads(store.get(doc_ref).decode("utf-8"))
        doc_dict["snapshot_ref"] = sid
        doc = Document(doc_dict)

        # Simulate historical 0.6.0 revision: valid model decision_brief + poisoned legacy 0.2.1 agency ("名称：毒化")
        r_old = conn.execute(
            text("SELECT id, facts, created_at FROM evd_extraction_revisions WHERE snapshot_id = :s"), {"s": sid}
        ).one()
        ev_refs = conn.execute(text("SELECT id FROM evd_evidence_refs WHERE snapshot_id = :s"), {"s": sid}).scalars().all()
        base_f = copy.deepcopy(r_old[1][0])
        mctx = ExtractionContext(doc, "proc.llm-cleaner@0.6.0")
        brief_span = doc.block_span(0)
        brief_field = {
            "summary": "合肥市公安局招标智慧安防改造项目，预算300万元。",
            "prov": mctx.prov(brief_span, confidence=0.85, method="model"),
        }
        hist_llm = copy.deepcopy(base_f)
        hist_llm["decision_brief"] = brief_field
        hist_llm["agency"] = {
            "name_raw": "名称：毒化代理机构",
            "prov": {"evidence_ref": ev_refs[0], "method": "rule", "confidence": 0.9, "extractor": "proc.result-notice@0.2.1"},
        }
        for ref in mctx.evidence.values():
            conn.execute(
                text("INSERT INTO evd_evidence_refs VALUES (:i, :s, :p, CAST(:l AS jsonb), :q) ON CONFLICT (id) DO NOTHING"),
                {"i": ref["id"], "s": ref["snapshot_ref"], "p": ref["pipeline_version"], "l": json.dumps(ref["locator"]), "q": ref["quote_hash"]},
            )
        conn.execute(
            text("INSERT INTO evd_extraction_revisions VALUES ('exr_' || repeat('A', 26), :s, 'proc.llm-cleaner@0.6.0', 'INF-PROC', '1.10.10', CAST(:f AS jsonb), 'ok', '[]'::jsonb, :ts)"),
            {"s": sid, "f": json.dumps([hist_llm], ensure_ascii=False), "ts": r_old[2] + timedelta(milliseconds=1)},
        )
        # Newer rule upgrade proc.result-notice@0.2.3 then overwrote latest_rev without decision_brief!
        rule_v2 = copy.deepcopy(base_f)
        rule_v2.pop("decision_brief", None)
        conn.execute(
            text("INSERT INTO evd_extraction_revisions VALUES ('exr_' || repeat('B', 26), :s, 'proc.result-notice@0.2.3-sim', 'INF-PROC', '1.10.10', CAST(:f AS jsonb), 'ok', '[]'::jsonb, :ts)"),
            {"s": sid, "f": json.dumps([rule_v2], ensure_ascii=False), "ts": r_old[2] + timedelta(milliseconds=2)},
        )

    time.sleep(0.02)
    # Restore at zero tokens via restore_llm_overlays
    res = restore_llm_overlays(database, store, PACKS, limit=10)
    assert res.scanned == 1 and res.restored == 1 and res.errors == 0
    # Second run is completely idempotent via evd_cleaning_runs / revision uniqueness
    res2 = restore_llm_overlays(database, store, PACKS, limit=10)
    assert res2.scanned == 0 and res2.restored == 0

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        latest = conn.execute(
            text("SELECT extractor, facts FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY created_at DESC, id DESC LIMIT 1"),
            {"s": sid},
        ).one()
        assert latest[0] == "proc.llm-cleaner@0.7.1"
        lf = latest[1][0]
        assert lf["decision_brief"]["summary"] == "合肥市公安局招标智慧安防改造项目，预算300万元。"
        assert "agency" not in lf  # Legacy rule junk must NOT be re-imported!
        stored_refs = set(conn.execute(text("SELECT id FROM evd_evidence_refs WHERE snapshot_id = :s"), {"s": sid}).scalars().all())
        assert {ref for _, ref in evidence_links([lf])} <= stored_refs
        cr = conn.execute(
            text("SELECT status, prompt_tokens, completion_tokens FROM evd_cleaning_runs WHERE snapshot_id = :s AND cleaner_version = 'proc.llm-cleaner@0.7.1'"),
            {"s": sid},
        ).one()
        assert tuple(cr) == ("cleaned", 0, 0)

    # CLI wiring smoke check (--restore-overlays without LLM env vars + --snapshot-ids allowlist)
    monkeypatch.setenv("MIAOQIA_EVIDENCE_DB_DSN", dsns["owner"])
    monkeypatch.setenv("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR", str(store.root))
    monkeypatch.setenv("MIAOQIA_PACKS_DIR", str(PACKS))
    assert clean_cli.main(["--restore-overlays", "--packs", str(PACKS), "--snapshot-ids", sid, "--limit", "5"]) == 0
    assert clean_cli.main(["--restore-overlays", "--packs", str(PACKS), "--snapshot-ids", "", "--limit", "5"]) == 0
    assert reextract_rule_upgrades(database, store, pipeline, snapshot_ids=[sid], limit=5).scanned == 0


def test_wave7b_reextract_rule_upgrades_auto_preserves_llm_overlay(cleaning_env):
    """Wave 7B: reextract_rule_upgrades auto-preserves prior proc.llm-cleaner@* overlay with semver bump & post-rule ts."""
    from miaoqia.evidence.application.cleaning import reextract_rule_upgrades
    from miaoqia.evidence.application.pipeline import Artifact, Pipeline
    from miaoqia.evidence.extensions import packs as ext_packs
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.validation import evidence_links

    database, store, _, _ = cleaning_env
    html = (
        "<html><body>"
        "<h1>某机关物业保安服务采购中标结果公告</h1>"
        "<p>采购人：某市机关事务管理局  项目编号：HN-2026-W7-OVER</p>"
        "<p>中标人：某安保服务有限公司  中标金额：800000元</p>"
        "<p>代理服务收费金额：51,800.00元</p>"
        "</body></html>"
    )
    art = Artifact(
        source_id="anhui-ggzy-construction",
        source_key="notice:wave7b-auto-preserve",
        media_type="text/html",
        raw=html.encode("utf-8"),
        rights_tags=("public:anhui-ggzy-construction",),
        observed_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
    )
    bare_pipeline = Pipeline(store, [])
    pipeline = Pipeline(store, ext_packs.load(PACKS))
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing = bare_pipeline.ingest(conn, art)
    sid = ing.snapshot_ref

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        doc_ref = conn.execute(text("SELECT document_ref FROM evd_snapshots WHERE id = :s"), {"s": sid}).scalar_one()
        doc_dict = json.loads(store.get(doc_ref).decode("utf-8"))
        doc_dict["snapshot_ref"] = sid
        doc = Document(doc_dict)

        rctx = ExtractionContext(doc, "proc.result-notice@0.2.1")
        hist_rule_fact = {
            "notice_type": "award",
            "title": rctx.text(doc.block_span(0), method="rule"),
            "lots": [{"lot_key": "1"}],
        }
        mctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
        hist_llm = copy.deepcopy(hist_rule_fact)
        hist_llm["decision_brief"] = {
            "summary": "机关事务管理局保安服务中标，成交80万元。",
            "prov": mctx.prov(doc.block_span(0), confidence=0.88, method="model"),
        }
        hist_llm["subject_categories"] = [
            {
                "category": {"scheme": "miaoqia:procurement-subject", "scheme_version": "1.0.0", "code": "security_weak_current"},
                "prov": mctx.prov(doc.block_span(0), confidence=0.8, method="model"),
            },
            {
                "category": {"scheme": "miaoqia:procurement-subject", "scheme_version": "1.0.0", "code": "property_service"},
                "prov": mctx.prov(doc.block_span(0), confidence=0.9, method="model"),
            },
        ]
        for ref in [*rctx.evidence.values(), *mctx.evidence.values()]:
            conn.execute(
                text("INSERT INTO evd_evidence_refs VALUES (:i, :s, :p, CAST(:l AS jsonb), :q) ON CONFLICT (id) DO NOTHING"),
                {"i": ref["id"], "s": ref["snapshot_ref"], "p": ref["pipeline_version"], "l": json.dumps(ref["locator"]), "q": ref["quote_hash"]},
            )
        t0 = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)
        conn.execute(
            text("INSERT INTO evd_extraction_revisions VALUES ('exr_' || repeat('C', 26), :s, 'proc.result-notice@0.2.1', 'INF-PROC', '1.10.10', CAST(:f AS jsonb), 'ok', '[]'::jsonb, :ts)"),
            {"s": sid, "f": json.dumps([hist_rule_fact], ensure_ascii=False), "ts": t0},
        )
        conn.execute(
            text("INSERT INTO evd_extraction_revisions VALUES ('exr_' || repeat('D', 26), :s, 'proc.llm-cleaner@0.8.0', 'INF-PROC', '1.10.10', CAST(:f AS jsonb), 'ok', '[]'::jsonb, :ts)"),
            {"s": sid, "f": json.dumps([hist_llm], ensure_ascii=False), "ts": t0 + timedelta(milliseconds=1)},
        )

    res = reextract_rule_upgrades(database, store, pipeline, packs_dir=PACKS, snapshot_ids=[sid], limit=10)
    assert res.scanned == 1 and res.reextracted == 1 and res.errors == 0

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        rows = conn.execute(
            text("SELECT extractor, facts, created_at FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY created_at DESC, id DESC LIMIT 2"),
            {"s": sid},
        ).all()
        assert rows[0][0] == "proc.llm-cleaner@0.9.1"
        assert rows[0][2] > rows[1][2]
        lf = rows[0][1][0]
        assert lf["decision_brief"]["summary"] == "机关事务管理局保安服务中标，成交80万元。"
        assert [sc["category"]["code"] for sc in lf["subject_categories"]] == ["property_service"]
        stored_refs = set(conn.execute(text("SELECT id FROM evd_evidence_refs WHERE snapshot_id = :s"), {"s": sid}).scalars().all())
        assert {ref for _, ref in evidence_links([lf])} <= stored_refs

    # Negative check: if latest proc.llm-cleaner@* row is a suspect retraction (facts=[]), older valid overlay must NOT resurrect
    art_ret = Artifact(
        source_id="anhui-ggzy-construction",
        source_key="notice:wave7b-retract-no-resurrect",
        media_type="text/html",
        raw=html.encode("utf-8"),
        rights_tags=("public:anhui-ggzy-construction",),
        observed_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
    )
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        sid_ret = bare_pipeline.ingest(conn, art_ret).snapshot_ref
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        doc_ref2 = conn.execute(text("SELECT document_ref FROM evd_snapshots WHERE id = :s"), {"s": sid_ret}).scalar_one()
        doc_dict2 = json.loads(store.get(doc_ref2).decode("utf-8"))
        doc_dict2["snapshot_ref"] = sid_ret
        doc2 = Document(doc_dict2)
        rctx2 = ExtractionContext(doc2, "proc.result-notice@0.2.1")
        base2 = {"notice_type": "award", "title": rctx2.text(doc2.block_span(0), method="rule"), "lots": [{"lot_key": "1"}]}
        mctx2 = ExtractionContext(doc2, "proc.llm-cleaner@0.7.0")
        old_llm = copy.deepcopy(base2)
        old_llm["decision_brief"] = {"summary": "不应复活的旧摘要。", "prov": mctx2.prov(doc2.block_span(0), confidence=0.88, method="model")}
        for ref in [*rctx2.evidence.values(), *mctx2.evidence.values()]:
            conn.execute(
                text("INSERT INTO evd_evidence_refs VALUES (:i, :s, :p, CAST(:l AS jsonb), :q) ON CONFLICT (id) DO NOTHING"),
                {"i": ref["id"], "s": ref["snapshot_ref"], "p": ref["pipeline_version"], "l": json.dumps(ref["locator"]), "q": ref["quote_hash"]},
            )
        t1 = datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)
        conn.execute(
            text("INSERT INTO evd_extraction_revisions VALUES ('exr_' || repeat('E', 26), :s, 'proc.result-notice@0.2.1', 'INF-PROC', '1.10.10', CAST(:f AS jsonb), 'ok', '[]'::jsonb, :ts)"),
            {"s": sid_ret, "f": json.dumps([base2], ensure_ascii=False), "ts": t1},
        )
        conn.execute(
            text("INSERT INTO evd_extraction_revisions VALUES ('exr_' || repeat('F', 26), :s, 'proc.llm-cleaner@0.7.0', 'INF-PROC', '1.10.10', CAST(:f AS jsonb), 'ok', '[]'::jsonb, :ts)"),
            {"s": sid_ret, "f": json.dumps([old_llm], ensure_ascii=False), "ts": t1 + timedelta(milliseconds=1)},
        )
        conn.execute(
            text("INSERT INTO evd_extraction_revisions VALUES ('exr_' || repeat('G', 26), :s, 'proc.llm-cleaner@0.8.0', 'INF-PROC', '1.10.10', '[]'::jsonb, 'suspect', '[]'::jsonb, :ts)"),
            {"s": sid_ret, "ts": t1 + timedelta(milliseconds=2)},
        )
    res_ret = reextract_rule_upgrades(database, store, pipeline, packs_dir=PACKS, snapshot_ids=[sid_ret], limit=10)
    assert res_ret.scanned == 1 and res_ret.reextracted == 1 and res_ret.errors == 0
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        latest_ret = conn.execute(
            text("SELECT extractor, facts FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY created_at DESC, id DESC LIMIT 1"),
            {"s": sid_ret},
        ).one()
        assert not latest_ret[0].startswith("proc.llm-cleaner@")
        assert "decision_brief" not in latest_ret[1][0]


def test_wave18c_reextract_legacy_snapshots_with_snapshot_ids_and_national_adapter(cleaning_env):
    from datetime import date

    database, store, pipeline, _dsns = cleaning_env
    html = (
        "<html><head><title>某某设备采购中标结果公告</title></head>"
        "<body><h1>某某设备采购中标结果公告</h1>"
        "<p>采购人：某机构  中标金额：120万元</p>"
        "<script>var myareaId = '140000';</script>"
        "</body></html>"
    )
    raw = html.encode("utf-8")
    stale_html = (
        "<html><head><title>某某设备采购中标结果公告</title></head>"
        "<body><h1>某某设备采购中标结果公告</h1>"
        "<p>采购人：某机构  中标金额：120万元</p>"
        "<script>var myareaId = '140000';</script>"
        "<p>信息来源地区：山西省</p>"
        "</body></html>"
    )
    stale_doc = html_to_document(
        stale_html, "snp_" + "0" * 26, "https://www.ggzy.gov.cn/information/deal/html/a/610726/1", pipeline_version="doc.html@1.0.0"
    )
    pub_date = date(2026, 12, 1)
    first = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="national-public-resources",
            source_key="national:wave18c-myarea",
            media_type="text/html",
            raw=raw,
            rights_tags=("public:national-public-resources",),
            observed_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            source_url="https://www.ggzy.gov.cn/information/deal/html/a/610726/1",
            published_on=pub_date,
            normalized=stale_doc,
        ),
    )
    sid = first.snapshot_ref
    adapters = packs.load_documents(PACKS)

    res1 = reextract_legacy_snapshots(
        database,
        store,
        pipeline,
        adapters,
        source_id="national-public-resources",
        snapshot_ids=[sid],
        limit=10,
    )
    assert res1.scanned == 1
    assert res1.reextracted == 1
    assert res1.errors == 0

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        snap_row = conn.execute(
            text("""
                SELECT id, seq, published_on, pipeline_version FROM evd_snapshots
                WHERE source_id = 'national-public-resources' AND source_key = 'national:wave18c-myarea'
                ORDER BY seq DESC LIMIT 1
            """)
        ).one()
        latest_sid, seq, snap_pub, pipe_ver = snap_row
        assert seq == 2
        assert latest_sid != sid
        assert snap_pub == pub_date
        assert pipe_ver == "doc.html@1.0.0"

        rev = conn.execute(
            text("SELECT facts FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY created_at DESC, id DESC LIMIT 1"),
            {"s": latest_sid},
        ).scalar_one()
        fact = rev[0]
        assert fact["location"]["code"] == "610726"
        ev_id = fact["location"]["prov"]["evidence_ref"]
        assert ev_id.startswith("ev_")
        stored_refs = set(conn.execute(text("SELECT id FROM evd_evidence_refs WHERE snapshot_id = :s"), {"s": latest_sid}).scalars().all())
        assert ev_id in stored_refs

    # Superseded seq=1 snapshot_id is ignored after latest seq=2 exists; replaying latest_sid is idempotent.
    res_old = reextract_legacy_snapshots(
        database,
        store,
        pipeline,
        adapters,
        source_id="national-public-resources",
        snapshot_ids=[sid],
        limit=10,
    )
    assert res_old.scanned == 0
    assert res_old.reextracted == 0
    assert res_old.errors == 0

    res2 = reextract_legacy_snapshots(
        database,
        store,
        pipeline,
        adapters,
        source_id="national-public-resources",
        snapshot_ids=[latest_sid],
        limit=10,
    )
    assert res2.scanned == 1
    assert res2.reextracted == 0
    assert res2.errors == 0
    assert res2.new_revisions == 0


def test_c1_reextract_rule_upgrades_skips_unchanged_and_supports_notice_types(cleaning_env, monkeypatch):
    """P1 #3(e): Incremental re-derivation skips unchanged rule outputs, records checkpoint, and honors --force-all/--notice-types."""
    from miaoqia.evidence import clean as clean_cli
    from miaoqia.evidence.application.cleaning import reextract_rule_upgrades
    from miaoqia.evidence.application.pipeline import Artifact, Pipeline

    database, store, pipeline, dsns = cleaning_env
    obs_ts = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
    art = Artifact(
        source_id="bfjsjt-tender",
        source_key="notice:c1-incremental-1",
        media_type="text/html",
        raw="""<html><body>
          <h1>三利房屋-胡杨河市派出所建设项目物资集采辅材任务 去报名</h1>
          <p>招标编号：CGRW-2026-006969</p>
          <p>需求单位：新疆三利建筑有限责任公司->房屋施工部</p>
        </body></html>""".encode("utf-8"),
        rights_tags=("public-official-review",),
        observed_at=obs_ts,
        source_url="https://zb.bfjsjt.com/detail/c1-inc",
    )
    snap = _ingest(database, pipeline, art)
    sid = snap.snapshot_ref

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        rev_row = conn.execute(
            text("SELECT id, extractor FROM evd_extraction_revisions WHERE snapshot_id = :s"),
            {"s": sid},
        ).one()
        orig_rev_id, cur_ext = rev_row
        old_ext = cur_ext.split("@", 1)[0] + "@0.0.1-prev"
        outbox_before = int(conn.execute(text("SELECT count(*) FROM kernel_outbox")).scalar_one())

    with psycopg.connect(dsns["owner"]) as oc:
        oc.execute("ALTER TABLE evd_extraction_revisions DISABLE TRIGGER evd_extraction_revisions_immutable")
        oc.execute("UPDATE evd_extraction_revisions SET extractor = %s WHERE id = %s", (old_ext, orig_rev_id))
        oc.execute("ALTER TABLE evd_extraction_revisions ENABLE TRIGGER evd_extraction_revisions_immutable")
        oc.commit()

    # notice_types filter ('award') skips tender snapshot cleanly
    filtered = reextract_rule_upgrades(database, store, pipeline, snapshot_ids=[sid], notice_types=("award",), limit=10)
    assert filtered.scanned == 0 and filtered.reextracted == 0

    # 1) Incremental mode: semantic output matches prior same-family revision -> skip revision insert & record checkpoint
    inc = reextract_rule_upgrades(database, store, pipeline, snapshot_ids=[sid], limit=10)
    assert inc.scanned == 1
    assert inc.reextracted == 0
    assert inc.new_revisions == 0
    assert inc.unchanged == 1
    assert inc.errors == 0

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        revs = conn.execute(
            text("SELECT extractor FROM evd_extraction_revisions WHERE snapshot_id = :s"),
            {"s": sid},
        ).scalars().all()
        assert revs == [old_ext]
        outbox_after = int(conn.execute(text("SELECT count(*) FROM kernel_outbox")).scalar_one())
        assert outbox_after == outbox_before
        cr_status = conn.execute(
            text("SELECT status FROM evd_cleaning_runs WHERE snapshot_id = :s AND cleaner_version = :v"),
            {"s": sid, "v": cur_ext},
        ).scalar_one()
        assert cr_status == "unchanged"

    # 2) Second incremental run skips immediately in SQL (0 scanned!)
    inc2 = reextract_rule_upgrades(database, store, pipeline, snapshot_ids=[sid], limit=10)
    assert inc2.scanned == 0 and inc2.unchanged == 0 and inc2.reextracted == 0

    # 3) only_if_changed=False (--force-all) bypasses checkpoint & unchanged guard and persists new revision
    forced = reextract_rule_upgrades(database, store, pipeline, snapshot_ids=[sid], only_if_changed=False, limit=10)
    assert forced.scanned == 1 and forced.reextracted == 1 and forced.new_revisions == 1

    # 4) CLI --force-all & --notice-types wiring
    captured: list[tuple[bool, list[str] | None]] = []
    monkeypatch.setenv("MIAOQIA_EVIDENCE_DB_DSN", dsns["app"])
    monkeypatch.setenv("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR", str(store.root))
    monkeypatch.setattr(
        clean_cli,
        "reextract_rule_upgrades",
        lambda *_a, **kw: (captured.append((bool(kw.get("only_if_changed")), list(kw.get("notice_types") or []))), inc)[1],
    )
    assert clean_cli.main(["--reextract-rules", "--force-all", "--notice-types", "award,contract"]) == 0
    assert captured == [(False, ["award", "contract"])]


def test_reextract_advisory_lock_skips_concurrently_locked_snapshot(cleaning_env):
    """P0-3: pg_try_advisory_xact_lock skips concurrently locked snapshots in both reextract paths cleanly."""
    from miaoqia.evidence.application.cleaning import reextract_legacy_snapshots, reextract_rule_upgrades

    database, store, pipeline, dsns = cleaning_env
    obs_ts = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
    art = Artifact(
        source_id="bfjsjt-tender",
        source_key="k-lock-test",
        media_type="text/html",
        raw=(
            "<html><body><h1>并发锁测试项目招标公告</h1>"
            "<p>招标编号：AH-LOCK-2026</p>"
            "<p>需求单位：合肥市某单位</p>"
            "<p>预算金额：100万元</p>"
            "</body></html>"
        ).encode("utf-8"),
        rights_tags=("public-official-review",),
        observed_at=obs_ts,
        source_url="https://zb.bfjsjt.com/detail/lock-test",
    )
    snap = _ingest(database, pipeline, art)
    sid = snap.snapshot_ref
    with psycopg.connect(dsns["app"]) as ac:
        orig_rev_id, cur_ext = ac.execute(
            "SELECT id, extractor FROM evd_extraction_revisions WHERE snapshot_id = %s",
            (sid,),
        ).fetchone()
        revs_before = 1
    old_ext = cur_ext.split("@", 1)[0] + "@0.0.1-prev"
    with psycopg.connect(dsns["owner"]) as oc:
        oc.execute("ALTER TABLE evd_extraction_revisions DISABLE TRIGGER evd_extraction_revisions_immutable")
        oc.execute("UPDATE evd_extraction_revisions SET extractor = %s WHERE id = %s", (old_ext, orig_rev_id))
        oc.execute("ALTER TABLE evd_extraction_revisions ENABLE TRIGGER evd_extraction_revisions_immutable")
        oc.commit()

    # Hold session-level advisory lock with the exact (hashtext('evd:reextract'), hashtext(sid)) key pair
    with psycopg.connect(dsns["app"], autocommit=True) as locker:
        locker.execute("SELECT pg_advisory_lock(hashtext('evd:reextract'), hashtext(%s))", (sid,))
        try:
            leg = reextract_legacy_snapshots(database, store, pipeline, {}, snapshot_ids=[sid], limit=10)
            assert leg.errors == 0
            assert leg.new_revisions == 0
            assert leg.skipped >= 1

            rul = reextract_rule_upgrades(database, store, pipeline, snapshot_ids=[sid], only_if_changed=False, limit=10)
            assert rul.scanned == 1
            assert rul.errors == 0
            assert rul.new_revisions == 0
            assert rul.skipped >= 1
        finally:
            locker.execute("SELECT pg_advisory_unlock(hashtext('evd:reextract'), hashtext(%s))", (sid,))

    with psycopg.connect(dsns["app"]) as ac:
        revs_during = ac.execute("SELECT count(*) FROM evd_extraction_revisions WHERE snapshot_id = %s", (sid,)).fetchone()[0]
        assert revs_during == revs_before

    # After unlock, reextract proceeds normally and writes new revision
    rul_ok = reextract_rule_upgrades(database, store, pipeline, snapshot_ids=[sid], only_if_changed=False, limit=10)
    assert rul_ok.scanned == 1 and rul_ok.reextracted == 1 and rul_ok.new_revisions == 1 and rul_ok.errors == 0 and rul_ok.skipped == 0


def test_clean_snapshots_advisory_lock_and_drifted_rule_rev_guard(cleaning_env):
    """P2 #9: clean_snapshots_with_llm skips on concurrent reextract advisory lock and aborts on drifted rule_rev_id."""
    from miaoqia.evidence.application.cleaning import clean_snapshots_with_llm, reextract_rule_upgrades

    database, store, pipeline, dsns = cleaning_env
    obs_ts = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
    art = Artifact(
        source_id="bfjsjt-tender",
        source_key="k-clean-lock-drift",
        media_type="text/html",
        raw=(
            "<html><body><h1>并发锁与规则漂移防护测试项目招标公告</h1>"
            "<p>招标编号：AH-DRIFT-2026</p>"
            "<p>需求单位：合肥市某医院</p>"
            "<p>拟采购医用耗材及检验试剂一批，预算金额：120万元</p>"
            "</body></html>"
        ).encode("utf-8"),
        rights_tags=("public-official-review",),
        observed_at=obs_ts,
        source_url="https://zb.bfjsjt.com/detail/clean-lock-drift",
    )
    snap = _ingest(database, pipeline, art)
    sid = snap.snapshot_ref
    with psycopg.connect(dsns["app"]) as ac:
        orig_rev_id, cur_ext = ac.execute(
            "SELECT id, extractor FROM evd_extraction_revisions WHERE snapshot_id = %s",
            (sid,),
        ).fetchone()
    old_ext = cur_ext.split("@", 1)[0] + "@0.0.1-prev"
    with psycopg.connect(dsns["owner"]) as oc:
        oc.execute("ALTER TABLE evd_extraction_revisions DISABLE TRIGGER evd_extraction_revisions_immutable")
        oc.execute("UPDATE evd_extraction_revisions SET extractor = %s WHERE id = %s", (old_ext, orig_rev_id))
        oc.execute("ALTER TABLE evd_extraction_revisions ENABLE TRIGGER evd_extraction_revisions_immutable")
        oc.commit()

    drift_mode = {"trigger_reextract": False}

    class StubProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, _doc):
            if drift_mode["trigger_reextract"]:
                drift_mode["trigger_reextract"] = False
                rul = reextract_rule_upgrades(database, store, pipeline, snapshot_ids=[sid], only_if_changed=False, limit=10)
                assert rul.new_revisions == 1
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "title_quote": "并发锁与规则漂移防护测试项目招标公告",
                    "buyer_quote": "合肥市某医院",
                    "budget_quote": "120万元",
                    "decision_brief": {
                        "summary": "合肥市某医院采购医用耗材及检验试剂一批，预算120万元。",
                        "evidence_quote": "预算金额：120万元",
                    },
                },
                status="ok",
                model=self.model,
                prompt_tokens=100,
                completion_tokens=40,
                latency_ms=150,
            )

    # (a) Concurrent advisory lock skips cleanly without writing stale LLM revision or stranding lease
    with psycopg.connect(dsns["app"], autocommit=True) as locker:
        locker.execute("SELECT pg_advisory_lock(hashtext('evd:reextract'), hashtext(%s))", (sid,))
        try:
            res_locked = clean_snapshots_with_llm(database, store, PACKS, StubProposer(), limit=10)
            assert res_locked.scanned == 1
            assert res_locked.cleaned == 0
            assert res_locked.errors == 0
            assert res_locked.skipped >= 1
        finally:
            locker.execute("SELECT pg_advisory_unlock(hashtext('evd:reextract'), hashtext(%s))", (sid,))

    with psycopg.connect(dsns["app"]) as ac:
        assert ac.execute("SELECT count(*) FROM evd_cleaning_leases WHERE snapshot_id = %s", (sid,)).fetchone()[0] == 0
        assert ac.execute("SELECT count(*) FROM evd_extraction_revisions WHERE snapshot_id = %s", (sid,)).fetchone()[0] == 1

    # (b) Concurrent rule_rev_id drift during LLM HTTP call aborts persist cleanly and releases lease
    drift_mode["trigger_reextract"] = True
    res_drift = clean_snapshots_with_llm(database, store, PACKS, StubProposer(), limit=10)
    assert res_drift.scanned == 1
    assert res_drift.cleaned == 0
    assert res_drift.errors == 0
    assert res_drift.skipped >= 1

    with psycopg.connect(dsns["app"]) as ac:
        assert ac.execute("SELECT count(*) FROM evd_cleaning_leases WHERE snapshot_id = %s", (sid,)).fetchone()[0] == 0
        llm_cnt = ac.execute(
            "SELECT count(*) FROM evd_extraction_revisions WHERE snapshot_id = %s AND extractor LIKE 'proc.llm-cleaner@%%'",
            (sid,),
        ).fetchone()[0]
        assert llm_cnt == 0

    # After drift stops, cleaning succeeds cleanly against the latest rule revision
    res_ok = clean_snapshots_with_llm(database, store, PACKS, StubProposer(), limit=10)
    assert res_ok.scanned == 1
    assert res_ok.cleaned == 1
    assert res_ok.errors == 0
    assert res_ok.skipped == 0


def test_clean_snapshots_incomplete_and_validation_failed_paths_respect_rule_rev_guard(cleaning_env, monkeypatch):
    """Incomplete and suspect/validation-failed branches must not TypeError in _record_cleaning_run and must honor rule_rev_id drift."""
    import dataclasses
    from miaoqia.evidence.application.cleaning import clean_snapshots_with_llm, reextract_rule_upgrades
    from miaoqia.evidence.extensions import packs as cleaning_packs

    database, store, pipeline, dsns = cleaning_env
    obs_ts = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
    orig_load_cleaner = cleaning_packs.load_llm_cleaner

    def _incomplete_cleaner(packs_dir):
        cleaner = orig_load_cleaner(packs_dir)
        return dataclasses.replace(cleaner, is_complete=lambda _fact: False)

    # 1. Incomplete path: both drifted rule_rev_id skip AND non-drifted incomplete_notice_fact record
    art_inc = Artifact(
        source_id="bfjsjt-tender",
        source_key="k-inc-path",
        media_type="text/html",
        raw=(
            "<html><body><h1>结构不完整分支测试项目招标公告</h1>"
            "<p>招标编号：AH-INC-2026</p>"
            "<p>需求单位：合肥市某医院</p>"
            "<p>预算金额：80万元</p>"
            "</body></html>"
        ).encode("utf-8"),
        rights_tags=("public-official-review",),
        observed_at=obs_ts,
        source_url="https://zb.bfjsjt.com/detail/inc-path",
    )
    snap_inc = _ingest(database, pipeline, art_inc)
    sid_inc = snap_inc.snapshot_ref
    with psycopg.connect(dsns["app"]) as ac:
        inc_rev_id, inc_ext = ac.execute(
            "SELECT id, extractor FROM evd_extraction_revisions WHERE snapshot_id = %s",
            (sid_inc,),
        ).fetchone()
    with psycopg.connect(dsns["owner"]) as oc:
        oc.execute("ALTER TABLE evd_extraction_revisions DISABLE TRIGGER evd_extraction_revisions_immutable")
        oc.execute(
            "UPDATE evd_extraction_revisions SET extractor = %s WHERE id = %s",
            (inc_ext.split("@", 1)[0] + "@0.0.1-prev", inc_rev_id),
        )
        oc.execute("ALTER TABLE evd_extraction_revisions ENABLE TRIGGER evd_extraction_revisions_immutable")
        oc.commit()

    drift_inc = {"trigger": True}

    class TenderBriefProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc):
            if drift_inc["trigger"]:
                drift_inc["trigger"] = False
                rul = reextract_rule_upgrades(database, store, pipeline, snapshot_ids=[doc.snapshot_ref], only_if_changed=False, limit=10)
                assert rul.new_revisions == 1
            heading = doc.blocks[0]["text"]
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "title_quote": heading,
                    "buyer_quote": "合肥市某医院",
                    "budget_quote": "80万元",
                    "decision_brief": {
                        "summary": f"合肥市某医院发布{heading}，预算80万元。",
                        "evidence_quote": "预算金额：80万元",
                    },
                },
                status="ok",
                model=self.model,
                prompt_tokens=60,
                completion_tokens=20,
                latency_ms=80,
            )

    monkeypatch.setattr(cleaning_packs, "load_llm_cleaner", _incomplete_cleaner)
    res_inc_drift = clean_snapshots_with_llm(database, store, PACKS, TenderBriefProposer(), limit=10)
    assert res_inc_drift.scanned == 1
    assert res_inc_drift.errors == 0
    assert res_inc_drift.skipped == 1
    with psycopg.connect(dsns["app"]) as ac:
        assert ac.execute("SELECT count(*) FROM evd_cleaning_leases WHERE snapshot_id = %s", (sid_inc,)).fetchone()[0] == 0

    res_inc_ok = clean_snapshots_with_llm(database, store, PACKS, TenderBriefProposer(), limit=10)
    assert res_inc_ok.scanned == 1
    assert res_inc_ok.errors == 0
    assert res_inc_ok.unchanged == 1
    with psycopg.connect(dsns["app"]) as ac:
        assert ac.execute("SELECT status, error FROM evd_cleaning_runs WHERE snapshot_id = %s", (sid_inc,)).fetchone() == (
            "unchanged",
            "incomplete_notice_fact",
        )

    # 2. Validation-failed / suspect path: drifted skip AND non-drifted error record
    monkeypatch.undo()
    art_val = Artifact(
        source_id="bfjsjt-tender",
        source_key="k-val-path",
        media_type="text/html",
        raw=(
            "<html><body><h1>校验失败路径测试项目招标公告</h1>"
            "<p>招标编号：AH-VAL-2026</p>"
            "<p>需求单位：合肥市某医院</p>"
            "<p>预算金额：80万元</p>"
            "</body></html>"
        ).encode("utf-8"),
        rights_tags=("public-official-review",),
        observed_at=obs_ts,
        source_url="https://zb.bfjsjt.com/detail/val-path",
    )
    snap_val = _ingest(database, pipeline, art_val)
    sid_val = snap_val.snapshot_ref
    with psycopg.connect(dsns["app"]) as ac:
        val_rev_id, val_ext = ac.execute(
            "SELECT id, extractor FROM evd_extraction_revisions WHERE snapshot_id = %s",
            (sid_val,),
        ).fetchone()
    with psycopg.connect(dsns["owner"]) as oc:
        oc.execute("ALTER TABLE evd_extraction_revisions DISABLE TRIGGER evd_extraction_revisions_immutable")
        oc.execute(
            "UPDATE evd_extraction_revisions SET extractor = %s WHERE id = %s",
            (val_ext.split("@", 1)[0] + "@0.0.1-prev", val_rev_id),
        )
        oc.execute("ALTER TABLE evd_extraction_revisions ENABLE TRIGGER evd_extraction_revisions_immutable")
        oc.commit()

    monkeypatch.setattr("miaoqia.evidence.application.cleaning.quality_status", lambda *_a, **_kw: "suspect")
    drift_inc["trigger"] = True
    res_val_drift = clean_snapshots_with_llm(database, store, PACKS, TenderBriefProposer(), limit=10)
    assert res_val_drift.scanned == 1
    assert res_val_drift.errors == 0
    assert res_val_drift.skipped == 1
    with psycopg.connect(dsns["app"]) as ac:
        assert ac.execute("SELECT count(*) FROM evd_cleaning_leases WHERE snapshot_id = %s", (sid_val,)).fetchone()[0] == 0

    res_val = clean_snapshots_with_llm(database, store, PACKS, TenderBriefProposer(), limit=10)
    assert res_val.scanned == 1
    assert res_val.errors == 1
    with psycopg.connect(dsns["app"]) as ac:
        val_row = ac.execute("SELECT status, error FROM evd_cleaning_runs WHERE snapshot_id = %s", (sid_val,)).fetchone()
        assert val_row is not None and val_row[0] == "error" and str(val_row[1]).startswith("validation_failed:")


def test_wave20_reextract_rule_upgrades_revalidates_llm_head_and_sanitizes_llm_only_real_pg(cleaning_env):
    """P0 #1: reextract_rule_upgrades re-verifies proc.llm-cleaner@* overlay heads under only_if_changed=True and sanitizes LLM-only candidate snapshots."""
    import copy
    from datetime import timedelta
    from miaoqia.evidence.application.cleaning import reextract_rule_upgrades
    from miaoqia.evidence.application.pipeline import Artifact, Pipeline
    from miaoqia.kernel import ids
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.validation import evidence_links

    database, store, pipeline, _dsns = cleaning_env
    bare_pipeline = Pipeline(store, [])
    obs_ts = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)

    # Case A: Rule already at current version + newer proc.llm-cleaner@0.8.0 head carrying disqualification requirement
    html_a = """<html><body>
      <h1>某医院MRI设备采购招标公告</h1>
      <p>项目编号：AH-W20-CLN-001</p>
      <p>采购人：合肥市第一人民医院</p>
      <p>预算金额：200万元</p>
      <p>合格投标人资格：1. 具有独立承担民事责任的能力。</p>
    </body></html>"""
    snap_a = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="anhui-ggzy-construction",
            source_key="notice:w20-llm-head-reverify",
            media_type="text/html",
            raw=html_a.encode("utf-8"),
            rights_tags=("public:anhui-ggzy-construction",),
            observed_at=obs_ts,
            source_url="https://ggzy.ah.gov.cn/jsgc/newDetail?guid=w20-cln-a&bulletinNature=1",
        ),
    )
    sid_a = snap_a.snapshot_ref
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        row_a = conn.execute(
            text("SELECT s.document_ref, r.facts, r.created_at FROM evd_snapshots s JOIN evd_extraction_revisions r ON r.snapshot_id = s.id WHERE s.id = :s"),
            {"s": sid_a},
        ).one()
        doc_a_dict = json.loads(store.get(row_a[0]).decode("utf-8"))
        doc_a_dict["snapshot_ref"] = sid_a
        doc_a = Document(doc_a_dict)
        mctx_a = ExtractionContext(doc_a, "proc.llm-cleaner@0.8.0")
        llm_a = copy.deepcopy(row_a[1][0])
        llm_a["decision_brief"] = {
            "summary": "合肥市第一人民医院采购MRI设备，预算200万元。",
            "prov": mctx_a.prov(doc_a.block_span(0), confidence=0.9, method="model"),
        }
        llm_a["lots"] = [{
            "lot_key": "1",
            "requirements": [{
                "kind": "qualification",
                "text": {"value": "资格审查不通过，未提供不分包声明", "prov": mctx_a.prov(doc_a.block_span(0), confidence=0.8, method="model")},
            }],
        }]
        for ref in mctx_a.evidence.values():
            conn.execute(
                text("INSERT INTO evd_evidence_refs VALUES (:i, :s, :p, CAST(:l AS jsonb), :q) ON CONFLICT (id) DO NOTHING"),
                {"i": ref["id"], "s": ref["snapshot_ref"], "p": ref["pipeline_version"], "l": json.dumps(ref["locator"]), "q": ref["quote_hash"]},
            )
        conn.execute(
            text("INSERT INTO evd_extraction_revisions VALUES (:id, :s, 'proc.llm-cleaner@0.8.0', 'INF-PROC', '1.10.10', CAST(:f AS jsonb), 'ok', '[]'::jsonb, :ts)"),
            {"id": ids.new("exr"), "s": sid_a, "f": json.dumps([llm_a], ensure_ascii=False), "ts": row_a[2] + timedelta(milliseconds=10)},
        )

    res_a = reextract_rule_upgrades(database, store, pipeline, packs_dir=PACKS, snapshot_ids=[sid_a], limit=10)
    assert res_a.scanned == 1 and res_a.new_revisions >= 1 and res_a.errors == 0
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        head_a = conn.execute(
            text("SELECT extractor, facts FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY created_at DESC, id DESC LIMIT 1"),
            {"s": sid_a},
        ).one()
        assert head_a[0] == "proc.llm-cleaner@0.9.1"
        fa = head_a[1][0]
        assert fa["decision_brief"]["summary"] == "合肥市第一人民医院采购MRI设备，预算200万元。"
        assert not any("未提供不分包声明" in (r.get("text") or {}).get("value", "") for l in (fa.get("lots") or ()) for r in (l.get("requirements") or ()))

    # Case B: LLM-only candidate snapshots (unmatched OR applicable rule returns suspect/empty) with dirty requirements
    cand_html = """<html><body>
      <h1>某医院CT维保服务中标候选人公示</h1>
      <p>招标编号：AH-W20-CAND-01</p>
      <p>招标人：某测试医院</p>
      <p>第一中标候选人：某某科技有限公司，未提供不分包声明。</p>
    </body></html>"""
    snap_b = _ingest(
        database,
        bare_pipeline,
        Artifact(
            source_id="national-public-resources",
            source_key="notice:w20-llm-only-cand",
            media_type="text/html",
            raw=cand_html.encode("utf-8"),
            rights_tags=("public:national-public-resources",),
            observed_at=obs_ts + timedelta(seconds=1),
            source_url="https://www.ggzy.gov.cn/information/html/a/340000/9999/w20-cand.html",
        ),
    )
    snap_c = _ingest(
        database,
        bare_pipeline,
        Artifact(
            source_id="anhui-ggzy-construction",
            source_key="notice:w20-llm-only-cand-app",
            media_type="text/html",
            raw=(
                "<html><body>"
                "<p>仅原文文本某医院CT维保服务中标候选人公示</p>"
                "<p>招标人：某测试医院</p>"
                "<p>第一中标候选人：某某科技有限公司</p>"
                "<p>未提供不分包声明</p>"
                "</body></html>"
            ).encode("utf-8"),
            rights_tags=("public:anhui-ggzy-construction",),
            observed_at=obs_ts + timedelta(seconds=2),
            source_url="https://ggzy.ah.gov.cn/jsgc/newDetail?guid=w20-cand-c&bulletinNature=1",
        ),
    )
    for sid_x in (snap_b.snapshot_ref, snap_c.snapshot_ref):
        with reqctx.use(reqctx.service("test")), database.tx() as conn:
            doc_ref = conn.execute(text("SELECT document_ref FROM evd_snapshots WHERE id = :s"), {"s": sid_x}).scalar_one()
            doc_x_dict = json.loads(store.get(doc_ref).decode("utf-8"))
            doc_x_dict["snapshot_ref"] = sid_x
            doc_x = Document(doc_x_dict)
            mctx_x = ExtractionContext(doc_x, "proc.llm-cleaner@0.8.0")
            t_prov = mctx_x.prov(doc_x.block_span(0), confidence=0.95, method="model")
            buyer_idx = next(b["index"] for b in doc_x.blocks if "某测试医院" in b["text"])
            bidder_idx = next(b["index"] for b in doc_x.blocks if "某某科技有限公司" in b["text"])
            req_idx = next(b["index"] for b in doc_x.blocks if "未提供不分包声明" in b["text"])
            b_prov = mctx_x.prov(doc_x.block_span(buyer_idx), confidence=0.95, method="model")
            w_prov = mctx_x.prov(doc_x.block_span(bidder_idx), confidence=0.95, method="model")
            r_prov = mctx_x.prov(doc_x.block_span(req_idx), confidence=0.85, method="model")
            fact_x = {
                "id": ids.new("ntc"),
                "info_domain": "INF-PROC",
                "object_type": "tendering.notice",
                "classification": "public",
                "notice_type": "candidate",
                "procurement_category": "goods",
                "title": {"value": doc_x.blocks[0]["text"], "prov": t_prov},
                "buyer": {"name_raw": "某测试医院", "prov": b_prov},
                "lots": [{
                    "lot_key": "1",
                    "requirements": [{"kind": "qualification", "text": {"value": "未提供不分包声明", "prov": r_prov}}],
                    "bid_results": [{
                        "id": mctx_x.new_id("bid", "1", "1"),
                        "stage": "candidate",
                        "rank": 1,
                        "is_winner": False,
                        "bidder": {"name_raw": "某某科技有限公司", "prov": w_prov},
                    }],
                }],
            }
            for ref in mctx_x.evidence.values():
                conn.execute(
                    text("INSERT INTO evd_evidence_refs VALUES (:i, :s, :p, CAST(:l AS jsonb), :q) ON CONFLICT (id) DO NOTHING"),
                    {"i": ref["id"], "s": ref["snapshot_ref"], "p": ref["pipeline_version"], "l": json.dumps(ref["locator"]), "q": ref["quote_hash"]},
                )
            t_future = datetime.now(timezone.utc) + timedelta(seconds=30)
            conn.execute(
                text("INSERT INTO evd_extraction_revisions VALUES (:id, :s, 'proc.llm-cleaner@0.8.0', 'INF-PROC', '1.10.10', CAST(:f AS jsonb), 'ok', '[]'::jsonb, :ts)"),
                {"id": ids.new("exr"), "s": sid_x, "f": json.dumps([fact_x], ensure_ascii=False), "ts": t_future},
            )

    # Also ingest a newer empty seq=2 snapshot for snap_b's (source_id, source_key) so explicit snapshot_ids=[snap_b] still targets seq=1
    _ingest(
        database,
        bare_pipeline,
        Artifact(
            source_id="national-public-resources",
            source_key="notice:w20-llm-only-cand",
            media_type="text/html",
            raw=b"<html><body><p>\xe7\xa9\xba\xe5\xbf\xab\xe7\x85\xa7\xe5\x8d\xa0\xe4\xbd\x8d</p></body></html>",
            rights_tags=("public:national-public-resources",),
            observed_at=obs_ts + timedelta(seconds=3),
            source_url="https://www.ggzy.gov.cn/information/html/a/340000/9999/w20-cand.html",
        ),
    )

    res_bc = reextract_rule_upgrades(
        database, store, pipeline, packs_dir=PACKS, include_unmatched=True,
        snapshot_ids=[snap_b.snapshot_ref, snap_c.snapshot_ref], limit=10,
    )
    assert res_bc.scanned == 2 and res_bc.reextracted == 2 and res_bc.new_revisions >= 2 and res_bc.errors == 0
    for sid_x in (snap_b.snapshot_ref, snap_c.snapshot_ref):
        with reqctx.use(reqctx.service("test")), database.tx() as conn:
            rows_x = conn.execute(
                text("SELECT extractor, facts, created_at FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY created_at DESC, id DESC LIMIT 2"),
                {"s": sid_x},
            ).all()
            assert rows_x[0][0] == "proc.llm-cleaner@0.9.1"
            assert rows_x[0][2] > rows_x[1][2]
            fx = rows_x[0][1][0]
            assert "requirements" not in fx["lots"][0]
            stored = set(conn.execute(text("SELECT id FROM evd_evidence_refs WHERE snapshot_id = :s"), {"s": sid_x}).scalars().all())
            assert {ref for _, ref in evidence_links([fx])} <= stored


def test_atomic_budget_reservation_prevents_concurrent_stampede_and_0008_roundtrip(cleaning_env, pg_factory):
    """M1.4a: 0008 migration roundtrip + atomic reserve->settle prevents concurrent overshoot."""
    from concurrent.futures import ThreadPoolExecutor
    from alembic import command
    from alembic.config import Config
    import psycopg
    from miaoqia.evidence import MIGRATIONS as EVD_MIGRATIONS

    pg = pg_factory()
    db.migrate(pg["owner"], EVD_MIGRATIONS)
    cfg = Config()
    cfg.set_main_option("script_location", str(EVD_MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", pg["owner"])
    command.downgrade(cfg, "0007")
    with psycopg.connect(pg["owner"]) as c:
        assert c.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='evd_cleaning_budget_reservations')"
        ).fetchone()[0] is False
    command.upgrade(cfg, "head")
    with psycopg.connect(pg["owner"]) as c:
        assert c.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='evd_cleaning_budget_reservations')"
        ).fetchone()[0] is True

    database, store, pipeline, _dsns = cleaning_env
    now = datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)
    for i in range(6):
        _ingest(
            database,
            pipeline,
            Artifact(
                source_id="ccgp-central",
                source_key=f"notice:m14a-stampede-{i}",
                media_type="text/html",
                raw=f"""<html><body>
                  <h1>2026年第{i}号原子预算压测发包项目</h1>
                  <p>发包方：某市中心医院{i}院区</p>
                </body></html>""".encode("utf-8"),
                rights_tags=("public-official-review",),
                observed_at=now,
                source_url=f"https://example.gov.cn/m14a/{i}",
            ),
        )

    call_count = 0
    call_lock = threading.Lock()
    entered = threading.Event()

    class ConcurrentBarrierProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            nonlocal call_count
            with call_lock:
                call_count += 1
            entered.set()
            time.sleep(0.15)
            heading = doc.blocks[0]["text"]
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "title_quote": heading,
                    "buyer_quote": "某市中心医院0院区" if "第0号" in heading else heading[:8],
                    "subject_categories": [{"code": "medical_equipment", "evidence_quote": "原子预算压测"}],
                },
                status="ok",
                model=self.model,
                prompt_tokens=1500,
                completion_tokens=500,
                latency_ms=15,
            )

    # Launch two parallel processes/invocations racing for the same daily_token_budget=1000:
    # Even with workers=4 per invocation and slow LLM HTTP, ONLY 1 call may execute!
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(
            clean_snapshots_with_llm,
            database, store, PACKS, ConcurrentBarrierProposer(),
            limit=4, workers=4, daily_token_budget=1000, owner_id="proc-1",
        )
        assert entered.wait(timeout=5.0)
        f2 = ex.submit(
            clean_snapshots_with_llm,
            database, store, PACKS, ConcurrentBarrierProposer(),
            limit=4, workers=4, daily_token_budget=1000, owner_id="proc-2",
        )
        r1 = f1.result()
        r2 = f2.result()

    assert call_count == 1
    assert r1.budget_exhausted or r2.budget_exhausted
    stats = cleaning_stats(database)
    assert stats["active_leases"] == 0
    assert stats["active_budget_reservations"] == 0
    assert stats["reserved_tokens_inflight"] == 0
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        res_rows = conn.execute(
            text("SELECT status, reserved_tokens, actual_tokens FROM evd_cleaning_budget_reservations")
        ).all()
    assert len(res_rows) == 1
    assert res_rows[0] == ("settled", 1000, 2000)


def test_p1_1_tail_clamping_blocked_for_second_call_and_0_9_claim_guards(cleaning_env):
    """P1-1 + P1-3: tail-clamping cannot run 80+80>100, _next_overlay_version yields 0.9.1 past 0.8.x, and 0.9.0 skips complete 0.8.0 rows."""
    from miaoqia.evidence.application import cleaning as cleaning_mod
    from miaoqia.evidence.application.cleaning import _claim_candidates, _next_overlay_version, clean_snapshots_with_llm
    from miaoqia.evidence.application.pipeline import Artifact, Pipeline
    from miaoqia.evidence.infrastructure.llm_proposer import ProposalOutcome
    from miaoqia.sdk import Document
    from miaoqia.kernel import ids, reqctx

    database, store, pipeline, _dsns = cleaning_env
    now = datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc)
    snaps = []
    for i in range(3):
        snaps.append(_ingest(
            database,
            pipeline,
            Artifact(
                source_id="ccgp-central",
                source_key=f"notice:p1-1-tail-{i}",
                media_type="text/html",
                raw=f"<html><body><h1>2026年{i}号实验室设备公开招标公告</h1><p>采购人：某研究所{i}</p><p>预算金额：100万元</p></body></html>".encode("utf-8"),
                rights_tags=("public-official-review",),
                observed_at=now,
                source_url=f"https://example.gov.cn/p11/{i}",
            ),
        ))

    calls = 0
    call_lock = threading.Lock()

    class EightyTokenProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document) -> ProposalOutcome:
            nonlocal calls
            with call_lock:
                calls += 1
            heading = doc.blocks[0]["text"]
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "title_quote": heading,
                    "subject_categories": [{"code": "medical_equipment", "evidence_quote": "实验室设备"}],
                },
                status="ok",
                model=self.model,
                prompt_tokens=60,
                completion_tokens=20,
                latency_ms=5,
            )

    for wk in (1, 2):
        with reqctx.use(reqctx.service("test")), database.tx() as conn:
            conn.execute(text("DELETE FROM evd_cleaning_budget_reservations"))
            conn.execute(text("DELETE FROM evd_cleaning_runs"))
            conn.execute(text("DELETE FROM evd_cleaning_leases"))
        calls = 0
        res = clean_snapshots_with_llm(
            database, store, PACKS, EightyTokenProposer(), limit=3, workers=wk, daily_token_budget=100,
        )
        assert calls == 1, f"workers={wk} expected 1 call, got {calls}"
        assert res.prompt_tokens + res.completion_tokens == 80
        assert res.budget_exhausted is True

    # Cross-invocation / cross-cron guard: two separate CLI/cron runs (limit=1 each) under daily_token_budget=100
    # must NOT charge 80 + 80 = 160 across runs; Run 2 must execute 0 LLM calls and set budget_exhausted=True!
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        conn.execute(text("DELETE FROM evd_cleaning_budget_reservations"))
        conn.execute(text("DELETE FROM evd_cleaning_runs"))
        conn.execute(text("DELETE FROM evd_cleaning_leases"))
    calls = 0
    r_cron1 = clean_snapshots_with_llm(
        database, store, PACKS, EightyTokenProposer(), limit=1, workers=1, daily_token_budget=100,
        cleaner_version="proc.llm-cleaner@0.9.9",
    )
    assert calls == 1 and r_cron1.prompt_tokens + r_cron1.completion_tokens == 80
    r_cron2 = clean_snapshots_with_llm(
        database, store, PACKS, EightyTokenProposer(), limit=1, workers=1, daily_token_budget=100,
        cleaner_version="proc.llm-cleaner@0.9.9",
    )
    assert calls == 1
    assert r_cron2.scanned == 0 and r_cron2.budget_exhausted is True

    # Final-item exhaustion in limit=1: when the sole candidate in limit=1 settles >= daily_token_budget,
    # summary.budget_exhausted must immediately report True!
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        conn.execute(text("DELETE FROM evd_cleaning_budget_reservations"))
        conn.execute(text("DELETE FROM evd_cleaning_runs"))
        conn.execute(text("DELETE FROM evd_cleaning_leases"))
    calls = 0
    r_last = clean_snapshots_with_llm(
        database, store, PACKS, EightyTokenProposer(), limit=1, workers=1, daily_token_budget=60,
        cleaner_version="proc.llm-cleaner@0.9.10",
    )
    assert calls == 1 and r_last.budget_exhausted is True

    # Verify _next_overlay_version emits proc.llm-cleaner@0.9.1 even when 0.8.1..0.8.10 exist,
    # and _claim_candidates at 0.9.0 does NOT re-claim complete 0.8.0 medical_equipment/auth/amendment rows or non_procurement rows.
    s_complete_080 = snaps[0].snapshot_ref
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        base_row = conn.execute(
            text("SELECT id, facts FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY created_at DESC LIMIT 1"),
            {"s": s_complete_080},
        ).one()
        ev_id = base_row[1][0]["title"]["prov"]["evidence_ref"]
        complete_fact = {
            **base_row[1][0],
            "procurement_category": "goods",
            "trading_system": "government_procurement",
            "buyer": {"name_raw": "某研究所0", "prov": {"evidence_ref": ev_id, "method": "rule", "confidence": 1.0, "extractor": "proc.tender-notice@0.5.22"}},
            "budget": {"value": "1000000", "currency": "CNY", "prov": {"evidence_ref": ev_id, "method": "rule", "confidence": 1.0, "extractor": "proc.tender-notice@0.5.22"}},
            "subject_categories": [{"category": {"scheme": "miaoqia:procurement-subject", "scheme_version": "1.0.0", "code": "medical_equipment", "confidence": 0.9}, "prov": {"evidence_ref": ev_id, "method": "model", "confidence": 0.9, "extractor": "proc.llm-cleaner@0.8.0"}, "scope": "notice_subject", "source_field": "/title/value"}],
            "decision_brief": {"summary": "某研究所0采购实验室设备，预算100万元。", "prov": {"evidence_ref": ev_id, "method": "model", "confidence": 0.9, "extractor": "proc.llm-cleaner@0.8.0"}},
            "semantic_tags": [{"category": "GENERAL", "value": "实验室", "prov": {"evidence_ref": ev_id, "method": "model", "confidence": 0.9, "extractor": "proc.llm-cleaner@0.8.0"}}],
            "search_keywords": [{"keyword": "实验室", "prov": {"evidence_ref": ev_id, "method": "model", "confidence": 0.9, "extractor": "proc.llm-cleaner@0.8.0"}}],
            "lots": [{"lot_key": "1", "authorization_required": True, "items": [{"name": {"value": "设备", "prov": {"evidence_ref": ev_id, "method": "rule", "confidence": 1.0, "extractor": "proc.tender-notice@0.5.22"}}}]}],
        }
        conn.execute(
            text("INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings) VALUES (:id, :s, 'proc.llm-cleaner@0.8.0', 'INF-PROC', '1.10.10', CAST(:f AS jsonb), 'ok', '[]'::jsonb)"),
            {"id": ids.new("exr"), "s": s_complete_080, "f": json.dumps([complete_fact], ensure_ascii=False)},
        )
        conn.execute(
            text("INSERT INTO evd_cleaning_runs (snapshot_id, cleaner_version, status, run_mode) VALUES (:s, 'proc.llm-cleaner@0.8.5', 'cleaned', 'prod')"),
            {"s": s_complete_080},
        )
        assert _next_overlay_version(conn, s_complete_080) == "proc.llm-cleaner@0.9.1"

        conn.execute(
            text("INSERT INTO evd_cleaning_runs (snapshot_id, cleaner_version, status, run_mode) VALUES (:s, 'proc.llm-cleaner@0.8.0', 'non_procurement', 'prod')"),
            {"s": snaps[1].snapshot_ref},
        )

    snap_fresh = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:p1-3-fresh-claim",
            media_type="text/html",
            raw="<html><body><h1>2026年新鲜待清洗医疗器械采购公开招标公告</h1><p>采购人：某中心医院</p><p>预算金额：200万元</p></body></html>".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/p13/fresh",
        ),
    )
    snap_retracted = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:p1-3-retracted-skip",
            media_type="text/html",
            raw="<html><body><h1>2026年已撤回采购公开招标公告</h1><p>采购人：某机构</p></body></html>".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/p13/retracted",
        ),
    )
    cleaning_mod.retract_snapshot(database, snapshot_id=snap_retracted.snapshot_ref, packs_dir=PACKS, reason_code="manual_bad_source")

    with reqctx.use(reqctx.service("test")):
        claimed = _claim_candidates(
            database,
            limit=10,
            cleaner_version=cleaning_mod.DEFAULT_CLEANER_VERSION,
            retry_errors=False,
            source_id=None,
            owner_id="test-owner",
            lease_ttl_seconds=60,
        )
    claimed_sids = {str(r[0]) for r in claimed}
    assert s_complete_080 not in claimed_sids
    assert snaps[1].snapshot_ref not in claimed_sids
    assert snap_retracted.snapshot_ref not in claimed_sids
    assert snap_fresh.snapshot_ref in claimed_sids





