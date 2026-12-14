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
    assert revision.pack_id == "INF-PROC" and revision.extractor == "proc.result-notice@0.2.25"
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
        "tender": "proc.tender-notice@0.5.15",
        "amendment": "proc.amendment-notice@0.1.10",
    }.get(expected_stage, "proc.result-notice@0.2.25")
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
    real = pipeline.extractors[[p.ref for p in pipeline.extractors].index("proc.result-notice@0.2.25")]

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
    real = pipeline.extractors[[p.ref for p in pipeline.extractors].index("proc.result-notice@0.2.25")]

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
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        assert pipeline.ingest(conn, bare).revisions
    unsupported = dataclasses.replace(art, normalized=None, media_type="application/msword", source_key=art.source_key + "#doc")
    with pytest.raises(ValueError, match="不支持"), reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        pipeline.ingest(conn, unsupported)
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
        assert citation.source_key.startswith("https://") and citation.source_url == citation.source_key and citation.snippet is None and citation.context is None and citation.locator is None
        excerpt = evidence.resolver(database, pipeline.store, display=lambda tags, purpose: "excerpt").resolve(ref)
        full = evidence.resolver(database, pipeline.store, display=lambda tags, purpose: "full_text").resolve(ref)
        assert excerpt.source_url and full.source_url == excerpt.source_url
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


