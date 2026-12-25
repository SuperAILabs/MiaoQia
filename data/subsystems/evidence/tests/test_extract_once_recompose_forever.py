"""Real-PG zero-trust tests for Extract-Once, Recompose-Forever LLM architecture (evd 0012)."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from alembic import command
from alembic.config import Config
from opentelemetry import context as otel_context
import psycopg
from sqlalchemy import text

from miaoqia.domain_intelligence import MIGRATIONS as DOM_MIGRATIONS
from miaoqia.evidence import MIGRATIONS as EVD_MIGRATIONS
from miaoqia.evidence.application import cleaning, overlay_composer
from miaoqia.evidence.application.live import root_traceparent
from miaoqia.evidence.application.pipeline import Artifact, Pipeline
from miaoqia.evidence.extensions import packs as evd_packs
from miaoqia.kernel import db, ids, reqctx, tracing
from miaoqia.kernel.objectstore import FilesystemObjectStore
from miaoqia.runtime_data.invariant_gate import check_inv01_evidence_integrity
from miaoqia.sdk import Document, ExtractionContext
from miaoqia_pack_procurement.extractors.micro_arbiters import (
    MicroSubjectCategory,
    TaxonomyAndPolicyMicroSchema,
)
from miaoqia_pack_procurement.invariants import NoticeInvariantSpec

REPO = Path(__file__).resolve().parents[4]
PACKS = REPO / "packs"


def _ingest(database: db.Database, pipeline: Pipeline, art: Artifact):
    with reqctx.use(reqctx.service("evidence")):
        token = otel_context.attach(tracing.context_from(root_traceparent()))
        try:
            with database.tx() as conn:
                return pipeline.ingest(conn, art)
        finally:
            otel_context.detach(token)


class _FailIfCalledProposer:
    model = "must-not-be-called"

    def stream_structured(self, **kwargs):
        raise AssertionError("LLM HTTP proposer MUST NOT be called during zero-token cache/recompose path")


def test_0012_vault_cross_batch_cache_hit_and_zero_token_reverify(pg_factory, tmp_path):
    """evd 0012 persists raw proposals by (body_sha256, kind, prompt_ver); later cross-source mirrors
    hit PostgreSQL vault at 0 tokens with _FailIfCalledProposer; --reverify-proposals replays from raw JSON."""
    evd_dsns = pg_factory()
    dom_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    db.migrate(dom_dsns["owner"], DOM_MIGRATIONS)

    # Verify clean 0012 -> 0011 -> head migration roundtrip
    cfg = Config()
    cfg.set_main_option("script_location", str(EVD_MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", evd_dsns["owner"])
    command.downgrade(cfg, "0011")
    command.upgrade(cfg, "head")

    evd_db = db.Database(evd_dsns["app"])
    dom_db = db.Database(dom_dsns["app"])
    store = FilesystemObjectStore(tmp_path / "obj_vault")
    pipeline = Pipeline(store, evd_packs.load(PACKS))

    html = (
        "<html><body>"
        "<h1>某市中心医院监护仪设备采购招标公告</h1>"
        "<p>采购人：某市中心医院</p>"
        "<p>预算金额：180万元；专门面向中小企业采购。</p>"
        "</body></html>"
    ).encode("utf-8")

    snap_a = _ingest(
        evd_db,
        pipeline,
        Artifact(
            source_id="zhejiang-government-procurement",
            source_key="vault-leader-1",
            media_type="text/html",
            raw=html,
            rights_tags=("public:zhejiang-government-procurement",),
            observed_at=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            source_url="https://a.example.gov.cn/1",
        ),
    )

    class _TaxProposer:
        model = "gpt-6.1-terra"

        def __init__(self) -> None:
            self.calls = 0

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort=None):
            self.calls += 1
            return (
                TaxonomyAndPolicyMicroSchema(
                    is_procurement_notice=True,
                    procurement_category="goods",
                    subject_categories=[MicroSubjectCategory(code="medical_equipment", evidence_quote="监护仪设备采购")],
                    sme_reserved="exclusive",
                    sme_quote="专门面向中小企业采购",
                    requires_oem_auth="unknown",
                    auth_quote=None,
                ),
                {"input_tokens": 210, "output_tokens": 65, "reasoning_tokens": 12},
                18,
                None,
            )

    p1 = _TaxProposer()
    with reqctx.use(reqctx.service("evidence")):
        r1 = overlay_composer.run_micro_arbitration_v3(
            evd_db,
            store,
            PACKS,
            p1,
            snapshot_ids=[snap_a.snapshot_ref],
            kinds_override=["taxonomy_and_policy"],
        )
    assert p1.calls == 1
    assert r1["llm_calls"] == 1
    assert r1["proposal_cache_hits"] == 0
    assert r1["heads_updated"] == 1

    with psycopg.connect(evd_dsns["owner"]) as conn:
        prop_row = conn.execute(
            "SELECT proposal_id, micro_schema_kind, input_tokens, raw_candidate_json FROM evd_llm_raw_proposals"
        ).fetchone()
        assert prop_row is not None
        assert prop_row[0].startswith("prp_")
        assert prop_row[1] == "taxonomy_and_policy"
        assert prop_row[2] == 210
        assert prop_row[3]["sme_reserved"] == "exclusive"
        ov_prop_id = conn.execute(
            "SELECT proposal_id FROM evd_enrichment_overlays WHERE snapshot_id = %s AND status = 'active'",
            (snap_a.snapshot_ref,),
        ).fetchone()[0]
        assert ov_prop_id == prop_row[0]

    # Next day, a cross-portal mirror arrives with identical body_sha256 in a separate process/batch:
    snap_b = _ingest(
        evd_db,
        pipeline,
        Artifact(
            source_id="national-public-resources",
            source_key="vault-mirror-next-day",
            media_type="text/html",
            raw=html,
            rights_tags=("public:national-public-resources",),
            observed_at=datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc),
            source_url="https://b.example.gov.cn/mirror-1",
        ),
    )
    with reqctx.use(reqctx.service("evidence")):
        r2 = overlay_composer.run_micro_arbitration_v3(
            evd_db,
            store,
            PACKS,
            _FailIfCalledProposer(),
            snapshot_ids=[snap_b.snapshot_ref],
            kinds_override=["taxonomy_and_policy"],
        )
    assert r2["llm_calls"] == 0
    assert r2["proposal_cache_hits"] == 1
    assert r2["heads_updated"] == 1

    # Simulate fixing a verifier bug: corrupt overlay_facts in DB, then recover 100% from evd_llm_raw_proposals at 0 tokens!
    with psycopg.connect(evd_dsns["owner"]) as conn:
        conn.execute(
            "UPDATE evd_enrichment_overlays SET overlay_facts = '{}'::jsonb WHERE snapshot_id = %s AND status = 'active'",
            (snap_a.snapshot_ref,),
        )
    with reqctx.use(reqctx.service("evidence")):
        rev_first = overlay_composer.reverify_proposals_zero_token(
            evd_db, store, PACKS, snapshot_ids=[snap_a.snapshot_ref],
        )
        # Second identical reverify is an idempotent no-op (unchanged_heads == 1, zero duplicate revisions!)
        rev_second = overlay_composer.reverify_proposals_zero_token(
            evd_db, store, PACKS, snapshot_ids=[snap_a.snapshot_ref],
        )
    assert rev_first["reverified_snapshots"] == 1
    assert rev_first["errors"] == 0
    assert rev_second["unchanged_heads"] == 1

    with reqctx.use(reqctx.service("audit")):
        inv01 = check_inv01_evidence_integrity(dom_db, evd_db)
    assert inv01["status"] == "PASS", inv01

    evd_db.close()
    dom_db.close()


def test_p0_rule_upgrade_recomposition_emits_new_revision_and_never_recalls_llm(pg_factory, tmp_path):
    """Fixes P0 bug where _overlay_extractor_ref omitted rule_revision_id & fact_digest, causing
    ON CONFLICT DO NOTHING to drop recomposed facts and skip EXTRACTION_REVISED; also verifies
    run_micro_arbitration_v3 recomposes at 0 tokens when rule_revision_id advances."""
    evd_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    evd_db = db.Database(evd_dsns["app"])
    store = FilesystemObjectStore(tmp_path / "obj_recomp")
    pipeline = Pipeline(store, evd_packs.load(PACKS))

    html = (
        "<html><body>"
        "<h1>某医院设备采购项目中标结果公告</h1>"
        "<p>采购人：杭州市第三人民医院；编码：HZ-2026-NEW999</p>"
        "<p>中标供应商：浙江甲医疗科技有限公司；中标金额：96万元；专门面向中小企业采购。</p>"
        "</body></html>"
    ).encode("utf-8")
    snap = _ingest(
        evd_db,
        pipeline,
        Artifact(
            source_id="zhejiang-government-procurement",
            source_key="p0-recomp-1",
            media_type="text/html",
            raw=html,
            rights_tags=("public:zhejiang-government-procurement",),
            observed_at=datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc),
            source_url="https://example.gov.cn/p0-recomp-1",
        ),
    )
    sid = snap.snapshot_ref

    class _OnceTaxProposer:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort=None):
            return (
                TaxonomyAndPolicyMicroSchema(
                    is_procurement_notice=True,
                    procurement_category="goods",
                    subject_categories=[MicroSubjectCategory(code="medical_equipment", evidence_quote="设备采购项目")],
                    sme_reserved="exclusive",
                    sme_quote="专门面向中小企业采购",
                    requires_oem_auth="unknown",
                    auth_quote=None,
                ),
                {"input_tokens": 100, "output_tokens": 30, "reasoning_tokens": 5},
                10,
                None,
            )

    with reqctx.use(reqctx.service("evidence")):
        overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _OnceTaxProposer(),
            snapshot_ids=[sid], kinds_override=["taxonomy_and_policy"],
        )

    with psycopg.connect(evd_dsns["owner"]) as conn:
        eff_rev_before, outbox_cnt_before = conn.execute(
            """
            SELECT (SELECT effective_revision_id FROM evd_snapshot_heads WHERE snapshot_id = %s),
                   (SELECT count(*) FROM kernel_outbox WHERE envelope->>'type' = 'evidence.extraction.revised.v1')
            """,
            (sid,),
        ).fetchone()
        base_rule_fact = conn.execute(
            """
            SELECT facts->0 FROM evd_extraction_revisions
            WHERE snapshot_id = %s AND extractor NOT LIKE 'proc.overlay-v3.%%'
            ORDER BY created_at DESC LIMIT 1
            """,
            (sid,),
        ).fetchone()[0]

    # Simulate a deterministic rule upgrade producing a new rule revision with an upgraded project_code
    doc_dict = json.loads(store.get(f"normalized/doc.html/1.0.0/{sid}.json").decode("utf-8"))
    doc_dict["snapshot_ref"] = sid
    doc = Document(doc_dict)
    ctx = ExtractionContext(doc, "proc.result-notice@9.9.9")
    sp_code = NoticeInvariantSpec.verify_quote_span(doc, "HZ-2026-NEW999")
    assert sp_code is not None
    upgraded_rule = dict(base_rule_fact)
    upgraded_rule["project_code"] = ctx.text(sp_code, method="rule")
    new_rule_rev_id = ids.new("exr")

    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        overlay_composer._insert_evidence_refs(conn, sid, "doc.html@1.0.0", ctx.evidence)
        conn.execute(
            text("""
                INSERT INTO public.evd_extraction_revisions (
                    id, snapshot_id, extractor, pack_id, pack_version,
                    facts, quality_status, warnings, created_at
                ) VALUES (
                    :id, :sid, 'proc.result-notice@9.9.9', 'INF-PROC', '0.1.0',
                    CAST(:facts AS jsonb), 'ok', '[]'::jsonb, now() + interval '2 seconds'
                )
            """),
            {"id": new_rule_rev_id, "sid": sid, "facts": json.dumps([upgraded_rule], ensure_ascii=False)},
        )

    # Auto-queue run_micro_arbitration_v3 sees h.rule_revision_id != lr.rule_rev_id and MUST recompose at 0 tokens!
    with reqctx.use(reqctx.service("evidence")):
        recomp_res = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _FailIfCalledProposer(),
            snapshot_ids=[], max_snapshots=10,
        )
    assert recomp_res["llm_calls"] == 0
    assert recomp_res["recomposed_snapshots"] == 1
    assert recomp_res["heads_updated"] == 1

    with psycopg.connect(evd_dsns["owner"]) as conn:
        head_rule_rev, eff_rev_after, outbox_cnt_after = conn.execute(
            """
            SELECT (SELECT rule_revision_id FROM evd_snapshot_heads WHERE snapshot_id = %s),
                   (SELECT effective_revision_id FROM evd_snapshot_heads WHERE snapshot_id = %s),
                   (SELECT count(*) FROM kernel_outbox WHERE envelope->>'type' = 'evidence.extraction.revised.v1')
            """,
            (sid, sid),
        ).fetchone()
        assert head_rule_rev == new_rule_rev_id
        assert eff_rev_after != eff_rev_before
        assert outbox_cnt_after == outbox_cnt_before + 1
        composed_after = conn.execute(
            "SELECT facts->0 FROM evd_extraction_revisions WHERE id = %s",
            (eff_rev_after,),
        ).fetchone()[0]
        # Both the upgraded rule project_code AND the preserved LLM medical_equipment/SME overlay are present!
        assert composed_after["project_code"]["value"] == "HZ-2026-NEW999"
        assert composed_after["subject_categories"][0]["category"]["code"] == "medical_equipment"
        assert composed_after["lots"][0]["conditions"]["sme_policy"]["value"] == "专门面向中小企业采购"
        superseded_cnt = conn.execute(
            "SELECT count(*) FROM evd_enrichment_overlays WHERE snapshot_id = %s AND status = 'superseded'",
            (sid,),
        ).fetchone()[0]
        assert superseded_cnt == 0
    evd_db.close()


def test_backfill_body_sha256_and_bridge_legacy_llm_revisions_zero_token(pg_factory, tmp_path):
    """Backfills NULL body_sha256 and bridges legacy proc.llm-cleaner@* model fields onto newer rule revisions
    without resurrecting stale rule fields or leaving orphan ev_* refs."""
    evd_dsns = pg_factory()
    dom_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    db.migrate(dom_dsns["owner"], DOM_MIGRATIONS)
    evd_db = db.Database(evd_dsns["app"])
    dom_db = db.Database(dom_dsns["app"])
    store = FilesystemObjectStore(tmp_path / "obj_bridge")

    sid = "snp_" + "M" * 26
    doc_payload = {
        "snapshot_ref": sid,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某院彩色多普勒超声采购结果公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：宁波市第一医院 中标供应商：宁波瑞康医疗有限公司 中标金额：150万元"},
        ],
    }
    doc_bytes = json.dumps(doc_payload, ensure_ascii=False).encode("utf-8")
    sha = hashlib.sha256(doc_bytes).hexdigest()
    dref = f"normalized/doc.html/1.0.0/{sid}.json"
    rref = f"raw/{sha}"
    store.put(dref, doc_bytes)
    store.put(rref, doc_bytes)

    doc = Document(doc_payload)
    old_rule_ctx = ExtractionContext(doc, "proc.result-notice@0.1.0")
    legacy_ctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.4")
    t_sp = NoticeInvariantSpec.verify_quote_span(doc, "某院彩色多普勒超声采购结果公告")
    cat_sp = NoticeInvariantSpec.verify_quote_span(doc, "彩色多普勒超声")
    b_sp = NoticeInvariantSpec.verify_quote_span(doc, "宁波市第一医院")
    w_sp = NoticeInvariantSpec.verify_quote_span(doc, "宁波瑞康医疗有限公司")
    amt_sp = NoticeInvariantSpec.verify_quote_span(doc, "150万元")
    assert all(x is not None for x in (t_sp, cat_sp, b_sp, w_sp, amt_sp))

    # Legacy LLM revision had BOTH a paid model category/award_amount AND a stale old rule budget (which new rules dropped!)
    legacy_fact = {
        "id": "ntc_" + "M" * 26,
        "notice_type": "award",
        "title": old_rule_ctx.text(t_sp, method="rule"),
        "buyer": {"name_raw": "旧规则脏采购人", "prov": old_rule_ctx.prov(b_sp, 0.7, method="rule")},
        "budget": {"value": "99999999", "currency": "CNY", "prov": old_rule_ctx.prov(amt_sp, 0.7, method="rule")},
        "award_amount": {"value": "1500000", "currency": "CNY", "raw": "150万元", "prov": legacy_ctx.prov(amt_sp, 0.9, method="model")},
        "procurement_category": "goods",
        "subject_categories": [{
            "category": {"scheme": "miaoqia.procurement.subject", "scheme_version": "0.1.0", "code": "medical_equipment"},
            "source_field": "/title/value",
            "prov": legacy_ctx.prov(cat_sp, 0.9, method="model"),
        }],
        "lots": [{"lot_key": "1", "bid_results": [{"id": "bdr_" + "M" * 26, "stage": "award", "is_winner": True, "bidder": old_rule_ctx.org(w_sp, method="rule")}]}],
    }

    rule_ctx = ExtractionContext(doc, "proc.result-notice@0.3.0")
    new_rule_fact = {
        "id": "ntc_" + "M" * 26,
        "notice_type": "award",
        "title": rule_ctx.text(t_sp, method="rule"),
        "buyer": {"name_raw": "宁波市第一医院", "prov": rule_ctx.prov(b_sp, 0.95, method="rule")},
        "lots": [{"lot_key": "1", "bid_results": [{"id": "bdr_" + "M" * 26, "stage": "award", "is_winner": True, "bidder": rule_ctx.org(w_sp, method="rule")}]}],
    }

    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO evd_snapshots
                    (id, seq, source_id, source_key, normalized_hash, raw_sha256, body_sha256,
                     artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at)
                VALUES (:id, 1, 'bridge-src', 'k-leg-1', :nh, :nh, NULL,
                        :aref, :dref, 'text/html', 'doc.html@1.0.0', '["public"]'::jsonb, now())
            """),
            {"id": sid, "nh": f"sha256:{sha}", "aref": rref, "dref": dref},
        )
        overlay_composer._insert_evidence_refs(
            conn, sid, "doc.html@1.0.0", {**old_rule_ctx.evidence, **legacy_ctx.evidence, **rule_ctx.evidence}
        )
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions
                    (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings, created_at)
                VALUES
                    (:lid, :sid, 'proc.llm-cleaner@0.8.4', 'INF-PROC', '0.1.0', CAST(:lfacts AS jsonb), 'ok', '[]'::jsonb, now() - interval '1 day'),
                    (:rid, :sid, 'proc.result-notice@0.3.0', 'INF-PROC', '0.1.0', CAST(:rfacts AS jsonb), 'ok', '[]'::jsonb, now())
            """),
            {
                "lid": "exr_" + "1" * 26,
                "rid": "exr_" + "2" * 26,
                "sid": sid,
                "lfacts": json.dumps([legacy_fact], ensure_ascii=False),
                "rfacts": json.dumps([new_rule_fact], ensure_ascii=False),
            },
        )

    # 1. Bridge legacy LLM revision directly while body_sha256 is still NULL (tests inline sidecar insert, 0 UPDATE on evd_snapshots)
    br_stats = overlay_composer.bridge_legacy_llm_revisions(evd_db, store, PACKS, limit=100, source_id="bridge-src")
    assert br_stats["scanned"] == 1
    assert br_stats["bridged"] == 1
    assert br_stats["heads_updated"] == 1
    assert br_stats["errors"] == 0

    # 2. Subsequent backfill_missing_body_sha256 skips already-sidecar-indexed snapshot idempotently
    bf_stats = overlay_composer.backfill_missing_body_sha256(evd_db, store, limit=100, source_id="bridge-src")
    assert bf_stats == {"scanned": 0, "updated": 0, "errors": 0}

    with psycopg.connect(evd_dsns["owner"]) as conn:
        bsha, eff_rev = conn.execute(
            """
            SELECT COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256), h.effective_revision_id
            FROM evd_snapshots s
            LEFT JOIN evd_snapshot_body_hashes bh ON bh.snapshot_id = s.id
            JOIN evd_snapshot_heads h ON h.snapshot_id = s.id
            WHERE s.id = %s
            """,
            (sid,),
        ).fetchone()
        assert bsha and bsha.startswith("sha256:")
        bridged_composed = conn.execute(
            "SELECT facts->0 FROM evd_extraction_revisions WHERE id = %s",
            (eff_rev,),
        ).fetchone()[0]
        # Clean new rule buyer preserved; stale old rule budget NOT resurrected; paid model category & award_amount restored!
        assert bridged_composed["buyer"]["name_raw"] == "宁波市第一医院"
        assert "budget" not in bridged_composed
        assert bridged_composed["award_amount"]["value"] == "1500000"
        assert bridged_composed["subject_categories"][0]["category"]["code"] == "medical_equipment"

    with reqctx.use(reqctx.service("audit")):
        inv01 = check_inv01_evidence_integrity(dom_db, evd_db)
    assert inv01["status"] == "PASS", inv01

    evd_db.close()
    dom_db.close()


def test_tiered_routing_and_empty_digest_terminal_checkpoint(pg_factory, tmp_path):
    """Tiered routing dispatches narrow 1-2 dimension deficits to lightweight micro-arbiters;
    empty-body snapshots receive terminal gap_class='empty_digest' checkpoints so they never spin."""
    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None

    # Default tiered=False preserves full_notice_enrichment
    assert cleaner.select_micro_arbiters(["AMBIGUOUS_TAXONOMY"]) == ["full_notice_enrichment"]
    # Tiered=True routes narrow deficits cleanly
    assert cleaner.select_micro_arbiters(["AMBIGUOUS_TAXONOMY", "MISSING_SEARCH_ENRICHMENT"], tiered=True) == ["taxonomy_and_policy"]
    assert cleaner.select_micro_arbiters(["AMBIGUOUS_TAXONOMY", "AMBIGUOUS_SKU_DETAIL"], tiered=True) == [
        "taxonomy_and_policy",
        "structured_detail",
    ]
    assert cleaner.select_micro_arbiters(
        ["AMBIGUOUS_TAXONOMY", "AMBIGUOUS_MISSING_HEADER", "AMBIGUOUS_SKU_DETAIL"],
        tiered=True,
    ) == ["full_notice_enrichment"]
    assert cleaner.select_micro_arbiters(["AMBIGUOUS_AMENDMENT_DIFF"], tiered=True) == ["full_notice_enrichment"]
    assert cleaner.select_micro_arbiters(["MISSING_SEARCH_ENRICHMENT"], tiered=True) == []

    # Empty-body snapshot writes terminal empty_digest head checkpoint and exits the queue
    evd_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    evd_db = db.Database(evd_dsns["app"])
    store = FilesystemObjectStore(tmp_path / "obj_empty")

    sid = "snp_" + "Z" * 26
    empty_doc = {"snapshot_ref": sid, "pipeline_version": "doc.pdf@1.0.0", "media_type": "application/pdf", "blocks": []}
    raw = json.dumps(empty_doc).encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    dref = f"normalized/doc.pdf/1.0.0/{sid}.json"
    rref = f"raw/{sha}"
    store.put(dref, raw)
    store.put(rref, raw)

    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO evd_snapshots
                    (id, seq, source_id, source_key, normalized_hash, raw_sha256, body_sha256,
                     artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at)
                VALUES (:id, 1, 'empty-src', 'k-empty', :nh, :nh, :nh,
                        :aref, :dref, 'application/pdf', 'doc.pdf@1.0.0', '["public"]'::jsonb, now())
            """),
            {"id": sid, "nh": f"sha256:{sha}", "aref": rref, "dref": dref},
        )
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions
                    (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                VALUES (:id, :sid, 'proc.tender-notice@0.5.29', 'INF-PROC', '0.1.0',
                        '[{"notice_type":"tender","title":{"value":""},"subject_categories":[]}]'::jsonb, 'ok', '[]'::jsonb)
            """),
            {"id": "exr_" + "Z" * 26, "sid": sid},
        )

    with reqctx.use(reqctx.service("evidence")):
        r_first = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _FailIfCalledProposer(), snapshot_ids=[], max_snapshots=10,
        )
        r_second = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _FailIfCalledProposer(), snapshot_ids=[], max_snapshots=10,
        )
    assert r_first["scanned"] == 1
    assert r_first["zero_token_checkpoints"] == 1
    assert r_second["scanned"] == 0

    with psycopg.connect(evd_dsns["owner"]) as conn:
        gap = conn.execute("SELECT gap_class FROM evd_snapshot_heads WHERE snapshot_id = %s", (sid,)).fetchone()[0]
        assert gap == "empty_digest"
    evd_db.close()
