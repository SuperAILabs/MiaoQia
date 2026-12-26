"""Real-PG tests for Wave E2-3: body_sha256 dedup, zero-token mirror propagation, deficit-first ordering, and >50 explicit snapshot_ids."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import psycopg
from sqlalchemy import text

from miaoqia.domain_intelligence import MIGRATIONS as DOM_MIGRATIONS
from miaoqia.evidence import MIGRATIONS as EVD_MIGRATIONS
from miaoqia.evidence.application import overlay_composer
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.objectstore import FilesystemObjectStore
from miaoqia.runtime_data.invariant_gate import check_inv01_evidence_integrity
from miaoqia.sdk import Document, ExtractionContext
from miaoqia_pack_procurement.extractors.micro_arbiters import CoreHeaderGapMicroSchema
from miaoqia_pack_procurement.invariants import NoticeInvariantSpec

REPO = Path(__file__).resolve().parents[4]
PACKS = REPO / "packs"


def _setup_evd_and_dom(pg_factory):
    evd_dsns = pg_factory()
    dom_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    db.migrate(dom_dsns["owner"], DOM_MIGRATIONS)
    return evd_dsns, dom_dsns


def _insert_snapshot_and_rule(
    conn,
    store: FilesystemObjectStore,
    *,
    sid: str,
    rev_id: str,
    ntc_id: str,
    source_id: str,
    source_key: str,
    body_sha256: str | None,
    title: str,
    body_text: str,
    rule_fact_extra: dict,
    observed_interval: str = "1 day",
    with_tier_a_buyer: bool = False,
) -> None:
    doc_payload = {
        "snapshot_ref": sid,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": title},
            {"index": 1, "kind": "paragraph", "text": body_text},
        ],
        "meta": {"source_url": f"https://{source_id}.example.invalid/{source_key}"},
    }
    raw_bytes = body_text.encode("utf-8")
    doc_bytes = json.dumps(doc_payload, ensure_ascii=False).encode("utf-8")
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    doc_sha = hashlib.sha256(doc_bytes).hexdigest()
    rref = f"raw/{raw_sha}"
    dref = f"normalized/doc/html/1.0.0/{sid}.json"
    store.put(rref, raw_bytes)
    store.put(dref, doc_bytes)
    nhash = f"sha256:{doc_sha}"
    conn.execute(
        text(f"""
            INSERT INTO evd_snapshots
                (id, seq, source_id, source_key, normalized_hash, raw_sha256, body_sha256,
                 artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at)
            VALUES (:id, 1, :src, :sk, :nh, :nh, :bsha,
                    :aref, :dref, 'text/html', 'doc.html@1.0.0', '["public"]'::jsonb,
                    now() - interval '{observed_interval}')
        """),
        {"id": sid, "src": source_id, "sk": source_key, "nh": nhash, "bsha": body_sha256, "aref": rref, "dref": dref},
    )
    doc = Document(doc_payload)
    ctx = ExtractionContext(doc, "proc.tender-notice@0.5.30")
    t_sp = NoticeInvariantSpec.verify_quote_span(doc, title)
    assert t_sp is not None
    rule_fact = {
        "id": ntc_id,
        "title": ctx.text(t_sp, method="rule"),
        **rule_fact_extra,
    }
    if with_tier_a_buyer:
        b_sp = NoticeInvariantSpec.verify_quote_span(doc, "浙江省权威医院")
        assert b_sp is not None
        prov = ctx.prov(b_sp, 0.99, method="rule")
        prov["source_tier"] = "structured_label"
        rule_fact["buyer"] = {"name_raw": "浙江省权威医院", "prov": prov}
    conn.execute(
        text("""
            INSERT INTO evd_extraction_revisions
                (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
            VALUES (:id, :sid, 'proc.tender-notice@0.5.30', 'INF-PROC', '0.1.0', CAST(:facts AS jsonb), 'ok', '[]'::jsonb)
        """),
        {"id": rev_id, "sid": sid, "facts": json.dumps([rule_fact], ensure_ascii=False)},
    )
    for ev_id, ev_rec in ctx.evidence.items():
        conn.execute(
            text("""
                INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                VALUES (:id, :sid, 'doc.html@1.0.0', CAST(:loc AS jsonb), :qh)
            """),
            {"id": ev_id, "sid": sid, "loc": json.dumps(ev_rec["locator"], ensure_ascii=False), "qh": str(ev_rec["quote_hash"])},
        )


def test_cross_source_mirror_propagation_and_tier_a_protection(pg_factory, tmp_path):
    """Two cross-source snapshots sharing body_sha256 use 1 LLM call, bind per-snapshot ev_*, and protect Tier-A independently."""
    evd_dsns, dom_dsns = _setup_evd_and_dom(pg_factory)
    evd_db = db.Database(evd_dsns["app"])
    dom_db = db.Database(dom_dsns["app"])
    store = FilesystemObjectStore(tmp_path / "obj")

    shared_sha = "sha256:" + "a" * 64
    sid_a = "snp_" + "A" * 26
    sid_b = "snp_" + "B" * 26
    title = "某市医疗设备采购中标公告"
    body = "采购人：某市第二人民医院。原记录单位：浙江省权威医院。中标金额：1200000元。"

    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        _insert_snapshot_and_rule(
            conn, store,
            sid=sid_a, rev_id="exr_" + "A" * 26, ntc_id="ntc_" + "A" * 26,
            source_id="src-a", source_key="notice-1",
            body_sha256=shared_sha, title=title, body_text=body,
            rule_fact_extra={
                "notice_type": "award",
                "location": {"code": "330100", "name": "杭州市"},
                "subject_categories": [{"category": {"scheme": "miaoqia.procurement.subject", "scheme_version": "0.1.0", "code": "medical_equipment"}, "source_field": "/title/value"}],
                "lots": [],
            },
            observed_interval="2 days",
            with_tier_a_buyer=False,
        )
        _insert_snapshot_and_rule(
            conn, store,
            sid=sid_b, rev_id="exr_" + "B" * 26, ntc_id="ntc_" + "B" * 26,
            source_id="src-b", source_key="mirror-1",
            body_sha256=shared_sha, title=title, body_text=body,
            rule_fact_extra={
                "notice_type": "award",
                "location": {"code": "330100", "name": "杭州市"},
                "subject_categories": [{"category": {"scheme": "miaoqia.procurement.subject", "scheme_version": "0.1.0", "code": "medical_equipment"}, "source_field": "/title/value"}],
                "lots": [],
            },
            observed_interval="3 days",
            with_tier_a_buyer=True,
        )

    class _CountingProposer:
        model = "gpt-6.1-terra"

        def __init__(self) -> None:
            self.calls = 0

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort):
            self.calls += 1
            return (
                CoreHeaderGapMicroSchema(
                    buyer_name_quote="某市第二人民医院",
                    bid_submission_quote=None,
                    winner_name_quotes=[],
                    award_amount_quote="1200000元",
                    award_amount_unit_hint="yuan",
                ),
                {"input_tokens": 120, "output_tokens": 40, "reasoning_tokens": 10},
                25,
                None,
            )

    proposer = _CountingProposer()
    with reqctx.use(reqctx.service("evidence")):
        res = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, proposer,
            snapshot_ids=[],
            max_snapshots=1,
            kinds_override=["missing_header_fields"],
            daily_token_budget=500,
            reserve_tokens_per_call=200,
        )

    assert proposer.calls == 1
    assert res["llm_calls"] == 1
    assert res["mirror_propagated_snapshots"] == 1
    assert res["overlays_persisted"] == 2
    assert res["heads_updated"] == 2
    assert res["errors"] == 0
    assert res["input_tokens"] == 120
    assert res["output_tokens"] == 40

    with psycopg.connect(evd_dsns["owner"]) as conn:
        ov_rows = {
            r[0]: (r[1], r[2], r[3], r[4])
            for r in conn.execute(
                "SELECT snapshot_id, input_tokens, output_tokens, latency_ms, evidence_refs FROM evd_enrichment_overlays"
            ).fetchall()
        }
        assert ov_rows[sid_a][:2] == (120, 40)
        assert ov_rows[sid_b][:3] == (0, 0, 0)

        b_ev_ids = ov_rows[sid_b][3]
        assert b_ev_ids, "expected per-snapshot evidence_refs on mirror overlay"
        owners = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT snapshot_id FROM evd_evidence_refs WHERE id = ANY(%s)",
                (b_ev_ids,),
            ).fetchall()
        }
        assert owners == {sid_b}

        fact_a = conn.execute(
            """
            SELECT r.facts->0
            FROM evd_snapshot_heads h
            JOIN evd_extraction_revisions r ON r.id = h.effective_revision_id
            WHERE h.snapshot_id = %s
            """,
            (sid_a,),
        ).fetchone()[0]
        fact_b = conn.execute(
            """
            SELECT r.facts->0
            FROM evd_snapshot_heads h
            JOIN evd_extraction_revisions r ON r.id = h.effective_revision_id
            WHERE h.snapshot_id = %s
            """,
            (sid_b,),
        ).fetchone()[0]
        assert fact_a["buyer"]["name_raw"] == "某市第二人民医院"
        assert fact_b["buyer"]["name_raw"] == "浙江省权威医院"

    with reqctx.use(reqctx.service("audit")):
        inv01 = check_inv01_evidence_integrity(dom_db, evd_db)
    assert inv01["status"] == "PASS", inv01
    assert inv01["metrics"]["orphan_overlay_ev_count"] == 0

    evd_db.close()
    dom_db.close()


def test_deficit_first_priority_ordering(pg_factory, tmp_path):
    """Auto-selection runs Priority 1 (award missing categories) -> Priority 2 (recent tender missing categories) -> complete."""
    evd_dsns, _dom_dsns = _setup_evd_and_dom(pg_factory)
    evd_db = db.Database(evd_dsns["app"])
    store = FilesystemObjectStore(tmp_path / "obj")

    sid_complete = "snp_" + "1" * 26
    sid_tender = "snp_" + "2" * 26
    sid_award = "snp_" + "3" * 26
    body = "采购人：某市医院。中标金额：500000元。"

    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        _insert_snapshot_and_rule(
            conn, store,
            sid=sid_complete, rev_id="exr_" + "1" * 26, ntc_id="ntc_" + "1" * 26,
            source_id="src-p", source_key="complete",
            body_sha256="sha256:" + "1" * 64,
            title="完整公告", body_text=body,
            rule_fact_extra={
                "notice_type": "award",
                "buyer": {"name_raw": "某市医院"},
                "location": {"code": "330100", "name": "杭州市"},
                "subject_categories": [{"category": {"scheme": "miaoqia.procurement.subject", "scheme_version": "0.1.0", "code": "medical_equipment"}, "source_field": "/title/value"}],
                "award_amount": {"value": "500000", "currency": "CNY"},
                "decision_brief": {"summary": "已摘要"},
                "lots": [{"lot_key": "1", "winners": [{"name_raw": "某供应商"}]}],
            },
            observed_interval="1 hour",
        )
        _insert_snapshot_and_rule(
            conn, store,
            sid=sid_tender, rev_id="exr_" + "2" * 26, ntc_id="ntc_" + "2" * 26,
            source_id="src-p", source_key="tender-missing-cat",
            body_sha256="sha256:" + "2" * 64,
            title="某市医院设备招标公告", body_text=body,
            rule_fact_extra={
                "notice_type": "tender",
                "location": {"code": "330100", "name": "杭州市"},
                "subject_categories": [],
                "lots": [],
            },
            observed_interval="10 days",
        )
        _insert_snapshot_and_rule(
            conn, store,
            sid=sid_award, rev_id="exr_" + "3" * 26, ntc_id="ntc_" + "3" * 26,
            source_id="src-p", source_key="award-missing-cat",
            body_sha256="sha256:" + "3" * 64,
            title="某市医院设备中标公告", body_text=body,
            rule_fact_extra={
                "notice_type": "award",
                "location": {"code": "330100", "name": "杭州市"},
                "subject_categories": [],
                "lots": [],
            },
            observed_interval="45 days",
        )

    class _SimpleProposer:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort):
            return (
                CoreHeaderGapMicroSchema(
                    buyer_name_quote="某市医院",
                    award_amount_quote="500000元",
                    award_amount_unit_hint="yuan",
                ),
                {"input_tokens": 50, "output_tokens": 10, "reasoning_tokens": 2},
                5,
                None,
            )

    proposer = _SimpleProposer()
    with reqctx.use(reqctx.service("evidence")):
        r1 = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, proposer,
            snapshot_ids=[], max_snapshots=1, kinds_override=["missing_header_fields"],
        )
    assert r1["heads_updated"] == 1
    with psycopg.connect(evd_dsns["owner"]) as conn:
        first_head = [r[0] for r in conn.execute("SELECT snapshot_id FROM evd_snapshot_heads").fetchall()]
    assert first_head == [sid_award]

    with reqctx.use(reqctx.service("evidence")):
        r2 = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, proposer,
            snapshot_ids=[], max_snapshots=1, kinds_override=["missing_header_fields"],
        )
    assert r2["heads_updated"] == 1
    with psycopg.connect(evd_dsns["owner"]) as conn:
        heads = {r[0] for r in conn.execute("SELECT snapshot_id FROM evd_snapshot_heads").fetchall()}
    assert heads == {sid_award, sid_tender}

    evd_db.close()


def test_explicit_snapshot_ids_over_50_not_truncated(pg_factory, tmp_path):
    """Passing >50 explicit snapshot_ids with max_snapshots=None scans all of them without silently truncating to 50."""
    evd_dsns, _dom_dsns = _setup_evd_and_dom(pg_factory)
    evd_db = db.Database(evd_dsns["app"])
    store = FilesystemObjectStore(tmp_path / "obj")

    class _NoopProposer:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort):
            return None, {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}, 0, "noop"

    # Non-existent IDs still increment scanned; verifies batch slicing uses len(target_sids) when max_snapshots=None.
    sids = [f"snp_{i:026d}" for i in range(55)]
    with reqctx.use(reqctx.service("evidence")):
        res = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _NoopProposer(),
            snapshot_ids=sids,
            dry_run=True,
            propagate_mirrors=False,
        )
    assert res["scanned"] == 55
    evd_db.close()
