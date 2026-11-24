"""公共文档管线：真实 PostgreSQL 上的快照、解析修订、证据引用与发件箱；含越权与反例。"""
from __future__ import annotations

import dataclasses
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import text

from miaoqia.evidence import MIGRATIONS, resolver
from miaoqia.evidence.application.pipeline import Artifact, Pipeline, TenantScopeRejected
from miaoqia.evidence.extensions import packs
from miaoqia.kernel.objectstore import FilesystemObjectStore, ObjectConflict
from miaoqia.evidence.infrastructure.store import SqlExtractions
from miaoqia.evidence.replay import corpus_artifact, replay
from miaoqia.kernel import db, payloads, reqctx
from miaoqia.sdk import ExtractionResult
from miaoqia.sdk.validation import evidence_links

REPO = Path(__file__).resolve().parents[4]
CORPUS = REPO / "packs/information_domains/procurement/corpus"


@pytest.fixture
def evd(pg_factory, tmp_path):
    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)
    database = db.Database(dsns["app"])
    pipeline = Pipeline(FilesystemObjectStore(tmp_path / "objects"), packs.load(REPO / "packs"))
    yield database, pipeline, dsns
    database.close()


def _outbox(database):
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        return [r[0] for r in conn.execute(text("SELECT envelope FROM kernel_outbox ORDER BY seq"))]


def _count(database, table):
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


def test_replay_creates_snapshot_revision_evidence_and_valid_events(evd):
    database, pipeline, dsns = evd
    (result,) = replay(database, pipeline, [CORPUS / "official-award-20261014"])
    assert result.snapshot_created and len(result.revisions) == 1
    events = _outbox(database)
    assert [e["type"] for e in events] == ["evidence.snapshot.created.v1", "evidence.extraction.revised.v1"]
    for e in events:
        assert e["miaoqiazone"] == "public" and "miaoqiatenant" not in e and "miaoqiacell" not in e
        assert not list(payloads.validator(e["type"], {}).iter_errors(e["data"]))
    assert events[1]["data"]["rights_tags"] == ["public-official-review", "corpus:official-award-20261014"]
    reader = SqlExtractions(dsns["app"])
    revision = reader.revision(result.revisions[0])
    reader.close()
    assert revision.pack_id == "INF-PROC" and revision.extractor == "proc.result-notice@0.2.1"
    assert revision.source_key.startswith("https://www.ccgp.gov.cn/")
    # 每个字段的证据引用都已登记，并指向本快照
    refs = {ref for _, ref in evidence_links(list(revision.facts))}
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        stored = {r[0]: r[1] for r in conn.execute(text("SELECT id, snapshot_id FROM evd_evidence_refs"))}
    assert refs and refs <= set(stored) and set(stored.values()) == {result.snapshot_ref}


@pytest.mark.parametrize("title,body,expected_stage", [
    pytest.param("合成设备采购更正公告", "<h2>采购公告</h2>", "amendment", id="correction-quotes-tender"),
    pytest.param("合成设备采购验收公告", "<h2>采购公告</h2>", None, id="acceptance-quotes-tender"),
    pytest.param(
        "合成设备采购中标结果公告", "<h2>采购公告</h2><h2>合成配套设备采购的结果公告</h2>",
        "award", id="award-quotes-tender",
    ),
    pytest.param(
        "合成设备采购中标结果公告", "<p>合同履行期限：三十天</p><p>附件：中标候选人公示</p>",
        "award", id="award-with-contract-term",
    ),
    pytest.param(
        "招标公告", "<p>合成设备采购项目</p><p>历史附件：中标候选人公示</p>",
        "tender", id="tender-marker-with-candidate-reference",
    ),
    pytest.param(
        "采购公告", "<p>合成设备采购项目</p><p>历史附件：中标结果公告</p>",
        "tender", id="procurement-marker-with-award-reference",
    ),
])
def test_procurement_pipeline_routes_by_main_title(evd, title, body, expected_stage):
    database, pipeline, dsns = evd
    html = f"<h1>{title}</h1>{body}<p>采购人：合成采购单位</p><p>供应商名称：合成供应商</p>"
    artifact = Artifact(
        source_id="synthetic-procurement", source_key="fixture:main-title-routing",
        media_type="text/html", raw=html.encode("utf-8"), rights_tags=("synthetic-test-only",),
        observed_at=datetime(2026, 10, 26, tzinfo=timezone.utc),
    )
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        result = pipeline.ingest(conn, artifact)

    assert result.snapshot_created
    if expected_stage is None:
        assert result.revisions == ()
        return

    revision_ref, = result.revisions
    reader = SqlExtractions(dsns["app"])
    try:
        revision = reader.revision(revision_ref)
    finally:
        reader.close()
    expected_extractor = {
        "tender": "proc.tender-notice@0.5.3",
        "amendment": "proc.amendment-notice@0.1.0",
    }.get(expected_stage, "proc.result-notice@0.2.1")
    assert revision.extractor == expected_extractor
    assert revision.quality_status != "suspect"
    fact, = revision.facts
    assert fact["notice_type"] == expected_stage
    if expected_stage in ("award", "candidate"):
        bid_result, = (bid for lot in fact["lots"] for bid in lot["bid_results"])
        assert bid_result["stage"] == expected_stage
    expected_title, title_block = ("合成设备采购项目", 1) if expected_stage == "tender" else (title, 0)
    title_field = fact["title"]
    assert title_field["value"] == expected_title
    evidence = resolver(database, pipeline.store, display=lambda tags, purpose: "excerpt")
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="interactive")):
        citation = evidence.resolve(title_field["prov"]["evidence_ref"])
    assert citation.snapshot_ref == result.snapshot_ref
    assert citation.snippet == expected_title and citation.locator["block"] == title_block