def test_docx_ingest_and_second_stage_llm_fallback_only_runs_when_primary_misses(evd, monkeypatch):
    import io
    import zipfile
    from miaoqia.evidence.application.pipeline import Artifact, DOCX_MEDIA_TYPE, Pipeline
    from miaoqia.evidence.extensions import packs as evd_packs
    from miaoqia.evidence.infrastructure.llm_proposer import OpenAICompatibleProposer, build_proposer_from_env

    database, pipeline, _dsns = evd
    store = pipeline.store
    packs_root = CORPUS.parents[2]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>合肥市智慧水务项目公开招标公告</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>项目编号：SW-2026-01</w:t><w:br/><w:t>招标人：合肥市水务局</w:t></w:r></w:p>'
                '</w:body></w:document>'
            ).encode("utf-8"),
        )
    calls = []

    def stub_proposer(doc):
        calls.append(doc.snapshot_ref)
        return {
            "notice_type": "award",
            "title_quote": doc.blocks[0]["text"],
            "lots": [{"lot_key": "1", "bid_results": [{"stage": "award", "result_kind": "contract_award",
                      "is_winner": True, "bidder_quote": "中标单位甲公司", "price_quote": "120万元", "price_kind": "total"}]}],
        }

    fallbacks = evd_packs.load_llm_fallback(packs_root, stub_proposer)
    assert len(fallbacks) == 1
    p2 = Pipeline(store, pipeline.extractors, fallback_extractors=fallbacks)

    now = datetime.now(timezone.utc)
    # 1. Clean DOCX tender -> primary extractor succeeds cleanly -> fallback MUST NOT fire!
    docx_art = Artifact("test-docx", "docx:1", DOCX_MEDIA_TYPE, buf.getvalue(), ("public:test",), now)
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing = p2.ingest(conn, docx_art)
        assert len(ing.revisions) == 1
    assert calls == []

    # 2. Non-standard award notice where deterministic rule emits NO_RESULT -> fallback fires!
    weird_award = (
        "<h1>某非标设备中标结果公告</h1>"
        "<p>经评审确定，本次由中标单位甲公司承接，总费用120万元。</p>"
    ).encode("utf-8")
    weird_art = Artifact("test-fallback", "weird:1", "text/html", weird_award, ("public:test",), now)
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing2 = p2.ingest(conn, weird_art)
        assert len(ing2.revisions) == 2
        revs = conn.execute(
            text("SELECT extractor, quality_status, facts FROM evd_extraction_revisions WHERE snapshot_id = :s ORDER BY extractor"),
            {"s": ing2.snapshot_ref},
        ).all()
    assert len(calls) == 1
    by_ext = {r[0]: (r[1], r[2]) for r in revs}
    assert "proc.llm-verified@0.1.0" in by_ext
    assert by_ext["proc.llm-verified@0.1.0"][0] == "ok"
    assert by_ext["proc.llm-verified@0.1.0"][1][0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "中标单位甲公司"

    # 3. Failing proposer must NEVER roll back primary ingest
    def broken_proposer(_doc):
        raise RuntimeError("upstream 503")

    p3 = Pipeline(store, pipeline.extractors, fallback_extractors=evd_packs.load_llm_fallback(packs_root, broken_proposer))
    weird_art2 = Artifact("test-fallback", "weird:2", "text/html", weird_award + b"<!--2-->", ("public:test",), now)
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing3 = p3.ingest(conn, weird_art2)
        assert len(ing3.revisions) == 1

    # 4. None-returning proposer writes NO fallback revision and allows subsequent retry
    none_art = Artifact("test-fallback", "weird:none", "text/html", weird_award + b"<!--none-->", ("public:test",), now)
    p_none = Pipeline(store, pipeline.extractors, fallback_extractors=evd_packs.load_llm_fallback(packs_root, lambda _d: None))
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing_none = p_none.ingest(conn, none_art)
        assert len(ing_none.revisions) == 1
        cnt_none = conn.execute(
            text("SELECT count(*) FROM evd_extraction_revisions WHERE snapshot_id = :s AND extractor = 'proc.llm-verified@0.1.0'"),
            {"s": ing_none.snapshot_ref},
        ).scalar_one()
        assert cnt_none == 0
    # Retry with working proposer now succeeds on the same snapshot
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing_retry = p2.ingest(conn, none_art)
        assert len(ing_retry.revisions) == 1 and len(ing_retry.existing_revisions) == 1

    # 5. DB error inside fallback rolls back ONLY savepoint; primary snapshot + revision still commit!
    class SqlFailingFallback:
        id = "proc.sql-fail-fallback"
        version = "0.1.0"
        fact_types = ("tendering.notice",)
        def applies(self, _doc, _src): return True
        def extract(self, _doc, _ctx): return ExtractionResult(facts=[{"bad": "\x00"}])

    from miaoqia.sdk import ExtractionResult
    bad_pe = dataclasses.replace(fallbacks[0], extractor=SqlFailingFallback())
    p_sql_fail = Pipeline(store, pipeline.extractors, fallback_extractors=(bad_pe,))
    sql_art = Artifact("test-fallback", "weird:sql", "text/html", weird_award + b"<!--sql-->", ("public:test",), now)
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing_sql = p_sql_fail.ingest(conn, sql_art)
        assert len(ing_sql.revisions) == 1
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        assert conn.execute(text("SELECT count(*) FROM evd_snapshots WHERE id = :s"), {"s": ing_sql.snapshot_ref}).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM evd_extraction_revisions WHERE snapshot_id = :s"), {"s": ing_sql.snapshot_ref}).scalar_one() == 1

    # 6. Env toggle disabled by default; validates base_url/timeout strictly & works over loopback HTTP without following redirects
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from miaoqia.evidence.infrastructure.llm_proposer import _extract_json_object, _render_blocks

    monkeypatch.delenv("MIAOQIA_LLM_VERIFY_ENABLED", raising=False)
    assert build_proposer_from_env() is None
    for bad_url in ("ftp://x.test/v1", "https://user:pass@x.test/v1", "https://x.test/v1?a=1", "https://x.test/v1#f"):
        with pytest.raises(ValueError, match="base_url"):
            OpenAICompatibleProposer(base_url=bad_url, api_key="", model="m")
    for bad_t in (float("nan"), float("inf"), 0, -1, 181, True):
        with pytest.raises(ValueError, match="timeout"):
            OpenAICompatibleProposer(base_url="https://x.test/v1", api_key="", model="m", timeout_seconds=bad_t)
    assert _extract_json_object('```json\n{"notice_type": "tender"}\n```') == {"notice_type": "tender"}
    assert _extract_json_object("not json") is None

    def _sse_completed(payload_json: str) -> bytes:
        resp_obj = {
            "id": "resp_test_1",
            "object": "response",
            "created_at": 1700000000,
            "model": "gpt-6.1-terra",
            "status": "completed",
            "output": [{
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": payload_json, "annotations": []}],
            }],
            "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
        }
        events = [
            f"event: response.created\ndata: {json.dumps({'type': 'response.created', 'sequence_number': 0, 'response': {**resp_obj, 'status': 'in_progress', 'output': []}})}\n\n",
            f"event: response.completed\ndata: {json.dumps({'type': 'response.completed', 'sequence_number': 1, 'response': resp_obj})}\n\n",
        ]
        return "".join(events).encode("utf-8")

    minimal_candidate = json.dumps({
        "is_procurement_notice": True,
        "notice_type": "award",
        "procurement_category": None,
        "trading_system": None,
        "method": None,
        "title_quote": "T",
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
        "amendment_summary_quote": None,
        "result_details_pending_quote": None,
        "contacts": [],
        "subject_categories": [],
        "contract": None,
        "lots": [],
        "flexible_attributes": [],
        "semantic_tags": [],
        "search_keywords": [],
        "decision_brief": None,
    })

    class StubLLM(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_POST(self):
            if self.path == "/redirect/responses":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/leak")
                self.end_headers()
                return
            assert self.path == "/v1/responses", f"unexpected path {self.path}"
            body = _sse_completed(minimal_candidate)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), StubLLM)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        from miaoqia.sdk import Document, html_to_document
        sample_doc = Document(html_to_document("<h1>T</h1><p>正文</p>", "snp_" + "0" * 26))
        assert "[block 0 heading] T" in _render_blocks(sample_doc)
        ok_prop = OpenAICompatibleProposer(
            base_url=f"http://127.0.0.1:{port}/v1", api_key="sk-test", model="gpt-6.1-terra",
            max_retries=0, min_interval_seconds=0.0,
        )
        got = ok_prop(sample_doc)
        assert got is not None and got["notice_type"] == "award" and got["title_quote"] == "T"
        # Redirect MUST NOT be followed (returns None cleanly)
        redir_prop = OpenAICompatibleProposer(
            base_url=f"http://127.0.0.1:{port}/redirect", api_key="sk-secret", model="m",
            max_retries=0, min_interval_seconds=0.0,
        )
        assert redir_prop(sample_doc) is None
    finally:
        srv.shutdown()
        srv.server_close()

    monkeypatch.setenv("MIAOQIA_LLM_VERIFY_ENABLED", "true")
    monkeypatch.setenv("MIAOQIA_LLM_VERIFY_BASE_URL", "https://api.example.invalid/v1")
    monkeypatch.setenv("MIAOQIA_LLM_VERIFY_MODEL", "gpt-6.1-terra")
    monkeypatch.setenv("MIAOQIA_LLM_VERIFY_API_KEY", "sk-test")
    prop = build_proposer_from_env()
    assert isinstance(prop, OpenAICompatibleProposer) and prop.endpoint == "https://api.example.invalid/v1/responses"


