"""Real-PG tests for Milestone W2 Wave W2-B: SPI decoupling, evd 0010 overlays/heads, micro-arbiters, INV-01 & version_compact."""
from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading

from alembic import command
from alembic.config import Config
from openai.lib._pydantic import to_strict_json_schema
from opentelemetry import context as otel_context
import psycopg
from sqlalchemy import text

from miaoqia.domain_intelligence import MIGRATIONS as DOM_MIGRATIONS
from miaoqia.evidence import MIGRATIONS as EVD_MIGRATIONS
from miaoqia.evidence.application import overlay_composer
from miaoqia.evidence.application.live import root_traceparent
from miaoqia.evidence.application.pipeline import Artifact, Pipeline
from miaoqia.evidence.extensions import packs as evd_packs
from miaoqia.evidence.infrastructure import llm_proposer
from miaoqia.evidence.infrastructure.llm_proposer import (
    OpenAIResponsesProposer,
    resolve_strict_pydantic_model,
)
from miaoqia.kernel import db, reqctx, tracing
from miaoqia.kernel.objectstore import FilesystemObjectStore
from miaoqia.runtime_data import version_compact
from miaoqia.runtime_data.invariant_gate import check_inv01_evidence_integrity
from miaoqia.sdk import Document, ExtractionContext
from miaoqia_pack_procurement.extractors.micro_arbiters import (
    AmountAndLotOutcomeMicroSchema,
    AmountRoleDecision,
    LotOutcomeDecision,
    MicroSubjectCategory,
    SkuDetailDecision,
    StructuredDetailMicroSchema,
    TaxonomyAndPolicyMicroSchema,
    verify_amount_lot_micro,
    verify_sku_detail_micro,
    verify_taxonomy_micro,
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


def test_spi_decoupling_and_strict_micro_schemas():
    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None
    assert cleaner.pack_id == "INF-PROC"

    lp_src = Path(llm_proposer.__file__).read_text(encoding="utf-8")
    oc_src = Path(overlay_composer.__file__).read_text(encoding="utf-8")
    for src in (lp_src, oc_src):
        assert "ProcurementExtractionCandidate" not in src
        assert "SubjectCategoryCandidate" not in src
        assert "medical_equipment" not in src
        assert "You extract ALL available structured Chinese procurement notice fields" not in src
        assert "macro_total_investment_excluded" not in src
        assert "sku_details" not in src
        assert "lot_outcomes" not in src

    for schema_cls in (
        TaxonomyAndPolicyMicroSchema,
        AmountAndLotOutcomeMicroSchema,
        StructuredDetailMicroSchema,
    ):
        schema = to_strict_json_schema(resolve_strict_pydantic_model(schema_cls))
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"].keys())


def test_responses_stream_hydrates_stdlib_dataclass_micro_schema():
    payload = {
        "is_procurement_notice": True,
        "procurement_category": "goods",
        "subject_categories": [{"code": "medical_equipment", "evidence_quote": "监护仪采购"}],
        "sme_reserved": "exclusive",
        "sme_quote": "专门面向中小企业采购",
        "requires_oem_auth": "unknown",
        "auth_quote": None,
    }
    resp_ok = {
        "id": "resp_w2b_dc",
        "object": "response",
        "created_at": 1700000000,
        "model": "gpt-6.1-terra",
        "status": "completed",
        "usage": {
            "input_tokens": 90,
            "output_tokens": 30,
            "output_tokens_details": {"reasoning_tokens": 5},
        },
        "output": [{
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": json.dumps(payload, ensure_ascii=False), "annotations": []}],
        }],
    }
    seen_paths: list[str] = []
    seen_bodies: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(ln) if ln > 0 else b"{}"
            seen_paths.append(self.path)
            seen_bodies.append(json.loads(raw.decode("utf-8")))
            body = (
                f"event: response.created\ndata: {json.dumps({'type': 'response.created', 'sequence_number': 0, 'response': {**resp_ok, 'status': 'in_progress', 'output': []}}, ensure_ascii=False)}\n\n"
                f"event: response.completed\ndata: {json.dumps({'type': 'response.completed', 'sequence_number': 1, 'response': resp_ok}, ensure_ascii=False)}\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        proposer = OpenAIResponsesProposer(
            base_url=f"http://127.0.0.1:{srv.server_port}/v1",
            api_key="test-key",
            model="gpt-6.1-terra",
            timeout_seconds=10.0,
            reasoning_effort="medium",
            max_retries=0,
            retry_backoff_seconds=0.0,
            min_interval_seconds=0.0,
        )
        parsed, usage, latency_ms, err = proposer.stream_structured(
            instructions="arbitrate",
            input_text="<untrusted_document>监护仪采购 专门面向中小企业采购</untrusted_document>",
            text_format=TaxonomyAndPolicyMicroSchema,
            reasoning_effort="low",
        )
        assert err is None
        assert isinstance(parsed, TaxonomyAndPolicyMicroSchema)
        assert isinstance(parsed.subject_categories[0], MicroSubjectCategory)
        assert parsed.subject_categories[0].code == "medical_equipment"
        assert usage == {"input_tokens": 90, "output_tokens": 30, "reasoning_tokens": 5}
        assert latency_ms >= 0
        assert seen_paths == ["/v1/responses"]
        assert seen_bodies[0]["store"] is False
        assert seen_bodies[0]["reasoning"] == {"effort": "low"}
        assert seen_bodies[0]["text"]["format"]["strict"] is True
        assert seen_bodies[0]["text"]["format"]["schema"]["additionalProperties"] is False
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def test_evd_0010_roundtrip_overlay_composer_inv01_and_version_compact(pg_factory, tmp_path):
    evd_dsns = pg_factory()
    dom_dsns = pg_factory()
    evd_owner = evd_dsns["owner"]
    dom_owner = dom_dsns["owner"]

    # Roundtrip 0010 upgrade -> downgrade 0009 -> upgrade 0010
    db.migrate(evd_owner, EVD_MIGRATIONS)
    cfg = Config()
    cfg.set_main_option("script_location", str(EVD_MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", evd_owner)
    command.downgrade(cfg, "0009")
    with psycopg.connect(evd_owner) as conn:
        assert conn.execute("SELECT to_regclass('public.evd_enrichment_overlays')").fetchone()[0] is None
        assert conn.execute("SELECT to_regclass('public.evd_snapshot_heads')").fetchone()[0] is None
    command.upgrade(cfg, "head")
    db.migrate(dom_owner, DOM_MIGRATIONS)

    evd_db = db.Database(evd_owner)
    dom_db = db.Database(dom_owner)
    store = FilesystemObjectStore(tmp_path / "obj")
    pipeline = Pipeline(store, evd_packs.load(PACKS))

    html = (
        "<html><body>"
        "<h1>某市第一人民医院监护仪采购公开招标公告</h1>"
        "<p>采购人：某市第一人民医院</p>"
        "<p>项目总投资：5000万元；本次招标预算金额：120万元；专门面向中小企业采购。</p>"
        "<p>交货期：合同签订后30日内交付并安装调试；报价为含税价。</p>"
        "</body></html>"
    ).encode("utf-8")

    snap = _ingest(
        evd_db,
        pipeline,
        Artifact(
            source_id="zhejiang-government-procurement",
            source_key="w2b-overlay-test-1",
            media_type="text/html",
            raw=html,
            rights_tags=("public:zhejiang-government-procurement",),
            observed_at=datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc),
            source_url="https://example.gov.cn/w2b-1",
        ),
    )
    sid = snap.snapshot_ref

    class _FakeMicroProposer:
        model = "gpt-6.1-terra-test"

        def __init__(self, sme_mode: str = "exclusive") -> None:
            self.calls: list[tuple[str, str | None]] = []
            self.sme_mode = sme_mode

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort=None):
            self.calls.append((text_format.__name__, reasoning_effort))
            if text_format is TaxonomyAndPolicyMicroSchema:
                return (
                    TaxonomyAndPolicyMicroSchema(
                        is_procurement_notice=True,
                        procurement_category="goods",
                        subject_categories=[MicroSubjectCategory(code="medical_equipment", evidence_quote="监护仪采购")],
                        sme_reserved=self.sme_mode,  # type: ignore[arg-type]
                        sme_quote="专门面向中小企业采购",
                        requires_oem_auth="unknown",
                        auth_quote=None,
                    ),
                    {"input_tokens": 120, "output_tokens": 40, "reasoning_tokens": 10},
                    25,
                    None,
                )
            if text_format is AmountAndLotOutcomeMicroSchema:
                return (
                    AmountAndLotOutcomeMicroSchema(
                        amount_role_decisions=[
                            AmountRoleDecision(role="total_investment", lot_key=None, amount_quote="5000万元", unit_hint="万元"),
                            AmountRoleDecision(role="tender_budget", lot_key=None, amount_quote="120万元", unit_hint="万元"),
                        ],
                        lot_outcomes=[],
                    ),
                    {"input_tokens": 180, "output_tokens": 50, "reasoning_tokens": 20},
                    35,
                    None,
                )
            return (
                StructuredDetailMicroSchema(
                    sku_details=[
                        SkuDetailDecision(
                            item_name_quote="监护仪",
                            corrected_item_name_quote=None,
                            brand_quote=None,
                            model_quote=None,
                            unit_quote=None,
                            tax_regime="tax_included",
                            tax_quote="含税价",
                            delivery_scope="delivered_and_installed",
                            delivery_quote="交付并安装调试",
                        )
                    ]
                ),
                {"input_tokens": 150, "output_tokens": 40, "reasoning_tokens": 15},
                30,
                None,
            )

    proposer = _FakeMicroProposer()
    with reqctx.use(reqctx.service("evidence")):
        res = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, proposer, snapshot_ids=[sid], dry_run=False
        )
    assert res["arbitrated_snapshots"] == 1
    assert res["overlays_persisted"] >= 1
    assert res["heads_updated"] == 1
    assert res["errors"] == 0
    assert any(name == "AmountAndLotOutcomeMicroSchema" and eff == "medium" for name, eff in proposer.calls)

    # Confirm outbox received validated evidence.extraction.revised.v1 event.
    with psycopg.connect(evd_owner) as conn:
        outbox_types = [
            r[0] for r in conn.execute("SELECT envelope->>'type' FROM kernel_outbox").fetchall()
        ]
        assert "evidence.extraction.revised.v1" in outbox_types
        first_eff_rev = conn.execute(
            "SELECT effective_revision_id FROM evd_snapshot_heads WHERE snapshot_id = %s",
            (sid,),
        ).fetchone()[0]
        assert first_eff_rev is not None

    # Second arbitration run on same snapshot succeeds without UniqueViolation and supersedes previous overlay.
    proposer2 = _FakeMicroProposer(sme_mode="partial")
    with reqctx.use(reqctx.service("evidence")):
        res2 = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, proposer2, snapshot_ids=[sid], dry_run=False
        )
    assert res2["arbitrated_snapshots"] == 1
    assert res2["heads_updated"] == 1
    assert res2["errors"] == 0

    with psycopg.connect(evd_owner) as conn:
        statuses = {
            r[0]
            for r in conn.execute(
                "SELECT status FROM evd_enrichment_overlays WHERE snapshot_id = %s",
                (sid,),
            ).fetchall()
        }
        assert "superseded" in statuses
        assert "active" in statuses
        second_eff_rev = conn.execute(
            "SELECT effective_revision_id FROM evd_snapshot_heads WHERE snapshot_id = %s",
            (sid,),
        ).fetchone()[0]
        assert second_eff_rev != first_eff_rev

    # Verify INV-01 checks overlays & heads cleanly with 0 orphans
    with reqctx.use(reqctx.service("audit")):
        inv01 = check_inv01_evidence_integrity(dom_db, evd_db)
    assert inv01["status"] == "PASS", inv01
    assert inv01["metrics"]["overlays_scanned"] >= 1
    assert inv01["metrics"]["heads_scanned"] == 1
    assert inv01["metrics"]["orphan_overlay_ev_count"] == 0
    assert inv01["metrics"]["orphan_head_ref_count"] == 0

    # Verify pure compose() enforces Tier-A > Tier-B > Tier-C using real ExtractionContext spans
    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None
    doc = Document({
        "snapshot_ref": sid,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{
            "index": 0,
            "kind": "paragraph",
            "text": "采购人：某市第一人民医院 预算金额：120万元 监护仪采购 专门面向中小企业采购 含税价 交付并安装调试 本项目有效投标人不足三家，作流标处理",
        }],
    })
    ctx = ExtractionContext(doc, "proc.test@1.0.0")
    buyer_sp = NoticeInvariantSpec.verify_quote_span(doc, "某市第一人民医院")
    title_sp = NoticeInvariantSpec.verify_quote_span(doc, "监护仪采购")
    item_sp = NoticeInvariantSpec.verify_quote_span(doc, "监护仪")
    assert buyer_sp is not None and title_sp is not None and item_sp is not None
    rule_fact = {
        "id": "ntc_" + "1" * 26,
        "notice_type": "tender",
        "title": ctx.text(title_sp, method="rule"),
        "buyer": {"name_raw": buyer_sp.text, "prov": ctx.prov(buyer_sp, 1.0, method="rule")},
        "budget": {"value": "1200000", "currency": "CNY", "prov": ctx.prov(buyer_sp, 1.0, method="rule")},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": "br_1",
                "stage": "opening",
                "awarded_items": [{"name": ctx.text(item_sp, method="rule")}],
            }],
        }],
    }
    tax_ov, _tax_refs, _tax_rep = verify_taxonomy_micro(
        doc,
        ctx,
        TaxonomyAndPolicyMicroSchema(
            is_procurement_notice=True,
            procurement_category="goods",
            subject_categories=[MicroSubjectCategory(code="medical_equipment", evidence_quote="监护仪采购")],
            sme_reserved="exclusive",
            sme_quote="专门面向中小企业采购",
            requires_oem_auth="unknown",
            auth_quote=None,
        ),
    )
    sku_ov, _sku_refs, _sku_rep = verify_sku_detail_micro(
        doc,
        ctx,
        StructuredDetailMicroSchema(
            sku_details=[
                SkuDetailDecision(
                    item_name_quote="监护仪",
                    corrected_item_name_quote=None,
                    brand_quote=None,
                    model_quote=None,
                    unit_quote="台",
                    tax_regime="tax_included",
                    tax_quote="含税价",
                    delivery_scope="delivered_and_installed",
                    delivery_quote="交付并安装调试",
                )
            ]
        ),
    )
    # [W2-Bug-1] Failed lot uses valid ending_section (never illegal lot["status"]) and source_field on categories.
    amt_ov, _amt_refs, _amt_rep = verify_amount_lot_micro(
        doc,
        ctx,
        AmountAndLotOutcomeMicroSchema(
            amount_role_decisions=[],
            lot_outcomes=[
                LotOutcomeDecision(
                    lot_key="1",
                    status="failed",
                    status_quote="本项目有效投标人不足三家，作流标处理",
                    winner_name_quote=None,
                    award_amount_quote=None,
                )
            ],
        ),
        rule_fact,
    )
    comp = overlay_composer.compose(
        doc,
        rule_fact,
        [
            {"buyer": {"name_raw": "篡改医院"}, "budget": {"value": "999999", "currency": "CNY"}},
            tax_ov,
            sku_ov,
            amt_ov,
        ],
        cleaner_port=cleaner,
        rule_evidence=ctx.evidence,
        overlay_evidence=ctx.evidence,
    )
    assert comp.fell_back_to_rule is False, comp.validation_errors
    assert comp.composed_fact["buyer"]["name_raw"] == "某市第一人民医院"
    assert comp.composed_fact["budget"]["value"] == "1200000"
    assert "buyer" in comp.blocked_tier_a_fields
    assert "budget" in comp.blocked_tier_a_fields
    assert comp.composed_fact["procurement_category"] == "goods"
    assert comp.composed_fact["subject_categories"][0]["category"]["code"] == "medical_equipment"
    assert comp.composed_fact["subject_categories"][0]["source_field"] == "/title/value"
    assert comp.composed_fact["lots"][0]["conditions"]["sme_policy"]["value"] == "专门面向中小企业采购"
    assert "status" not in comp.composed_fact["lots"][0]
    assert comp.composed_fact["lots"][0]["ending"]["ending_type"] == "failed_bid"
    assert comp.composed_fact["lots"][0]["ending"]["reason"]["value"] == "本项目有效投标人不足三家，作流标处理"
    item_after = comp.composed_fact["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert "unit" not in item_after
    assert item_after["tax_regime"] == "tax_included"
    assert "tax_regime_prov" in item_after
    assert item_after["delivery_scope"]["value"] == "交付并安装调试"

    # Verify version_compact protects head refs AND all overlay base_rule_revision_id rows (incl. superseded)
    with psycopg.connect(evd_owner, autocommit=False) as conn:
        version_compact._populate_evd_keep_temp_table(conn, [], [])
        kept_revs = {r[0] for r in conn.execute("SELECT revision_id FROM pg_temp._c1_evd_keep").fetchall()}
        head_revs = conn.execute(
            "SELECT rule_revision_id, effective_revision_id FROM public.evd_snapshot_heads WHERE snapshot_id = %s",
            (sid,),
        ).fetchone()
        all_base_revs = {
            r[0]
            for r in conn.execute(
                "SELECT base_rule_revision_id FROM public.evd_enrichment_overlays WHERE snapshot_id = %s",
                (sid,),
            ).fetchall()
        }
        assert head_revs[0] in kept_revs
        assert head_revs[1] in kept_revs
        assert all_base_revs <= kept_revs
        conn.rollback()

    evd_db.close()
    dom_db.close()


def test_w2c_bug2_bug3_bug4_regressions(pg_factory, tmp_path):
    """Verify [W2-Bug-2] Tier-A scoping & macro award_amount exclusion, [W2-Bug-3] non-empty false-positive taxonomy diagnosis, and [W2-Bug-4] multi-round composition + budget ledger."""
    from miaoqia_pack_procurement.extractors.micro_arbiters import (
        diagnose_ambiguities,
    )

    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None

    # [W2-Bug-2] Franchise notice where 总投资34.1亿元 leaked into rule award_amount & lot budget
    doc_ppp = Document({
        "snapshot_ref": "snp_" + "P" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{"index": 0, "kind": "paragraph", "text": "采购人：某市住建局 中标人：某建设集团 某市特许经营项目总投资：34.1亿元，本次招标预算金额：120万元。"}],
    })
    ctx_ppp = ExtractionContext(doc_ppp, "proc.test@1.0.0")
    ppp_buyer_sp = NoticeInvariantSpec.verify_quote_span(doc_ppp, "某市住建局")
    ppp_bidder_sp = NoticeInvariantSpec.verify_quote_span(doc_ppp, "某建设集团")
    inv_sp = NoticeInvariantSpec.verify_quote_span(doc_ppp, "34.1亿元")
    bgt_sp = NoticeInvariantSpec.verify_quote_span(doc_ppp, "120万元")
    assert ppp_buyer_sp is not None and ppp_bidder_sp is not None and inv_sp is not None and bgt_sp is not None
    ppp_rule_fact = {
        "id": "ntc_" + "2" * 26,
        "notice_type": "award",
        "title": ctx_ppp.text(doc_ppp.block_span(0), method="rule"),
        "buyer": {"name_raw": "某市住建局", "prov": {**ctx_ppp.prov(ppp_buyer_sp, 1.0, method="rule"), "source_tier": "cms_envelope"}},
        "budget": {"value": "3410000000", "currency": "CNY", "prov": ctx_ppp.prov(inv_sp, 1.0, method="rule")},
        "award_amount": {"value": "3410000000", "currency": "CNY", "prov": ctx_ppp.prov(inv_sp, 1.0, method="rule")},
        "lots": [{
            "lot_key": "1",
            "budget": {"value": "3410000000", "currency": "CNY", "prov": ctx_ppp.prov(inv_sp, 1.0, method="rule")},
            "bid_results": [{
                "id": "bdr_" + "3" * 26,
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "某建设集团", "prov": ctx_ppp.prov(ppp_bidder_sp, 1.0, method="rule")},
                "price": {"value": "3410000000", "currency": "CNY", "prov": ctx_ppp.prov(inv_sp, 1.0, method="rule")},
            }],
        }],
    }
    ppp_amb = diagnose_ambiguities(doc_ppp, ppp_rule_fact)
    assert "AMBIGUOUS_AMOUNT_SCOPE" in ppp_amb
    amt_ov, _, _ = verify_amount_lot_micro(
        doc_ppp,
        ctx_ppp,
        AmountAndLotOutcomeMicroSchema(
            amount_role_decisions=[
                AmountRoleDecision(role="total_investment", lot_key=None, amount_quote="34.1亿元", unit_hint="亿元"),
                AmountRoleDecision(role="tender_budget", lot_key=None, amount_quote="120万元", unit_hint="万元"),
            ],
            lot_outcomes=[],
        ),
        ppp_rule_fact,
    )
    comp_ppp = overlay_composer.compose(
        doc_ppp,
        ppp_rule_fact,
        [amt_ov, {"buyer": {"name_raw": "篡改买方"}}],
        cleaner_port=cleaner,
        rule_evidence=ctx_ppp.evidence,
        overlay_evidence=ctx_ppp.evidence,
        ambiguities=ppp_amb,
    )
    assert comp_ppp.fell_back_to_rule is False, comp_ppp.validation_errors
    assert "award_amount" not in comp_ppp.composed_fact
    assert "budget" not in comp_ppp.composed_fact["lots"][0]
    assert "price" not in comp_ppp.composed_fact["lots"][0]["bid_results"][0]
    assert comp_ppp.composed_fact["budget"]["value"] == "1200000"
    assert comp_ppp.composed_fact["buyer"]["name_raw"] == "某市住建局"
    assert "buyer" in comp_ppp.blocked_tier_a_fields

    # [W2-Bug-3] Non-empty false-positive taxonomy cases trigger AMBIGUOUS_TAXONOMY (official catalog code suppresses it)
    for title, buyer_name, code in (
        ("手术室4K摄像头采购公告", "某市第一人民医院", "security_weak_current"),
        ("电梯采购及安装项目", "某省纤维检验局", "medical_equipment"),
        ("运动服采购项目", "某市体育局", "it_software"),
    ):
        d = Document({
            "snapshot_ref": "snp_" + "T" * 26,
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [{"index": 0, "kind": "heading", "text": title}],
        })
        rf = {
            "notice_type": "tender",
            "procurement_category": "goods",
            "title": {"value": title},
            "buyer": {"name_raw": buyer_name},
            "subject_categories": [{"category": {"code": code}, "prov": {"method": "rule"}}],
        }
        assert "AMBIGUOUS_TAXONOMY" in diagnose_ambiguities(d, rf), title
        rf_official = {
            **rf,
            "subject_categories": [{"category": {"code": code}, "prov": {"method": "rule", "source_tier": "official_catalog_code"}}],
        }
        assert "AMBIGUOUS_TAXONOMY" not in diagnose_ambiguities(d, rf_official), title

    # [W2-Bug-4] Multi-round additive overlay composition + atomic daily budget ledger
    evd_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    evd_db = db.Database(evd_dsns["owner"])
    store = FilesystemObjectStore(tmp_path / "obj_multi")
    pipeline = Pipeline(store, evd_packs.load(PACKS))
    html = (
        "<html><body>"
        "<h1>某市第一人民医院监护仪采购公开招标公告</h1>"
        "<p>采购人：某市第一人民医院</p>"
        "<p>预算金额：120万元；专门面向中小企业采购。</p>"
        "<p>交货期：合同签订后30日内交付并安装调试；报价为含税价。</p>"
        "</body></html>"
    ).encode("utf-8")
    snap = _ingest(
        evd_db,
        pipeline,
        Artifact(
            source_id="zhejiang-government-procurement",
            source_key="w2c-multi-overlay-1",
            media_type="text/html",
            raw=html,
            rights_tags=("public:zhejiang-government-procurement",),
            observed_at=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
            source_url="https://example.gov.cn/w2c-1",
        ),
    )
    sid = snap.snapshot_ref

    class _MultiProposer:
        model = "gpt-6.1-terra-test"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort=None):
            if text_format is TaxonomyAndPolicyMicroSchema:
                return (
                    TaxonomyAndPolicyMicroSchema(
                        is_procurement_notice=True,
                        procurement_category="goods",
                        subject_categories=[MicroSubjectCategory(code="medical_equipment", evidence_quote="监护仪采购")],
                        sme_reserved="exclusive",
                        sme_quote="专门面向中小企业采购",
                        requires_oem_auth="unknown",
                        auth_quote=None,
                    ),
                    {"input_tokens": 100, "output_tokens": 30, "reasoning_tokens": 5},
                    10,
                    None,
                )
            return (
                StructuredDetailMicroSchema(
                    sku_details=[
                        SkuDetailDecision(
                            item_name_quote="监护仪",
                            corrected_item_name_quote=None,
                            brand_quote=None,
                            model_quote=None,
                            unit_quote="台",
                            tax_regime="tax_included",
                            tax_quote="含税价",
                            delivery_scope="delivered_and_installed",
                            delivery_quote="交付并安装调试",
                        )
                    ]
                ),
                {"input_tokens": 110, "output_tokens": 40, "reasoning_tokens": 5},
                12,
                None,
            )

    mp = _MultiProposer()
    with reqctx.use(reqctx.service("evidence")):
        r1 = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, mp,
            snapshot_ids=[sid],
            kinds_override=["taxonomy_and_policy"],
            daily_token_budget=500,
            reserve_tokens_per_call=200,
        )
        assert r1["overlays_persisted"] == 1 and r1["heads_updated"] == 1 and not r1["budget_exhausted"]
        r2 = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, mp,
            snapshot_ids=[sid],
            kinds_override=["structured_detail"],
            daily_token_budget=500,
            reserve_tokens_per_call=200,
        )
        assert r2["overlays_persisted"] == 1 and r2["heads_updated"] == 1 and not r2["budget_exhausted"]
        r3 = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, mp,
            snapshot_ids=[sid],
            kinds_override=["amount_and_lot_outcome"],
            daily_token_budget=250,
            reserve_tokens_per_call=200,
        )
        assert r3["budget_exhausted"] is True and r3["overlays_persisted"] == 0

    with psycopg.connect(evd_dsns["owner"]) as conn:
        active_ids, eff_rev = conn.execute(
            "SELECT active_overlay_ids, effective_revision_id FROM evd_snapshot_heads WHERE snapshot_id = %s",
            (sid,),
        ).fetchone()
        assert len(active_ids) == 2
        eff_ext, eff_facts = conn.execute(
            "SELECT extractor, facts FROM evd_extraction_revisions WHERE id = %s",
            (eff_rev,),
        ).fetchone()
        assert eff_ext.startswith("proc.overlay-v3.") and eff_ext.endswith("@3.0.0")
        assert eff_facts[0]["lots"][0]["conditions"]["sme_policy"]["value"] == "专门面向中小企业采购"
    evd_db.close()