def test_replaying_the_same_document_is_idempotent(evd):
    database, pipeline, _ = evd
    sample = CORPUS / "official-candidate-20261014"
    first, = replay(database, pipeline, [sample])
    again, = replay(database, pipeline, [sample])
    assert not again.snapshot_created and again.snapshot_ref == first.snapshot_ref
    assert again.revisions == () and again.existing_revisions == first.revisions
    assert len(_outbox(database)) == 2 and _count(database, "evd_snapshots") == 1


def test_changed_content_of_the_same_source_object_is_a_new_snapshot(evd):
    database, pipeline, _ = evd
    art = corpus_artifact(CORPUS / "official-consortium-20261014")
    changed = dataclasses.replace(art, raw=art.raw.replace("4186666元".encode(), "4186667元".encode()))
    with reqctx.use(reqctx.service("evidence")):
        with database.tx() as conn:
            a = pipeline.ingest(conn, art)
        with database.tx() as conn:
            b = pipeline.ingest(conn, changed)
    assert a.snapshot_ref != b.snapshot_ref and b.snapshot_created
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        assert [r[0] for r in conn.execute(text("SELECT seq FROM evd_snapshots ORDER BY seq"))] == [1, 2]


def test_tenant_context_cannot_write_public_evidence(evd):
    """越权：带租户与单元的上下文调用公共管线被拒绝，且不留下任何快照或事件。"""
    database, pipeline, _ = evd
    art = corpus_artifact(CORPUS / "official-award-20261014")
    tenant = reqctx.Context(principal=reqctx.Principal("usr_x", "user"), tenant="tnt_01J0000000000000000000000A", cell="cell-01")
    with pytest.raises(TenantScopeRejected), reqctx.use(tenant), database.tx() as conn:
        pipeline.ingest(conn, art)
    assert _count(database, "evd_snapshots") == 0 and _outbox(database) == []


def test_published_evidence_is_immutable_for_the_application_account(evd):
    database, pipeline, dsns = evd
    replay(database, pipeline, [CORPUS / "official-award-20261014"])
    for statement in ("UPDATE evd_snapshots SET source_key = 'x'", "DELETE FROM evd_evidence_refs",
                      "UPDATE evd_extraction_revisions SET facts = '[]'::jsonb", "DELETE FROM evd_snapshots"):
        with psycopg.connect(dsns["app"]) as c, pytest.raises(psycopg.errors.IntegrityConstraintViolation):
            c.execute(statement)


def test_tampered_corpus_sample_is_rejected(tmp_path):
    sample = tmp_path / "official-award-20261014"
    shutil.copytree(CORPUS / "official-award-20261014", sample)
    raw = sample / "raw.html"
    raw.write_text(raw.read_text().replace("软通计算机有限公司", "某某公司", 1))
    with pytest.raises(ValueError, match="原件哈希"):
        corpus_artifact(sample)