def _make_phase5b_pdf(lines: list[str]) -> bytes:
    import io
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject

    w = PdfWriter()
    cmap = (
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin begincmap\n/CMapType 2 def\n"
        "1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
        "1 beginbfrange <0000> <FFFF> <0000> endbfrange\n"
        "endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    touni = DecodedStreamObject()
    touni.set_data(cmap.encode("ascii"))
    touni_ref = w._add_object(touni)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type0"),
        NameObject("/BaseFont"): NameObject("/STSong-Light"),
        NameObject("/Encoding"): NameObject("/Identity-H"),
        NameObject("/ToUnicode"): touni_ref,
        NameObject("/DescendantFonts"): ArrayObject([w._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/CIDFontType0"),
            NameObject("/BaseFont"): NameObject("/STSong-Light"),
            NameObject("/CIDSystemInfo"): DictionaryObject({}),
        }))]),
    })
    font_ref = w._add_object(font)
    page = w.add_blank_page(width=595, height=842)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
    })
    ops = ["BT /F1 12 Tf 50 750 Td"]
    for line in lines:
        if line:
            ops.append(f"0 -20 Td <{line.encode('utf-16-be').hex()}> Tj")
    ops.append("ET")
    st = DecodedStreamObject()
    st.set_data("\n".join(ops).encode("ascii"))
    page[NameObject("/Contents")] = w._add_object(st)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _make_phase5b_xlsx(sheet_name: str, rows: list[list[object]]) -> bytes:
    import io
    import zipfile
    from xml.sax.saxutils import escape

    buf = io.BytesIO()
    row_xml = []
    for r_i, row in enumerate(rows, start=1):
        cells = []
        for c_i, val in enumerate(row, start=1):
            col = chr(64 + c_i)
            ref = f"{col}{r_i}"
            if isinstance(val, (int, float)):
                cells.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>')
        row_xml.append(f'<row r="{r_i}">{"".join(cells)}</row>')
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>',
        )
    return buf.getvalue()