def test_w2c2b_compose_empty_overlay_and_legacy_llm_fallback(pg_factory, tmp_path):
    """compose() enforces NoticeInvariantSpec even with empty overlays, and v3 falls back to legacy LLM revs."""
    evd_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    evd_db = db.Database(evd_dsns["owner"])
    store = FilesystemObjectStore(tmp_path / "obj")
    doc_dict = {
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{
            "index": 0,
            "kind": "paragraph",
            "text": "某软件服务项目 采购估算金额为 154000元（含税）。最高响应限价为145283.02万元（不含税）。",
        }],
    }
    import hashlib

    raw_doc = json.dumps(doc_dict, ensure_ascii=False).encode("utf-8")
    doc_sha = hashlib.sha256(raw_doc).hexdigest()
    doc_ref = f"normalized/doc/html/1.0.0/{doc_sha}.json"
    store.put(doc_ref, raw_doc)
    raw_ref = f"raw/{doc_sha}"
    store.put(raw_ref, raw_doc)
    sid = "snp_" + "9" * 26
    doc = Document({**doc_dict, "snapshot_ref": sid})
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.6.0")
    t_sp = NoticeInvariantSpec.verify_quote_span(doc, "某软件服务项目")
    b_sp = NoticeInvariantSpec.verify_quote_span(doc, "154000元")
    m_sp = NoticeInvariantSpec.verify_quote_span(doc, "145283.02万元")
    assert t_sp is not None and b_sp is not None and m_sp is not None
    legacy_fact = {
        "id": "ntc_" + "9" * 26,
        "notice_type": "tender",
        "title": ctx.text(t_sp, method="model"),
        "budget": {"value": "154000", "currency": "CNY", "raw": b_sp.text, "prov": ctx.prov(b_sp, 0.85, method="model")},
        "max_price": {"value": "1452830200", "currency": "CNY", "raw": m_sp.text, "prov": ctx.prov(m_sp, 0.85, method="model")},
        "procurement_category": "services",
        "subject_categories": [{
            "category": {"scheme": "miaoqia.procurement.subject", "scheme_version": "0.1.0", "code": "it_software"},
            "source_field": "/title/value",
            "prov": ctx.prov(t_sp, 0.85, method="model"),
        }],
    }

    # 1. Pure compose() with empty overlay still drops corrupt max_price > budget * 1.2
    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None
    comp = overlay_composer.compose(
        doc,
        legacy_fact,
        [],
        cleaner_port=cleaner,
        rule_evidence=ctx.evidence,
    )
    assert comp.fell_back_to_rule is False, comp.validation_errors
    assert "max_price" not in comp.composed_fact
    assert any(r.startswith("dropped_notice_max_price:") for r in comp.applied_fields)

    # 2. run_micro_arbitration_v3 falls back to proc.llm-cleaner@0.6.0 when no rule revision exists
    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO evd_snapshots
                    (id, seq, source_id, source_key, normalized_hash, raw_sha256, artifact_ref, document_ref,
                     media_type, pipeline_version, rights_tags, observed_at)
                VALUES
                    (:id, 1, 'test-src', 'k9', :nh, :nh, :aref, :dref,
                     'text/html', 'doc.html@1.0.0', '["public"]'::jsonb, now())
            """),
            {"id": sid, "nh": f"sha256:{doc_sha}", "aref": raw_ref, "dref": doc_ref},
        )
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions
                    (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                VALUES
                    (:id, :sid, 'proc.llm-cleaner@0.6.0', 'INF-PROC', '0.1.0', CAST(:facts AS jsonb), 'ok', '[]'::jsonb)
            """),
            {"id": "exr_" + "9" * 26, "sid": sid, "facts": json.dumps([legacy_fact], ensure_ascii=False)},
        )
        for ev_id, ev_rec in ctx.evidence.items():
            conn.execute(
                text("""
                    INSERT INTO evd_evidence_refs
                        (id, snapshot_id, pipeline_version, locator, quote_hash)
                    VALUES
                        (:id, :sid, 'doc.html@1.0.0', CAST(:loc AS jsonb), :qh)
                """),
                {
                    "id": ev_id,
                    "sid": sid,
                    "loc": json.dumps(ev_rec["locator"], ensure_ascii=False),
                    "qh": str(ev_rec["quote_hash"]),
                },
            )

    class _EmptyAmountProposer:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort):
            return (
                AmountAndLotOutcomeMicroSchema(amount_role_decisions=[], lot_outcomes=[]),
                {"input_tokens": 50, "output_tokens": 20, "reasoning_tokens": 0},
                10,
                None,
            )

    with reqctx.use(reqctx.service("evidence")):
        res = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _EmptyAmountProposer(),
            snapshot_ids=[sid],
            kinds_override=["amount_and_lot_outcome"],
            daily_token_budget=1000,
            reserve_tokens_per_call=200,
        )
    assert res["scanned"] == 1
    assert res["overlays_persisted"] == 1, res
    assert res["heads_updated"] == 1
    with psycopg.connect(evd_dsns["owner"]) as conn:
        eff_rev = conn.execute(
            "SELECT effective_revision_id FROM evd_snapshot_heads WHERE snapshot_id = %s",
            (sid,),
        ).fetchone()[0]
        eff_facts = conn.execute(
            "SELECT facts FROM evd_extraction_revisions WHERE id = %s",
            (eff_rev,),
        ).fetchone()[0]
        assert "max_price" not in eff_facts[0]
    evd_db.close()