def test_object_store_never_overwrites_and_rejects_escaping_keys(tmp_path):
    store = FilesystemObjectStore(tmp_path)
    store.put("raw/abc", b"one")
    store.put("raw/abc", b"one")
    with pytest.raises(ObjectConflict):
        store.put("raw/abc", b"two")
    assert store.get("raw/abc") == b"one"
    for key in ("../escape", "raw/../../x", "/etc/passwd", "other/abc", "normalized/./x", "normalized/.tmp-x",
                "raw/", "raw//x", "normalized/a/b/c/d/e/f", "raw/" + "a" * 201):
        with pytest.raises(ValueError):
            store.put(key, b"x")
    store.put("normalized/doc.html-dev/0.1.0/snp_x.json", b"doc")
    store.put("enrichment/run/test.buyer-provenance/0.1.0/abc.json", b"run")
    assert store.get("normalized/doc.html-dev/0.1.0/snp_x.json") == b"doc"


def test_versioned_key_paths():
    from miaoqia.kernel.objectstore import segment, versioned
    assert versioned("doc.html-dev@0.1.0") == "doc.html-dev/0.1.0"
    for bad in ("doc.html-dev", "a/b@1", "@1", "x@", "x@../1"):
        with pytest.raises(ValueError):
            versioned(bad)
    with pytest.raises(ValueError):
        segment("..")


def test_snapshot_objects_use_content_and_pipeline_versioned_keys(evd):
    database, pipeline, _ = evd
    (result,) = replay(database, pipeline, [CORPUS / "official-award-20261014"])
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        artifact_ref, document_ref, raw, version = conn.execute(text(
            "SELECT artifact_ref, document_ref, raw_sha256, pipeline_version FROM evd_snapshots WHERE id = :s"),
            {"s": result.snapshot_ref}).one()
    assert artifact_ref == "raw/" + raw.removeprefix("sha256:")
    name, version_no = version.split("@")
    assert document_ref == f"normalized/{name}/{version_no}/{result.snapshot_ref}.json"
    assert pipeline.store.get(document_ref)


def test_load_document_keeps_bounded_read_for_current_object_store():
    from miaoqia.evidence.application.queries import OBJECT_READ_MAX, load_document
    from miaoqia.evidence.domain.snapshot import normalized_hash

    document = {"blocks": []}
    calls = []

    class CurrentStore:
        def get(self, key, *, max_bytes=None, deadline=None):
            calls.append((key, max_bytes, deadline))
            return json.dumps(document).encode()

    deadline = 123.0
    row = {"document_ref": "normalized/example", "normalized_hash": normalized_hash(document)}
    assert load_document(CurrentStore(), row, deadline=deadline) == document
    assert calls == [("normalized/example", OBJECT_READ_MAX, deadline)]


def test_failed_semantic_validation_is_recorded_as_suspect(evd):
    """领域语义校验不通过的解析结果记为 suspect（进入复核），下游不物化。"""
    database, pipeline, _ = evd
    real = pipeline.extractors[[p.ref for p in pipeline.extractors].index("proc.result-notice@0.2.1")]

    def reject(document, facts, evidence):
        return ["人为注入的语义错误"]

    pipeline.extractors = [dataclasses.replace(real, semantic_validator=reject)]
    assessment = pipeline.assess(corpus_artifact(CORPUS / "official-award-20261014"), selected=False)
    assert assessment["field_evidence"] == "no_valid_evidence"
    (assessed_revision,) = assessment["revisions"]
    assert assessed_revision["quality_status"] == "suspect" and assessed_revision["fact_evidence_count"] == 0
    (result,) = replay(database, pipeline, [CORPUS / "official-award-20261014"])
    events = _outbox(database)
    assert events[-1]["data"]["quality_status"] == "suspect"
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        warnings = conn.execute(text("SELECT warnings FROM evd_extraction_revisions WHERE id = :i"), {"i": result.revisions[0]}).scalar_one()
    assert any(w["code"] == "VALIDATION_FAILED" for w in warnings)


def test_extractor_fields_without_matching_quote_are_suspect(evd):
    """解析器伪造的证据（定位处原文与取值不一致）被证据完整性校验拦下。"""
    database, pipeline, _ = evd
    real = pipeline.extractors[[p.ref for p in pipeline.extractors].index("proc.result-notice@0.2.1")]

    class Forger:
        id, version, fact_types = "proc.forger", "0.0.1", ("tendering.notice",)

        def applies(self, doc, source):
            return True

        def extract(self, doc, ctx):
            fact = real.extractor.extract(doc, ctx).facts[0]
            fact["title"]["value"] = "伪造的标题"
            return ExtractionResult(facts=[fact])

    pipeline.extractors = [dataclasses.replace(real, extractor=Forger())]
    replay(database, pipeline, [CORPUS / "official-award-20261014"])
    assert _outbox(database)[-1]["data"]["quality_status"] == "suspect"