def test_phase5b_standalone_pdf_xlsx_scanned_grounding_and_simhash_isolation(evd):
    import hashlib
    from miaoqia.evidence.application.pipeline import Attachment, HTML_ATT_PIPELINE, HTML_PIPELINE, PDF_MEDIA_TYPE, XLSX_MEDIA_TYPE
    from miaoqia.sdk import Document

    database, pipeline, _dsns = evd
    now = datetime.now(timezone.utc)
    res_reader = resolver(database, pipeline.store, display=lambda _tags, _p: "full_text")

    # 1. Standalone PDF + standalone XLSX ingest with verbatim ev_ resolution & zero orphans
    pdf_raw = _make_phase5b_pdf([
        "杭州市医疗设备采购中标结果公告",
        "项目编号：HZ-2026-888",
        "采购人：杭州市第一人民医院",
        "中标人：杭州精诚医疗器械有限公司",
        "中标金额：280万元",
    ])
    pdf_art = Artifact("phase5b-pdf", "pdf:1", PDF_MEDIA_TYPE, pdf_raw, ("public:test",), now)
    xlsx_raw = _make_phase5b_xlsx("浙江省智慧交通二期招标公告", [
        ["项目名称", "浙江省智慧交通二期"],
        ["项目编号", "ZJ-2026-999"],
        ["采购人", "浙江省交通运输厅"],
        ["预算金额", "620万元"],
    ])
    xlsx_art = Artifact("phase5b-xlsx", "xlsx:1", XLSX_MEDIA_TYPE, xlsx_raw, ("public:test",), now)

    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing_pdf = pipeline.ingest(conn, pdf_art)
        ing_xlsx = pipeline.ingest(conn, xlsx_art)
        assert ing_pdf.revisions and ing_xlsx.revisions
        revs = conn.execute(
            text("SELECT snapshot_id, facts, quality_status FROM evd_extraction_revisions WHERE snapshot_id IN (:s1, :s2)"),
            {"s1": ing_pdf.snapshot_ref, "s2": ing_xlsx.snapshot_ref},
        ).all()
        by_snap = {r[0]: (r[1], r[2]) for r in revs}
        assert by_snap[ing_pdf.snapshot_ref][0][0]["buyer"]["name_raw"] == "杭州市第一人民医院"
        assert by_snap[ing_xlsx.snapshot_ref][0][0]["buyer"]["name_raw"] == "浙江省交通运输厅"
        all_ev_refs = conn.execute(
            text("SELECT id FROM evd_evidence_refs WHERE snapshot_id IN (:s1, :s2)"),
            {"s1": ing_pdf.snapshot_ref, "s2": ing_xlsx.snapshot_ref},
        ).scalars().all()

    # Every fact evidence_ref exists in evd_evidence_refs (zero orphans) and resolves cleanly after commit
    for snap_facts, _qs in by_snap.values():
        for _path, ref in evidence_links(snap_facts):
            assert ref in all_ev_refs
            with reqctx.use(reqctx.Context(reqctx.Principal("u1", "user"), "tnt_1", "cell-01", "interactive")):
                resolved = res_reader.resolve(ref)
            assert resolved is not None and resolved.snippet

    # 2. Scanned PDF emits SCANNED_PDF_NO_TEXT warning in assess AND when attached to an HTML notice
    scanned_raw = _make_phase5b_pdf(["   "])
    scanned_art = Artifact("phase5b-scan", "scan:1", PDF_MEDIA_TYPE, scanned_raw, ("public:test",), now)
    scanned_assess = pipeline.assess(scanned_art, selected=False)
    assert any(w["code"] == "SCANNED_PDF_NO_TEXT" for w in scanned_assess["warnings"])
    scan_ref = "raw/" + hashlib.sha256(scanned_raw).hexdigest()
    pipeline.store.put(scan_ref, scanned_raw)
    html_with_scan = (
        "<html><body><h1>某医院医用设备招标公告</h1>"
        "<p>采购人：某市人民医院</p><p>预算金额：200万元</p></body></html>"
    ).encode("utf-8")
    scan_html_art = Artifact(
        "shell-src", "notice:scan-att", "text/html", html_with_scan, ("public:test",), now,
        attachments=(Attachment("p1", True, "available", "扫描招标书.pdf", scan_ref, "sha256:" + scan_ref[4:], PDF_MEDIA_TYPE, len(scanned_raw)),),
    )
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing_scan = pipeline.ingest(conn, scanned_art)
        assert ing_scan.snapshot_created
        ing_scan_html = pipeline.ingest(conn, scan_html_art)
        (qstat, warns) = conn.execute(
            text("SELECT quality_status, warnings FROM evd_extraction_revisions WHERE snapshot_id = :s LIMIT 1"),
            {"s": ing_scan_html.snapshot_ref},
        ).one()
        assert qstat == "warning" and any(w["code"] == "SCANNED_PDF_NO_TEXT" for w in warns)

    # 3. Thin-shell HTML notices with identical shells but DIFFERENT PDF attachments produce DIFFERENT SimHashes & pipeline_version
    shell_html = (
        "<html><body><h1>政府采购中标结果公告</h1>"
        "<p>采购人：详见附件</p><p>中标人：详见附件</p><p>中标金额：详见附件</p></body></html>"
    ).encode("utf-8")
    pdf_a = _make_phase5b_pdf(["某医院CT采购中标结果公告", "采购人：宁波市第一医院", "中标人：东软医疗系统股份有限公司", "中标金额：510万元"])
    pdf_b = _make_phase5b_pdf(["某道路桥梁工程中标结果公告", "采购人：温州市交通投资集团", "中标人：中交二公局有限公司", "中标金额：9800万元"])
    ref_a = "raw/" + hashlib.sha256(pdf_a).hexdigest()
    ref_b = "raw/" + hashlib.sha256(pdf_b).hexdigest()
    pipeline.store.put(ref_a, pdf_a)
    pipeline.store.put(ref_b, pdf_b)

    art_a = Artifact(
        "shell-src", "notice:A", "text/html", shell_html, ("public:test",), now,
        attachments=(Attachment("p1", True, "available", "中标A.pdf", ref_a, "sha256:" + ref_a[4:], PDF_MEDIA_TYPE, len(pdf_a)),),
    )
    art_b = Artifact(
        "shell-src", "notice:B", "text/html", shell_html, ("public:test",), now,
        attachments=(Attachment("p1", True, "available", "中标B.pdf", ref_b, "sha256:" + ref_b[4:], PDF_MEDIA_TYPE, len(pdf_b)),),
    )
    art_plain = Artifact("shell-src", "notice:plain", "text/html", shell_html, ("public:test",), now)

    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing_a = pipeline.ingest(conn, art_a)
        ing_b = pipeline.ingest(conn, art_b)
        ing_plain = pipeline.ingest(conn, art_plain)
        snaps = conn.execute(
            text("SELECT id, pipeline_version, body_sha256 FROM evd_snapshots WHERE id IN (:sa, :sb, :sp)"),
            {"sa": ing_a.snapshot_ref, "sb": ing_b.snapshot_ref, "sp": ing_plain.snapshot_ref},
        ).all()
        smap = {r[0]: (r[1], r[2]) for r in snaps}
        assert smap[ing_a.snapshot_ref][0] == HTML_ATT_PIPELINE
        assert smap[ing_b.snapshot_ref][0] == HTML_ATT_PIPELINE
        assert smap[ing_plain.snapshot_ref][0] == HTML_PIPELINE
        # Crucially: thin-shell HTML notices with distinct PDFs get distinct body_sha256!
        assert smap[ing_a.snapshot_ref][1] != smap[ing_b.snapshot_ref][1]
        assert smap[ing_a.snapshot_ref][1] != smap[ing_plain.snapshot_ref][1]

        facts_a = conn.execute(
            text("SELECT facts FROM evd_extraction_revisions WHERE snapshot_id = :s LIMIT 1"),
            {"s": ing_a.snapshot_ref},
        ).scalar_one()
        assert facts_a[0]["buyer"]["name_raw"] == "宁波市第一医院"
        assert facts_a[0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "东软医疗系统股份有限公司"
        assert facts_a[0]["lots"][0]["bid_results"][0]["price"]["value"] == "5100000"

    # 4. Huge attachment text is bounded via ATTACHMENT_TEXT_TRUNCATED well below 4 MiB OBJECT_READ_MAX
    big_rows = [[f"品目{i}", "详细技术规格参数说明_" + ("X" * 300), "参数补充_" + ("Y" * 300)] for i in range(500)]
    big_xlsx = _make_phase5b_xlsx("大表1", big_rows)
    ref_big = "raw/" + hashlib.sha256(big_xlsx).hexdigest()
    pipeline.store.put(ref_big, big_xlsx)
    # 2 identical attachments so combined JSON easily exceeds 1.5MB MAX_MERGED_ATTACHMENT_JSON_BYTES
    art_big = Artifact(
        "shell-src", "notice:big", "text/html", shell_html, ("public:test",), now,
        attachments=(
            Attachment("big1", False, "available", "大附件1.xlsx", ref_big, "sha256:" + ref_big[4:], XLSX_MEDIA_TYPE, len(big_xlsx)),
            Attachment("big2", False, "available", "大附件2.xlsx", ref_big, "sha256:" + ref_big[4:], XLSX_MEDIA_TYPE, len(big_xlsx)),
            Attachment("big3", False, "available", "大附件3.xlsx", ref_big, "sha256:" + ref_big[4:], XLSX_MEDIA_TYPE, len(big_xlsx)),
            Attachment("big4", False, "available", "大附件4.xlsx", ref_big, "sha256:" + ref_big[4:], XLSX_MEDIA_TYPE, len(big_xlsx)),
            Attachment("big5", False, "available", "大附件5.xlsx", ref_big, "sha256:" + ref_big[4:], XLSX_MEDIA_TYPE, len(big_xlsx)),
        ),
    )
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing_big = pipeline.ingest(conn, art_big)
        doc_ref = conn.execute(
            text("SELECT document_ref FROM evd_snapshots WHERE id = :s"),
            {"s": ing_big.snapshot_ref},
        ).scalar_one()
        doc_bytes = pipeline.store.get(doc_ref)
        assert len(doc_bytes) < 4 * 1024 * 1024
        big_warns = conn.execute(
            text("SELECT warnings FROM evd_extraction_revisions WHERE snapshot_id = :s LIMIT 1"),
            {"s": ing_big.snapshot_ref},
        ).scalar_one()
        assert any(w["code"] == "ATTACHMENT_TEXT_TRUNCATED" for w in big_warns)

    # 5. Encrypted PDF, oversized >20MB attachment, and missing objectstore ref degrade cleanly to structured warnings
    import io
    from pypdf import PdfWriter
    from miaoqia.sdk.normalize import MAX_ATTACHMENT_BYTES

    pw_writer = PdfWriter()
    pw_writer.add_blank_page(width=200, height=200)
    pw_writer.encrypt("secret")
    pw_buf = io.BytesIO()
    pw_writer.write(pw_buf)
    enc_raw = pw_buf.getvalue()
    enc_ref = "raw/" + hashlib.sha256(enc_raw).hexdigest()
    pipeline.store.put(enc_ref, enc_raw)
    missing_ref = "raw/" + "0" * 64
    oversize_ref = "raw/" + "1" * 64

    art_degrade = Artifact(
        "shell-src",
        "notice:degrade",
        "text/html",
        html_with_scan,
        ("public:test",),
        now,
        attachments=(
            Attachment("p1", True, "available", "加密.pdf", enc_ref, "sha256:" + enc_ref[4:], PDF_MEDIA_TYPE, len(enc_raw)),
            Attachment("p2", False, "available", "超大.pdf", oversize_ref, "sha256:" + oversize_ref[4:], PDF_MEDIA_TYPE, MAX_ATTACHMENT_BYTES + 1),
            Attachment("p3", False, "available", "缺失.pdf", missing_ref, "sha256:" + missing_ref[4:], PDF_MEDIA_TYPE, 128),
        ),
    )
    with reqctx.use(reqctx.service("evidence")), database.tx() as conn:
        ing_deg = pipeline.ingest(conn, art_degrade)
        d_status, d_warns = conn.execute(
            text("SELECT quality_status, warnings FROM evd_extraction_revisions WHERE snapshot_id = :s LIMIT 1"),
            {"s": ing_deg.snapshot_ref},
        ).one()
        assert d_status == "warning"
        codes = {w["code"] for w in d_warns}
        assert {"PDF_ENCRYPTED", "ATTACHMENT_TOO_LARGE", "ATTACHMENT_MISSING"} <= codes