def test_pack_entrypoint_outside_the_pack_is_rejected(tmp_path):
    pack = tmp_path / "information_domains/evil"
    (pack / "src/evil_pack").mkdir(parents=True)
    (pack / "src/evil_pack/__init__.py").write_text("")
    (pack / "src/evil_pack/validation.py").write_text("def validate(document, facts, evidence):\n    return []\n")
    (pack / "pack.yaml").write_text(json.dumps({"pack": {"id": "INF-EVIL", "version": "1.0.0", "provides": {
        "semantic_validator": "evil_pack.validation:validate",
        "extractors": ["miaoqia.evidence.replay:Pipeline"]}}}))
    with pytest.raises(ValueError, match="不在包内"):
        packs.load(tmp_path)


def test_html_only_unless_reviewed_normalization_is_given(evd):
    database, pipeline, _ = evd
    art = corpus_artifact(CORPUS / "official-ordinary-multiwinner-20261014")
    assert art.media_type == "application/pdf" and art.normalized is not None
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        assert pipeline.ingest(conn, art).revisions
    bare = dataclasses.replace(art, normalized=None, source_key=art.source_key + "#bare")
    with pytest.raises(ValueError, match="不支持"), reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        pipeline.ingest(conn, bare)
    assert datetime.now(timezone.utc) > art.observed_at


def test_replay_events_carry_a_contract_valid_root_traceparent_inherited_downstream(evd):
    """回归：下游消费者在回放事件的追踪上下文中写发件箱，traceparent 须符合信封契约（标志 0[01]）。"""
    import re

    from opentelemetry import trace

    from miaoqia.kernel import outbox, tracing
    database, pipeline, _ = evd
    replay(database, pipeline, [CORPUS / "official-award-20261014"])
    events = _outbox(database)
    assert all(re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}", e["traceparent"]) for e in events)
    tracing.setup("data", "test")
    try:
        with tracing.tracer("t").start_as_current_span("consume", context=tracing.context_from(events[-1]["traceparent"]),
                                                       kind=trace.SpanKind.CONSUMER):
            child = tracing.traceparent()
    finally:
        tracing.shutdown()
    assert child.split("-")[1] == events[-1]["traceparent"].split("-")[1]
    outbox.validate({**events[-1], "traceparent": child})


def test_resolve_evidence_clips_by_current_rights_before_reading_objects(evd):
    from miaoqia import evidence
    database, pipeline, _ = evd
    replay(database, pipeline, [CORPUS / "official-award-20261014"])
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        ref = conn.execute(text("SELECT id FROM evd_evidence_refs ORDER BY id LIMIT 1")).scalar_one()

    class NoRead:
        def get(self, key):
            raise AssertionError("被拒绝或仅引证时不能访问正文")

    ctx = dataclasses.replace(reqctx.service("test"), purpose="object_page")
    with reqctx.use(ctx):
        assert evidence.resolver(database, NoRead(), display=lambda tags, purpose: "none").resolve(ref) is None
        citation = evidence.resolver(database, NoRead(), display=lambda tags, purpose: "citation_only").resolve(ref)
        assert citation.source_key.startswith("https://") and citation.snippet is None and citation.context is None and citation.locator is None
        excerpt = evidence.resolver(database, pipeline.store, display=lambda tags, purpose: "excerpt").resolve(ref)
        full = evidence.resolver(database, pipeline.store, display=lambda tags, purpose: "full_text").resolve(ref)
        assert excerpt.snippet and excerpt.context is None
        assert full.snippet.startswith(excerpt.snippet) and full.snippet in full.context
        assert excerpt.locator == full.locator
        assert evidence.resolver(database, NoRead(), display=lambda tags, purpose: "full_text").resolve("ev_" + "Z" * 26) is None
        with pytest.raises(PermissionError):
            evidence.resolver(database, NoRead()).resolve(ref)
        with pytest.raises(PermissionError):
            evidence.resolver(database, NoRead(), display=lambda tags, purpose: "typo").resolve(ref)
    with reqctx.use(reqctx.service("test")), pytest.raises(PermissionError):
        evidence.resolver(database, NoRead(), display=lambda tags, purpose: "full_text").resolve(ref)


def test_resolve_rechecks_current_caller_and_does_not_cache_permission(evd):
    from miaoqia import evidence
    database, pipeline, _ = evd
    replay(database, pipeline, [CORPUS / "official-consortium-20261014"])
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        ref = conn.execute(text("SELECT id FROM evd_evidence_refs LIMIT 1")).scalar_one()
    allowed_tenant = "tnt_01J0000000000000000000000A"
    rights = {"active": True}

    def display(tags, purpose):
        assert "public-official-review" in tags and "corpus:official-consortium-20261014" in tags
        return "full_text" if rights["active"] and reqctx.current().tenant == allowed_tenant and purpose == "object_page" else "none"

    reader = evidence.resolver(database, pipeline.store, display=display)
    ctx = reqctx.Context(reqctx.Principal("usr_test", "user"), tenant=allowed_tenant, cell="cell-01", purpose="object_page")
    with reqctx.use(ctx):
        assert reader.resolve(ref).snippet
        rights["active"] = False
        assert reader.resolve(ref) is None
    rights["active"] = True
    with reqctx.use(dataclasses.replace(ctx, tenant="tnt_01J0000000000000000000000B")):
        assert reader.resolve(ref) is None


@pytest.mark.parametrize("level", ["excerpt", "full_text"])
@pytest.mark.parametrize("tamper", ["snapshot", "quote", "context"])
def test_resolve_reuses_sdk_integrity_checks_for_tampered_objects(evd, level, tamper):
    from miaoqia import evidence
    from miaoqia.evidence.application.queries import EvidenceIntegrityError
    from miaoqia.sdk import Document
    database, pipeline, _ = evd
    replay(database, pipeline, [CORPUS / "official-consortium-20261014"])
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        ref, loc = conn.execute(text("SELECT id, locator FROM evd_evidence_refs LIMIT 1")).one()

    class Tampered:
        def get(self, key):
            doc = json.loads(pipeline.store.get(key))
            if tamper == "snapshot":
                doc["snapshot_ref"] = "snp_" + "Z" * 26
            else:
                original_quote = Document(doc).quote(loc)
                block = doc["blocks"][loc.get("block_end", loc["block"])]
                unit = block["rows"][loc["row"]][loc["col"]] if "row" in loc else block
                if tamper == "quote":
                    unit["text"] = "伪" * len(unit["text"])
                    assert Document(doc).quote(loc) != original_quote
                else:
                    unit["text"] += "\n伪造的上下文"
                    assert Document(doc).quote(loc) == original_quote
            return json.dumps(doc).encode()

    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")), pytest.raises(EvidenceIntegrityError):
        evidence.resolver(database, Tampered(), display=lambda tags, purpose: level).resolve(ref)


def test_four_explicit_registry_fixtures_have_real_pipeline_proofs(evd):
    """c2a Stage A：真实 snp/exr/ev；ogr/projection 待共享 d1a 集成后验证。"""
    from miaoqia.evidence import resolver
    from miaoqia_pack_organizations.fixtures import load_registry_manifest, MANIFEST
    database, pipeline, dsns = evd
    manifest = load_registry_manifest()
    samples = [MANIFEST.parent / r['sample'] for r in manifest['data']['records']]
    results = replay(database, pipeline, samples)
    assert len({r.snapshot_ref for r in results}) == 4
    reader = SqlExtractions(dsns['app'])
    evidence = resolver(database, pipeline.store, display=lambda tags, purpose: 'full_text' if
                        any(t in {f'fixture:r2-org-record-{key}' for key in 'abcd'} for t in tags) else 'none')
    try:
        for record, sample, result in zip(manifest['data']['records'], samples, results):
            assert result.snapshot_created and len(result.revisions) == 1
            revision = reader.revision(result.revisions[0])
            assert revision.pack_id == 'INF-ORG' and revision.pack_version == '1.1.0'
            assert revision.quality_status == 'ok'
            assert revision.source_id == 'fixture-r2-org'
            assert revision.source_key == manifest['samples'][sample.name]['source_key']
            assert set(revision.rights_tags) == {manifest['samples'][sample.name]['rights_tag'], f'corpus:{sample.name}'}
            fact, = revision.facts
            assert fact['record_scope'] == 'fixture' and fact['name']['value'] == record['name']
            assert [a['value'] for a in fact['former_names']] == record['aliases']
            for field in [fact['name'], *fact['former_names']]:
                with reqctx.use(dataclasses.replace(reqctx.service('test'), purpose='interactive')):
                    resolved = evidence.resolve(field['prov']['evidence_ref'])
                assert resolved.snapshot_ref == result.snapshot_ref and field['value'] in resolved.snippet
                assert resolved.source_id == 'fixture-r2-org' and resolved.source_key.startswith('fixture:r2-org:')
        repeated = replay(database, pipeline, samples)
        assert all(not r.snapshot_created and not r.revisions for r in repeated)
        assert _count(database, 'evd_snapshots') == 4
        assert _count(database, 'evd_extraction_revisions') == 4
        assert _count(database, 'evd_evidence_refs') == 9
        for event in _outbox(database):
            assert not list(payloads.validator(event['type'], {}).iter_errors(event['data']))
    finally:
        reader.close()


def test_registry_replay_uses_shared_source_validation_and_default_evidence_denial(evd, tmp_path):
    from miaoqia_pack_organizations.fixtures import MANIFEST
    import yaml
    database, pipeline, _ = evd
    sample = tmp_path / 'fixture-r2-org-a'
    shutil.copytree(MANIFEST.parent / sample.name, sample)
    shutil.copy(MANIFEST, tmp_path)
    artifact = corpus_artifact(sample)
    assert artifact.source_url is None and artifact.source_key == 'fixture:r2-org:fixture-r2-org-a'
    result, = replay(database, pipeline, [sample])
    with reqctx.use(dataclasses.replace(reqctx.service('test'), purpose='interactive')), database.tx() as conn:
        ref = conn.execute(text('SELECT id FROM evd_evidence_refs LIMIT 1')).scalar_one()
    with reqctx.use(dataclasses.replace(reqctx.service('test'), purpose='interactive')):
        with pytest.raises(PermissionError, match='未装配'):
            resolver(database, pipeline.store).resolve(ref)
    path = sample / 'meta.yaml'
    meta = yaml.safe_load(path.read_text()); meta['source_url'] = 'https://example.org/fake'
    path.write_text(yaml.safe_dump(meta))
    with pytest.raises(ValueError, match='不闭合'):
        corpus_artifact(sample)
    assert _count(database, 'evd_snapshots') == 1


@pytest.mark.parametrize('body, synthetic', [
    ('%PDF-1.7\n<p>合成测试夹具；非真实来源；不得用于生产核验</p>', True),
    ('<p>&#21512;成测试夹具；非真实来源；不得用于生产核验</p>', True),
    ('<p>合成<span>测试夹具；非真实来源；不得用于生产核验</span></p>', True),
    ('<p>声明：合成测试夹具；非真实来源；不得用于生产核验（仅供测试）</p>', True),
    ('<!-- 合成测试夹具；非真实来源；不得用于生产核验 --><p>ordinary</p>', False),
    ('<script>合成测试夹具；非真实来源；不得用于生产核验</script><p>ordinary</p>', False),
    ('<style>合成测试夹具；非真实来源；不得用于生产核验</style><p>ordinary</p>', False),
])
def test_replay_artifact_classification_uses_normalized_visible_declaration(tmp_path, body, synthetic):
    import hashlib
    import yaml
    raw = body.encode('utf-8')
    (tmp_path / 'raw.html').write_bytes(raw)
    (tmp_path / 'meta.yaml').write_text(yaml.safe_dump({
        'artifact_origin': 'public_http', 'source_id': 'ordinary-public-source',
        'source_url': 'https://example.org/document', 'fetched_at': '2026-10-26T01:00:00Z',
        'rights_tag': 'review-only', 'raw_sha256': hashlib.sha256(raw).hexdigest(),
    }))
    if synthetic:
        with pytest.raises(ValueError, match='夹具不能伪装公开来源'):
            corpus_artifact(tmp_path)
    else:
        assert corpus_artifact(tmp_path).source_url == 'https://example.org/document'


@pytest.mark.parametrize('name', ['official-contract-attachment-20261014', 'official-ordinary-multiwinner-20261014'])
def test_reviewed_actual_pdf_path_retains_normalized_artifact(name):
    import yaml
    from miaoqia.sdk.corpus import _load_document
    sample = CORPUS / name
    meta = yaml.safe_load((sample / 'meta.yaml').read_text())
    art = corpus_artifact(sample)
    doc = _load_document(sample, meta)
    assert art.media_type == 'application/pdf' and art.normalized == doc.data
    assert art.raw == (sample / 'raw.pdf').read_bytes()
    assert art.source_url == meta['source_url'] and art.normalized['blocks']
