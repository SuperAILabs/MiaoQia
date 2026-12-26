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
    CoreHeaderGapMicroSchema,
    LotOutcomeDecision,
    MicroSubjectCategory,
    SkuDetailDecision,
    StructuredDetailMicroSchema,
    TaxonomyAndPolicyMicroSchema,
    verify_amount_lot_micro,
    verify_header_gap_micro,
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

    from miaoqia_pack_procurement.extractors.llm_schemas import ProcurementExtractionCandidate

    for schema_cls in (
        TaxonomyAndPolicyMicroSchema,
        AmountAndLotOutcomeMicroSchema,
        StructuredDetailMicroSchema,
        CoreHeaderGapMicroSchema,
        ProcurementExtractionCandidate,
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
            evd_db, store, PACKS, proposer, snapshot_ids=[sid],
            kinds_override=["taxonomy_and_policy", "amount_and_lot_outcome"],
            dry_run=False,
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
            evd_db, store, PACKS, proposer2, snapshot_ids=[sid],
            kinds_override=["taxonomy_and_policy", "amount_and_lot_outcome"],
            dry_run=False,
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
            ],
            notice_tax_regime="unknown",
            notice_tax_quote=None,
            notice_delivery_scope="unknown",
            notice_delivery_quote=None,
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
                    ],
                    notice_tax_regime="unknown",
                    notice_tax_quote=None,
                    notice_delivery_scope="unknown",
                    notice_delivery_quote=None,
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


def test_w3a_header_gap_micro_schema_notice_sku_propagation_and_autobatch(pg_factory, tmp_path):
    """W3-A: evd 0011 accepts missing_header_fields; CoreHeaderGapMicroSchema backfills empty slots only;
    StructuredDetailMicroSchema propagates notice-wide tax/delivery; auto-batch writes zero-token checkpoints."""
    import hashlib

    evd_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    evd_db = db.Database(evd_dsns["owner"])
    store = FilesystemObjectStore(tmp_path / "obj_w3a")
    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None

    # 1. Tender missing buyer + bid_submission_at -> CoreHeaderGapMicroSchema triggers and verifies
    t_dict = {
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{
            "index": 0,
            "kind": "paragraph",
            "text": "某医院彩超采购公开招标公告 采购人：某市第二人民医院 投标文件递交截止时间：2026年12月30日09时30分",
        }],
    }
    t_doc = Document({**t_dict, "snapshot_ref": "snp_" + "A" * 26})
    t_ctx = ExtractionContext(t_doc, "proc.tender-notice@0.5.30")
    t_sp = NoticeInvariantSpec.verify_quote_span(t_doc, "某医院彩超采购公开招标公告")
    assert t_sp is not None
    t_rule = {
        "id": "ntc_" + "A" * 26,
        "notice_type": "tender",
        "title": t_ctx.text(t_sp, method="rule"),
        "procurement_category": "goods",
        "subject_categories": [{
            "category": {"scheme": "miaoqia.procurement.subject", "scheme_version": "0.1.0", "code": "medical_equipment"},
            "source_field": "/title/value",
            "prov": t_ctx.prov(t_sp, 0.9, method="rule"),
        }],
        "lots": [{"lot_key": "1"}],
    }
    t_amb = cleaner.diagnose_ambiguities(t_doc, t_rule)
    assert "AMBIGUOUS_MISSING_HEADER" in t_amb
    assert cleaner.select_micro_arbiters(t_amb) == ["full_notice_enrichment"]
    hdr_ov, _ev_refs, _rep = verify_header_gap_micro(
        t_doc,
        t_ctx,
        CoreHeaderGapMicroSchema(
            buyer_name_quote="某市第二人民医院",
            bid_submission_quote="2026年12月30日09时30分",
            winner_name_quotes=[],
            award_amount_quote=None,
            award_amount_unit_hint="none",
        ),
        t_rule,
    )
    comp_t = overlay_composer.compose(
        t_doc, t_rule, [hdr_ov], cleaner_port=cleaner, rule_evidence=t_ctx.evidence, overlay_evidence=t_ctx.evidence, ambiguities=t_amb
    )
    assert comp_t.fell_back_to_rule is False, comp_t.validation_errors
    assert comp_t.composed_fact["buyer"]["name_raw"] == "某市第二人民医院"
    assert comp_t.composed_fact["lots"][0]["deadlines"][0]["type"] == "bid_submission"

    # 2. Award with notice-wide tax/delivery clause propagates to priced items even with raw rule delivery_scope
    a_dict = {
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{
            "index": 0,
            "kind": "paragraph",
            "text": "监护仪采购结果公告 中标供应商：甲公司 中标金额：50万元 以上报价均含税 货物采购及安装 交货期：30天",
        }],
    }
    a_doc = Document({**a_dict, "snapshot_ref": "snp_" + "B" * 26})
    a_ctx = ExtractionContext(a_doc, "proc.result-notice@0.2.36")
    at_sp = NoticeInvariantSpec.verify_quote_span(a_doc, "监护仪采购结果公告")
    d_raw_sp = NoticeInvariantSpec.verify_quote_span(a_doc, "交货期：30天")
    assert at_sp is not None and d_raw_sp is not None
    a_rule = {
        "id": "ntc_" + "B" * 26,
        "notice_type": "award",
        "title": a_ctx.text(at_sp, method="rule"),
        "procurement_category": "goods",
        "subject_categories": [{
            "category": {"scheme": "miaoqia.procurement.subject", "scheme_version": "0.1.0", "code": "medical_equipment"},
            "source_field": "/title/value",
            "prov": a_ctx.prov(at_sp, 0.9, method="rule"),
        }],
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": "bdr_" + "B" * 26,
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "甲公司", "prov": a_ctx.prov(NoticeInvariantSpec.verify_quote_span(a_doc, "甲公司"), 0.9, method="rule")},
                "awarded_items": [{
                    "name": a_ctx.text(NoticeInvariantSpec.verify_quote_span(a_doc, "监护仪"), method="rule"),
                    "delivery_scope": a_ctx.text(d_raw_sp, method="rule"),
                }],
            }],
        }],
    }
    a_amb = cleaner.diagnose_ambiguities(a_doc, a_rule)
    assert "AMBIGUOUS_SKU_DETAIL" in a_amb
    sku_ov, _, _ = verify_sku_detail_micro(
        a_doc,
        a_ctx,
        StructuredDetailMicroSchema(
            sku_details=[],
            notice_tax_regime="tax_included",
            notice_tax_quote="以上报价均含税",
            notice_delivery_scope="delivered_and_installed",
            notice_delivery_quote="货物采购及安装",
        ),
    )
    comp_a = overlay_composer.compose(
        a_doc, a_rule, [sku_ov], cleaner_port=cleaner, rule_evidence=a_ctx.evidence, overlay_evidence=a_ctx.evidence, ambiguities=a_amb
    )
    assert comp_a.fell_back_to_rule is False, comp_a.validation_errors
    item_a = comp_a.composed_fact["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert item_a["tax_regime"] == "tax_included"
    assert item_a["delivery_scope"]["value"] == "货物采购及安装"

    # 3. Auto-batch mode + evd 0011 constraint accepts 'missing_header_fields' + zero-token checkpoint
    raw_t = json.dumps(t_dict, ensure_ascii=False).encode("utf-8")
    t_sha = hashlib.sha256(raw_t).hexdigest()
    t_dref = f"normalized/doc/html/1.0.0/{t_sha}.json"
    t_rref = f"raw/{t_sha}"
    store.put(t_dref, raw_t)
    store.put(t_rref, raw_t)
    sid_t = "snp_" + "A" * 26
    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO evd_snapshots
                    (id, seq, source_id, source_key, normalized_hash, raw_sha256, artifact_ref, document_ref,
                     media_type, pipeline_version, rights_tags, observed_at)
                VALUES
                    (:id, 1, 'test-src', 'kA', :nh, :nh, :aref, :dref,
                     'text/html', 'doc.html@1.0.0', '["public"]'::jsonb, now())
            """),
            {"id": sid_t, "nh": f"sha256:{t_sha}", "aref": t_rref, "dref": t_dref},
        )
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions
                    (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                VALUES
                    (:id, :sid, 'proc.tender-notice@0.5.30', 'INF-PROC', '0.1.0', CAST(:facts AS jsonb), 'ok', '[]'::jsonb)
            """),
            {"id": "exr_" + "A" * 26, "sid": sid_t, "facts": json.dumps([t_rule], ensure_ascii=False)},
        )
        for ev_id, ev_rec in t_ctx.evidence.items():
            conn.execute(
                text("""
                    INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                    VALUES (:id, :sid, 'doc.html@1.0.0', CAST(:loc AS jsonb), :qh)
                """),
                {"id": ev_id, "sid": sid_t, "loc": json.dumps(ev_rec["locator"], ensure_ascii=False), "qh": str(ev_rec["quote_hash"])},
            )

    class _HdrProposer:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort):
            if text_format is CoreHeaderGapMicroSchema:
                return (
                    CoreHeaderGapMicroSchema(
                        buyer_name_quote="某市第二人民医院",
                        bid_submission_quote="2026年12月30日09时30分",
                        winner_name_quotes=[],
                        award_amount_quote=None,
                        award_amount_unit_hint="none",
                    ),
                    {"input_tokens": 80, "output_tokens": 25, "reasoning_tokens": 5},
                    10,
                    None,
                )
            return None, {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}, 1, "skip"

    with reqctx.use(reqctx.service("evidence")):
        res_auto = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _HdrProposer(),
            snapshot_ids=[],
            max_snapshots=10,
            kinds_override=["missing_header_fields"],
            daily_token_budget=1000,
            reserve_tokens_per_call=200,
        )
    assert res_auto["scanned"] == 1
    assert res_auto["overlays_persisted"] == 1
    assert res_auto["heads_updated"] == 1
    with psycopg.connect(evd_dsns["owner"]) as conn:
        mk = conn.execute(
            "SELECT micro_schema_kind FROM evd_enrichment_overlays WHERE snapshot_id = %s",
            (sid_t,),
        ).fetchone()[0]
        assert mk == "missing_header_fields"
    evd_db.close()


def test_w3a_recall_first_digests_header_sku_creation_and_concurrent_workers(pg_factory, tmp_path):
    """W3-A recall-first checks: full table rows + adjacent paragraphs, all 7 headers + candidate rank-1,
    new SKU item creation (award & tender), medium effort across all 4 arbiters, and workers=2 concurrency."""
    import hashlib
    from miaoqia_pack_procurement.extractors.micro_arbiters import (
        _build_header_gap_digest,
        _build_sku_detail_digest,
        _build_taxonomy_digest,
    )

    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None

    # 1. Full table row + adjacent multi-line paragraph retention in _build_header_gap_digest
    hdr_doc = Document({
        "snapshot_ref": "snp_" + "C" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某中心CT设备采购磋商公告"},
            {"index": 1, "kind": "paragraph", "text": "项目基本情况：拟采购高端设备一批。"},
            {"index": 2, "kind": "paragraph", "text": "一、采购人信息"},
            {"index": 3, "kind": "paragraph", "text": "名称：浙江省某康复医学中心"},
            {
                "index": 4,
                "kind": "table",
                "rows": [
                    [{"text": "项目编号"}, {"text": "预算金额（万元）"}, {"text": "最高限价（万元）"}],
                    [{"text": "ZJ-2026-CT09"}, {"text": "200"}, {"text": "185"}],
                ],
            },
            {"index": 5, "kind": "paragraph", "text": "响应文件提交截止时间：2026年12月28日14时00分"},
        ],
    })
    hdr_ctx = ExtractionContext(hdr_doc, "proc.tender-notice@0.5.30")
    hdr_title_sp = NoticeInvariantSpec.verify_quote_span(hdr_doc, "某中心CT设备采购磋商公告")
    assert hdr_title_sp is not None
    hdr_rule = {
        "id": "ntc_" + "C" * 26,
        "notice_type": "consultation",
        "title": hdr_ctx.text(hdr_title_sp, method="rule"),
        "procurement_category": "goods",
        "subject_categories": [{
            "category": {"scheme": "miaoqia.procurement.subject", "scheme_version": "0.1.0", "code": "medical_equipment"},
            "source_field": "/title/value",
            "prov": hdr_ctx.prov(hdr_title_sp, 0.9, method="rule"),
        }],
        "lots": [{"lot_key": "1"}],
    }
    digest = _build_header_gap_digest(hdr_doc, hdr_rule)
    assert "浙江省某康复医学中心" in digest
    assert "ZJ-2026-CT09 | 200 | 185" in digest
    assert "2026年12月28日14时00分" in digest

    # Taxonomy digest includes table header + rows and >= 450 chars when body is rich
    tax_digest = _build_taxonomy_digest(hdr_doc, hdr_rule)
    assert "ZJ-2026-CT09" in tax_digest

    # Verify CoreHeaderGapMicroSchema backfills project_code, budget, max_price, bid_submission_at on consultation
    hdr_ov, _, _ = verify_header_gap_micro(
        hdr_doc,
        hdr_ctx,
        CoreHeaderGapMicroSchema(
            buyer_name_quote="浙江省某康复医学中心",
            project_code_quote="ZJ-2026-CT09",
            budget_quote="200",
            budget_unit_hint="万元",
            max_price_quote="185",
            max_price_unit_hint="万元",
            bid_submission_quote="2026年12月28日14时00分",
        ),
        hdr_rule,
    )
    comp_hdr = overlay_composer.compose(
        hdr_doc, hdr_rule, [hdr_ov], cleaner_port=cleaner, rule_evidence=hdr_ctx.evidence, overlay_evidence=hdr_ctx.evidence
    )
    assert comp_hdr.fell_back_to_rule is False, comp_hdr.validation_errors
    assert comp_hdr.composed_fact["buyer"]["name_raw"] == "浙江省某康复医学中心"
    assert comp_hdr.composed_fact["project_code"]["value"] == "ZJ-2026-CT09"
    assert comp_hdr.composed_fact["budget"]["value"] == "2000000"
    assert comp_hdr.composed_fact["max_price"]["value"] == "1850000"
    assert comp_hdr.composed_fact["lots"][0]["deadlines"][0]["type"] == "bid_submission"

    # Guard: max_price > 1.2x budget rejected in verify_header_gap_micro
    bad_mp_ov, _, bad_mp_rep = verify_header_gap_micro(
        hdr_doc,
        hdr_ctx,
        CoreHeaderGapMicroSchema(
            budget_quote="200",
            budget_unit_hint="万元",
            max_price_quote="500万元",
            max_price_unit_hint="万元",
        ),
        hdr_rule,
    )
    assert "max_price" not in bad_mp_ov

    # Candidate rank-1 backfill (is_winner MUST be False)
    cand_doc = Document({
        "snapshot_ref": "snp_" + "D" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{
            "index": 0,
            "kind": "paragraph",
            "text": "某设备采购中标候选人公示 第一中标候选人：甲医疗科技有限公司 投标报价：88万元",
        }],
    })
    cand_ctx = ExtractionContext(cand_doc, "proc.candidate-notice@0.1.0")
    ct_sp = NoticeInvariantSpec.verify_quote_span(cand_doc, "某设备采购中标候选人公示")
    assert ct_sp is not None
    cand_rule = {
        "id": "ntc_" + "D" * 26,
        "notice_type": "candidate",
        "title": cand_ctx.text(ct_sp, method="rule"),
        "lots": [{"lot_key": "1"}],
    }
    cand_ov, _, _ = verify_header_gap_micro(
        cand_doc,
        cand_ctx,
        CoreHeaderGapMicroSchema(
            candidate_rank1_name_quote="甲医疗科技有限公司",
            candidate_rank1_price_quote="88万元",
            candidate_rank1_unit_hint="万元",
        ),
        cand_rule,
    )
    comp_cand = overlay_composer.compose(
        cand_doc, cand_rule, [cand_ov], cleaner_port=cleaner, rule_evidence=cand_ctx.evidence, overlay_evidence=cand_ctx.evidence
    )
    assert comp_cand.fell_back_to_rule is False, comp_cand.validation_errors
    br0 = comp_cand.composed_fact["lots"][0]["bid_results"][0]
    assert br0["stage"] == "candidate" and br0["rank"] == 1 and br0["is_winner"] is False
    assert br0["price"]["value"] == "880000"

    # 2. Award with 0 rule awarded_items creates verbatim-anchored new SKU item
    awd_doc = Document({
        "snapshot_ref": "snp_" + "E" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "某医院设备采购中标结果公告"},
            {
                "index": 1,
                "kind": "table",
                "rows": [
                    [{"text": "品目名称"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量"}, {"text": "单位"}, {"text": "单价(元)"}, {"text": "总价(元)"}],
                    [{"text": "监护仪"}, {"text": "迈瑞"}, {"text": "uMEC12"}, {"text": "5"}, {"text": "台"}, {"text": "25000"}, {"text": "125000"}],
                ],
            },
            {"index": 2, "kind": "paragraph", "text": "以上报价均含税，含安装调试及免费质保2年。中标供应商：乙医疗有限公司"},
        ],
    })
    awd_ctx = ExtractionContext(awd_doc, "proc.result-notice@0.2.36")
    at_sp = NoticeInvariantSpec.verify_quote_span(awd_doc, "某医院设备采购中标结果公告")
    w_sp = NoticeInvariantSpec.verify_quote_span(awd_doc, "乙医疗有限公司")
    assert at_sp is not None and w_sp is not None
    awd_rule = {
        "id": "ntc_" + "E" * 26,
        "notice_type": "award",
        "title": awd_ctx.text(at_sp, method="rule"),
        "procurement_category": "goods",
        "subject_categories": [{
            "category": {"scheme": "miaoqia.procurement.subject", "scheme_version": "0.1.0", "code": "medical_equipment"},
            "source_field": "/title/value",
            "prov": awd_ctx.prov(at_sp, 0.9, method="rule"),
        }],
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": "bdr_" + "E" * 26,
                "stage": "award",
                "is_winner": True,
                "bidder": awd_ctx.org(w_sp, method="rule"),
            }],
        }],
    }
    assert "AMBIGUOUS_SKU_DETAIL" in cleaner.diagnose_ambiguities(awd_doc, awd_rule)
    assert "迈瑞 | uMEC12" in _build_sku_detail_digest(awd_doc, awd_rule)
    sku_ov, _, sku_rep = verify_sku_detail_micro(
        awd_doc,
        awd_ctx,
        StructuredDetailMicroSchema(
            sku_details=[
                SkuDetailDecision(
                    item_name_quote="监护仪",
                    brand_quote="迈瑞",
                    model_quote="uMEC12",
                    spec_quote="uMEC12",
                    quantity_quote="5",
                    unit_quote="台",
                    unit_price_quote="25000",
                    unit_price_unit_hint="元",
                    total_price_quote="125000",
                    total_price_unit_hint="元",
                )
            ],
            notice_tax_regime="tax_included",
            notice_tax_quote="以上报价均含税",
            notice_delivery_scope="delivered_and_installed",
            notice_delivery_quote="含安装调试及免费质保2年",
        ),
    )
    comp_awd = overlay_composer.compose(
        awd_doc, awd_rule, [sku_ov], cleaner_port=cleaner, rule_evidence=awd_ctx.evidence, overlay_evidence=awd_ctx.evidence
    )
    assert comp_awd.fell_back_to_rule is False, (comp_awd.validation_errors, sku_rep)
    new_ai = comp_awd.composed_fact["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert new_ai["name"]["value"] == "监护仪"
    assert new_ai["brand"]["value"] == "迈瑞"
    assert new_ai["model"]["value"] == "uMEC12"
    assert new_ai["unit_price"]["value"] == "25000"
    assert new_ai["unit_price_unit"]["value"] == "台"
    assert new_ai["total_price"]["value"] == "125000"
    assert new_ai["tax_regime"] == "tax_included"

    # 3. Tender with 0 lot.items creates schema-valid solicitation item (brand_required/model_required/unit_price)
    tnd_doc = Document({
        "snapshot_ref": "snp_" + "F" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{
            "index": 0,
            "kind": "paragraph",
            "text": "彩超采购招标公告 标的：彩超机 品牌：GE 型号：Logiq E10 单价：300000元/台",
        }],
    })
    tnd_ctx = ExtractionContext(tnd_doc, "proc.tender-notice@0.5.30")
    tt_sp = NoticeInvariantSpec.verify_quote_span(tnd_doc, "彩超采购招标公告")
    assert tt_sp is not None
    tnd_rule = {
        "id": "ntc_" + "F" * 26,
        "notice_type": "tender",
        "title": tnd_ctx.text(tt_sp, method="rule"),
        "lots": [{"lot_key": "1"}],
    }
    assert "AMBIGUOUS_SKU_DETAIL" in cleaner.diagnose_ambiguities(tnd_doc, tnd_rule)
    tnd_sku_ov, _, _ = verify_sku_detail_micro(
        tnd_doc,
        tnd_ctx,
        StructuredDetailMicroSchema(
            sku_details=[
                SkuDetailDecision(
                    item_name_quote="彩超机",
                    brand_quote="GE",
                    model_quote="Logiq E10",
                    unit_price_quote="300000元/台",
                    unit_price_unit_hint="元",
                )
            ]
        ),
    )
    comp_tnd = overlay_composer.compose(
        tnd_doc, tnd_rule, [tnd_sku_ov], cleaner_port=cleaner, rule_evidence=tnd_ctx.evidence, overlay_evidence=tnd_ctx.evidence
    )
    assert comp_tnd.fell_back_to_rule is False, comp_tnd.validation_errors
    sol_it = comp_tnd.composed_fact["lots"][0]["items"][0]
    assert sol_it["brand_required"]["value"] == "GE"
    assert sol_it["model_required"]["value"] == "Logiq E10"
    assert sol_it["unit_price"]["value"] == "300000"
    assert sol_it["unit_price_unit"]["value"] == "台"

    # 4. All 4 micro-arbiters use reasoning_effort='medium'
    seen_efforts: dict[str, str] = {}

    class _EffortRecorder:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort):
            seen_efforts[text_format.__name__] = reasoning_effort
            return None, {"input_tokens": 1, "output_tokens": 1, "reasoning_tokens": 0}, 1, "noop"

    for k in ("taxonomy_and_policy", "amount_and_lot_outcome", "structured_detail", "missing_header_fields"):
        cleaner.arbitrate_micro(k, hdr_doc, hdr_rule, _EffortRecorder())
    assert seen_efforts == {
        "TaxonomyAndPolicyMicroSchema": "medium",
        "AmountAndLotOutcomeMicroSchema": "medium",
        "StructuredDetailMicroSchema": "medium",
        "CoreHeaderGapMicroSchema": "medium",
    }

    # 5. Concurrent workers=2 run_micro_arbitration_v3 without MissingContext or DB errors
    evd_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    evd_db = db.Database(evd_dsns["owner"], pool_size=6, max_overflow=2)
    store = FilesystemObjectStore(tmp_path / "obj_conc")
    sids: list[str] = []
    for idx_ch in ("G", "H"):
        d_dict = {
            "pipeline_version": "doc.html@1.0.0",
            "media_type": "text/html",
            "blocks": [{
                "index": 0,
                "kind": "paragraph",
                "text": f"某院监护仪采购公开招标公告{idx_ch} 项目编号：ZJ-2026-W{idx_ch} 采购人：某市人民医院",
            }],
        }
        raw = json.dumps(d_dict, ensure_ascii=False).encode("utf-8")
        sha = hashlib.sha256(raw).hexdigest()
        dref = f"normalized/doc/html/1.0.0/{sha}.json"
        rref = f"raw/{sha}"
        store.put(dref, raw)
        store.put(rref, raw)
        sid = "snp_" + idx_ch * 26
        sids.append(sid)
        d_obj = Document({**d_dict, "snapshot_ref": sid})
        c_ctx = ExtractionContext(d_obj, "proc.tender-notice@0.5.30")
        sp_t = NoticeInvariantSpec.verify_quote_span(d_obj, f"某院监护仪采购公开招标公告{idx_ch}")
        assert sp_t is not None
        r_fact = {
            "id": "ntc_" + idx_ch * 26,
            "notice_type": "tender",
            "title": c_ctx.text(sp_t, method="rule"),
            "lots": [{"lot_key": "1"}],
        }
        with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
            conn.execute(
                text("""
                    INSERT INTO evd_snapshots
                        (id, seq, source_id, source_key, normalized_hash, raw_sha256, artifact_ref, document_ref,
                         media_type, pipeline_version, rights_tags, observed_at)
                    VALUES (:id, 1, 'conc-src', :sk, :nh, :nh, :aref, :dref, 'text/html', 'doc.html@1.0.0', '["public"]'::jsonb, now())
                """),
                {"id": sid, "sk": f"k{idx_ch}", "nh": f"sha256:{sha}", "aref": rref, "dref": dref},
            )
            conn.execute(
                text("""
                    INSERT INTO evd_extraction_revisions
                        (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                    VALUES (:id, :sid, 'proc.tender-notice@0.5.30', 'INF-PROC', '0.1.0', CAST(:facts AS jsonb), 'ok', '[]'::jsonb)
                """),
                {"id": "exr_" + idx_ch * 26, "sid": sid, "facts": json.dumps([r_fact], ensure_ascii=False)},
            )
            for ev_id, ev_rec in c_ctx.evidence.items():
                conn.execute(
                    text("""
                        INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                        VALUES (:id, :sid, 'doc.html@1.0.0', CAST(:loc AS jsonb), :qh)
                    """),
                    {"id": ev_id, "sid": sid, "loc": json.dumps(ev_rec["locator"], ensure_ascii=False), "qh": str(ev_rec["quote_hash"])},
                )

    class _ConcProposer:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort):
            assert reasoning_effort == "medium"
            return (
                CoreHeaderGapMicroSchema(buyer_name_quote="某市人民医院"),
                {"input_tokens": 50, "output_tokens": 20, "reasoning_tokens": 5},
                5,
                None,
            )

    with reqctx.use(reqctx.service("evidence")):
        res_conc = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _ConcProposer(),
            snapshot_ids=[],
            max_snapshots=10,
            kinds_override=["missing_header_fields"],
            daily_token_budget=1000,
            reserve_tokens_per_call=100,
            workers=2,
            source_id="conc-src",
        )
    assert res_conc["scanned"] == 2
    assert res_conc["overlays_persisted"] == 2
    assert res_conc["heads_updated"] == 2
    assert res_conc["errors"] == 0
    evd_db.close()


def test_w3a_full_notice_enrichment_overlay_e2e(pg_factory, tmp_path):
    """W3-A: full_notice_enrichment is the default v3 engine, removes _locator_within_title & is_blocked_*_title
    vetoes in pure_invariant_mode, enriches search_keywords/decision_brief/awarded_items (unit_price_unit from unit_quote),
    persists under evd 0011, protects Tier-A fields, and passes INV-01 with zero orphan ev_*."""
    import hashlib
    from miaoqia_pack_procurement.extractors.llm_schemas import (
        AwardedItemCandidate,
        BidResultCandidate,
        DecisionBriefCandidate,
        DecisionBriefCitationCandidate,
        LotCandidate,
        ProcurementExtractionCandidate,
        SearchKeywordCandidate,
        SubjectCategoryCandidate,
    )

    evd_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    evd_db = db.Database(evd_dsns["owner"], pool_size=4)
    store = FilesystemObjectStore(tmp_path / "obj_full_v3")
    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None
    assert cleaner.select_micro_arbiters(["AMBIGUOUS_TAXONOMY"]) == ["full_notice_enrichment"]
    assert cleaner.select_micro_arbiters(["MISSING_SEARCH_ENRICHMENT"]) == ["full_notice_enrichment"]
    assert cleaner.select_micro_arbiters([]) == []

    # Generic title containing '医院' + '体检' (legacy regex veto would block medical_equipment),
    # real medical device details inside body table (no _locator_within_title allowed!).
    doc_dict = {
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市医院员工体检中心配套项目中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "项目编号：ZJ-2026-FULL01 采购人：某市第一人民医院"},
            {
                "index": 2,
                "kind": "table",
                "rows": [
                    [{"text": "品目名称"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量"}, {"text": "单位"}, {"text": "单价(元)"}],
                    [{"text": "彩色多普勒超声诊断仪"}, {"text": "迈瑞"}, {"text": "Resona I9"}, {"text": "2"}, {"text": "台"}, {"text": "1800000"}],
                ],
            },
            {"index": 3, "kind": "paragraph", "text": "中标供应商：浙江瑞康医疗科技有限公司 中标金额：360万元 以上报价均含税"},
        ],
    }
    raw = json.dumps(doc_dict, ensure_ascii=False).encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    dref = f"normalized/doc/html/1.0.0/{sha}.json"
    rref = f"raw/{sha}"
    store.put(dref, raw)
    store.put(rref, raw)
    sid = "snp_" + "J" * 26
    doc_obj = Document({**doc_dict, "snapshot_ref": sid})
    r_ctx = ExtractionContext(doc_obj, "proc.result-notice@0.2.36")
    t_sp = NoticeInvariantSpec.verify_quote_span(doc_obj, "某市医院员工体检中心配套项目中标结果公告")
    pc_sp = NoticeInvariantSpec.verify_quote_span(doc_obj, "ZJ-2026-FULL01")
    assert t_sp is not None and pc_sp is not None
    rule_fact = {
        "id": "ntc_" + "J" * 26,
        "notice_type": "award",
        "title": r_ctx.text(t_sp, method="rule"),
        "project_code": r_ctx.text(pc_sp, method="rule"),
        "lots": [{"lot_key": "1"}],
    }
    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        conn.execute(
            text("""
                INSERT INTO evd_snapshots
                    (id, seq, source_id, source_key, normalized_hash, raw_sha256, artifact_ref, document_ref,
                     media_type, pipeline_version, rights_tags, observed_at)
                VALUES (:id, 1, 'full-src', 'kJ', :nh, :nh, :aref, :dref, 'text/html', 'doc.html@1.0.0', '["public"]'::jsonb, now())
            """),
            {"id": sid, "nh": f"sha256:{sha}", "aref": rref, "dref": dref},
        )
        conn.execute(
            text("""
                INSERT INTO evd_extraction_revisions
                    (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
                VALUES (:id, :sid, 'proc.result-notice@0.2.36', 'INF-PROC', '0.1.0', CAST(:facts AS jsonb), 'ok', '[]'::jsonb)
            """),
            {"id": "exr_" + "J" * 26, "sid": sid, "facts": json.dumps([rule_fact], ensure_ascii=False)},
        )
        for ev_id, ev_rec in r_ctx.evidence.items():
            conn.execute(
                text("""
                    INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                    VALUES (:id, :sid, 'doc.html@1.0.0', CAST(:loc AS jsonb), :qh)
                """),
                {"id": ev_id, "sid": sid, "loc": json.dumps(ev_rec["locator"], ensure_ascii=False), "qh": str(ev_rec["quote_hash"])},
            )

    class _FullProposer:
        model = "gpt-6.1-terra"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort):
            assert text_format is ProcurementExtractionCandidate
            assert reasoning_effort == "medium"
            assert "彩色多普勒超声诊断仪" in input_text
            return (
                ProcurementExtractionCandidate(
                    is_procurement_notice=True,
                    notice_type="award",
                    procurement_category="goods",
                    trading_system="government_procurement",
                    method="open_tender",
                    title_quote="某市医院员工体检中心配套项目中标结果公告",
                    amendment_summary_quote=None,
                    notice_code_quote=None,
                    project_code_quote="WRONG-CODE-IGNORED",
                    approval_code_quote=None,
                    funding_source_quote=None,
                    buyer_quote="某市第一人民医院",
                    buyer_uscc_quote=None,
                    agency_quote=None,
                    agency_uscc_quote=None,
                    project_owner_quote=None,
                    project_owner_uscc_quote=None,
                    single_source_supplier_quote=None,
                    single_source_supplier_uscc_quote=None,
                    budget_quote=None,
                    max_price_quote=None,
                    award_amount_quote="360万元",
                    published_at_quote=None,
                    location_quote="某市",
                    result_details_pending_quote=None,
                    contacts=[],
                    subject_categories=[
                        SubjectCategoryCandidate(code="medical_equipment", evidence_quote="彩色多普勒超声诊断仪"),
                    ],
                    flexible_attributes=[],
                    semantic_tags=[],
                    search_keywords=[
                        SearchKeywordCandidate(keyword="彩超", evidence_quote="彩色多普勒超声诊断仪"),
                        SearchKeywordCandidate(keyword="迈瑞", evidence_quote="迈瑞"),
                    ],
                    decision_brief=DecisionBriefCandidate(
                        summary="某市第一人民医院采购迈瑞Resona I9彩色多普勒超声诊断仪2台，单价180万元，中标总金额360万元，由浙江瑞康医疗科技有限公司中标。",
                        citations=[
                            DecisionBriefCitationCandidate(
                                claim="中标总金额360万元",
                                block_index=3,
                                row_index=None,
                                evidence_quote="中标金额：360万元",
                            )
                        ],
                    ),
                    contract=None,
                    lots=[
                        LotCandidate(
                            lot_key="1",
                            name_quote=None,
                            procurement_category="goods",
                            budget_quote=None,
                            max_price_quote=None,
                            bid_bond_quote=None,
                            document_fee_quote=None,
                            evaluation_method=None,
                            consortium_allowed=None,
                            authorization_required=None,
                            deadlines=[],
                            items=[],
                            requirements=[],
                            conditions=None,
                            bid_results=[
                                BidResultCandidate(
                                    stage="award",
                                    result_kind="contract_award",
                                    is_winner=True,
                                    rank=1,
                                    bidder_quote="浙江瑞康医疗科技有限公司",
                                    bidder_uscc_quote=None,
                                    price_quote="360万元",
                                    price_kind="total",
                                    consortium_member_quotes=[],
                                    awarded_items=[
                                        AwardedItemCandidate(
                                            name_quote="彩色多普勒超声诊断仪",
                                            spec_quote="Resona I9",
                                            brand_quote="迈瑞",
                                            model_quote="Resona I9",
                                            manufacturer_quote=None,
                                            quantity_quote="2",
                                            unit_quote="台",
                                            unit_price_quote="1800000",
                                            unit_price_unit_quote=None,  # tests fallback from unit_quote!
                                            total_price_quote=None,
                                            tax_regime_quote="以上报价均含税",
                                            delivery_scope_quote=None,
                                        )
                                    ],
                                )
                            ],
                        )
                    ],
                ),
                {"input_tokens": 500, "output_tokens": 200, "reasoning_tokens": 40},
                120,
                None,
            )

    with reqctx.use(reqctx.service("evidence")):
        res = overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _FullProposer(),
            snapshot_ids=[sid],
            max_snapshots=5,
            daily_token_budget=5000,
            reserve_tokens_per_call=500,
        )
    assert res["scanned"] == 1
    assert res["overlays_persisted"] == 1
    assert res["heads_updated"] == 1
    assert res["errors"] == 0

    with psycopg.connect(evd_dsns["owner"]) as conn:
        mk = conn.execute(
            "SELECT micro_schema_kind FROM evd_enrichment_overlays WHERE snapshot_id = %s",
            (sid,),
        ).fetchone()[0]
        assert mk == "full_notice_enrichment"
        eff_rev = conn.execute(
            "SELECT effective_revision_id FROM evd_snapshot_heads WHERE snapshot_id = %s",
            (sid,),
        ).fetchone()[0]
        eff_fact = conn.execute(
            "SELECT facts FROM evd_extraction_revisions WHERE id = %s",
            (eff_rev,),
        ).fetchone()[0][0]
        # Tier-A project_code protected; body-grounded medical_equipment kept (no regex veto / title restriction!).
        assert eff_fact["project_code"]["value"] == "ZJ-2026-FULL01"
        assert [sc["category"]["code"] for sc in eff_fact["subject_categories"]] == ["medical_equipment"]
        assert eff_fact["subject_categories"][0]["source_field"] == "/body"
        assert eff_fact["buyer"]["name_raw"] == "某市第一人民医院"
        assert eff_fact["award_amount"]["value"] == "3600000"
        assert len(eff_fact["search_keywords"]) == 2
        ai = eff_fact["lots"][0]["bid_results"][0]["awarded_items"][0]
        assert ai["unit_price"]["value"] == "1800000"
        assert ai["unit_price_unit"]["value"] == "台"
        assert ai["tax_regime"] == "tax_included"

        # Verify zero orphan ev_* refs in the composed revision against evd_evidence_refs
        stored_evs = {r[0] for r in conn.execute("SELECT id FROM evd_evidence_refs WHERE snapshot_id = %s", (sid,)).fetchall()}
        from miaoqia.sdk.validation import evidence_links as _ev_links
        used_evs = {ref for _, ref in _ev_links([eff_fact])}
        assert used_evs and used_evs.issubset(stored_evs)
    evd_db.close()


def test_w3a_precision_guards_approval_code_unit_price_dedup_and_contract_budget():
    """W3-A precision guards: reject approval doc codes from project_code, prevent duplicate
    lot.items/awarded_items unit_price, fuzzy-merge 1-to-1/substring items, and block contract.amount as budget."""
    from miaoqia_pack_procurement.extractors.llm_verified import verify_model_extraction

    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None

    # (a) Approval doc code rejected from project_code; finance plan code accepted
    doc_code_1 = Document({
        "snapshot_ref": "snp_" + "F" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "某工程招标公告 批准文号：江发改【2025】335号 财政计划号：新田财项[2026]第00159号"},
        ],
    })
    ctx_1 = ExtractionContext(doc_code_1, "proc.overlay-v3.full-notice@3.0.0")
    res_rej = verify_model_extraction(
        doc_code_1,
        ctx_1,
        {
            "notice_type": "tender",
            "title_quote": "某工程招标公告",
            "project_code_quote": "江发改【2025】335号",
        },
        pure_invariant_mode=True,
    )
    assert res_rej.facts and "project_code" not in res_rej.facts[0]
    assert any(w.get("code") == "UNVERIFIED_MODEL_APPROVAL_CODE" for w in res_rej.warnings)

    ctx_2 = ExtractionContext(doc_code_1, "proc.overlay-v3.full-notice@3.0.0")
    res_acc = verify_model_extraction(
        doc_code_1,
        ctx_2,
        {
            "notice_type": "tender",
            "title_quote": "某工程招标公告",
            "project_code_quote": "新田财项[2026]第00159号",
        },
        pure_invariant_mode=True,
    )
    assert res_acc.facts and res_acc.facts[0]["project_code"]["value"] == "新田财项[2026]第00159号"

    # (b) Award notice with both lot.items and bid_results[].awarded_items keeps awarded_items only (single unit_price)
    doc_awd = Document({
        "snapshot_ref": "snp_" + "G" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "某设备采购中标公告 采购人：甲医院 中标人：乙公司 标的：高端彩超 数量：2台 单价：475000元"},
            {"index": 1, "kind": "paragraph", "text": "中标金额：950000元"},
        ],
    })
    ctx_awd = ExtractionContext(doc_awd, "proc.overlay-v3.full-notice@3.0.0")
    res_awd = verify_model_extraction(
        doc_awd,
        ctx_awd,
        {
            "notice_type": "award",
            "title_quote": "某设备采购中标公告",
            "buyer_quote": "甲医院",
            "budget_quote": "950000元",
            "award_amount_quote": "950000元",
            "lots": [{
                "lot_key": "1",
                "items": [{
                    "name_quote": "高端彩超",
                    "quantity_quote": "2",
                    "unit_quote": "台",
                    "unit_price_quote": "475000元",
                    "unit_price_unit_quote": "台",
                }],
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder_quote": "乙公司",
                    "price_quote": "950000元",
                    "awarded_items": [{
                        "name_quote": "高端彩超",
                        "quantity_quote": "2",
                        "unit_quote": "台",
                        "unit_price_quote": "475000元",
                        "unit_price_unit_quote": "台",
                    }],
                }],
            }],
        },
        pure_invariant_mode=True,
    )
    assert res_awd.facts
    f_awd = res_awd.facts[0]
    assert "items" not in f_awd["lots"][0]
    assert len(f_awd["lots"][0]["bid_results"][0]["awarded_items"]) == 1
    assert "budget" not in f_awd
    assert any(w.get("code") == "UNVERIFIED_MODEL_BUDGET_EQUALS_AWARD_SPAN" for w in res_awd.warnings)

    # (c) _merge_awarded_item_lists merges 1-to-1 and unique substring items without duplicating unit_price
    base_1 = [{"name": {"value": "彩色多普勒超声诊断仪"}, "unit_price": {"value": "950000", "currency": "CNY"}, "unit_price_unit": {"value": "台"}}]
    llm_1 = [{"name": {"value": "彩色多普勒超声诊断系统"}, "brand": {"value": "迈瑞"}, "unit_price": {"value": "950000", "currency": "CNY"}, "unit_price_unit": {"value": "台"}}]
    assert cleaner._merge_awarded_item_lists(base_1, llm_1) is True
    assert len(base_1) == 1
    assert base_1[0]["brand"]["value"] == "迈瑞"

    base_sub = [
        {"name": {"value": "全自动生化分析仪（核心）"}, "unit_price": {"value": "500000", "currency": "CNY"}, "unit_price_unit": {"value": "台"}},
        {"name": {"value": "医用离心机"}, "unit_price": {"value": "20000", "currency": "CNY"}, "unit_price_unit": {"value": "台"}},
    ]
    llm_sub = [
        {"name": {"value": "全自动生化分析仪"}, "model": {"value": "BS-2000M"}},
        {"name": {"value": "血球分析仪"}, "unit_price": {"value": "180000", "currency": "CNY"}, "unit_price_unit": {"value": "台"}},
    ]
    assert cleaner._merge_awarded_item_lists(base_sub, llm_sub) is True
    assert len(base_sub) == 3
    assert base_sub[0]["model"]["value"] == "BS-2000M"

    # (d) Contract overlay blocks budget == contract.amount and prunes duplicated rule lot.items
    doc_ctr = Document({
        "snapshot_ref": "snp_" + "H" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "某设备采购合同公告 合同金额：10012194.9元 标的：服务器 数量：1台 单价：950000元"},
        ],
    })
    ctx_ctr = ExtractionContext(doc_ctr, "proc.contract-notice@0.2.0")
    t_sp = NoticeInvariantSpec.verify_quote_span(doc_ctr, "某设备采购合同公告")
    a_sp = NoticeInvariantSpec.verify_quote_span(doc_ctr, "10012194.9元")
    n_sp = NoticeInvariantSpec.verify_quote_span(doc_ctr, "服务器")
    p_sp = NoticeInvariantSpec.verify_quote_span(doc_ctr, "950000元")
    u_sp = NoticeInvariantSpec.verify_quote_span(doc_ctr, "台")
    assert all(x is not None for x in (t_sp, a_sp, n_sp, p_sp, u_sp))
    composed_ctr = {
        "id": "ntc_" + "H" * 26,
        "notice_type": "contract",
        "title": ctx_ctr.text(t_sp, method="rule"),
        "contract": {
            "amount": {"value": "10012194.9", "currency": "CNY", "raw": a_sp.text, "prov": ctx_ctr.prov(a_sp, 0.9, method="rule")},
            "items": [{
                "name": ctx_ctr.text(n_sp, method="rule"),
                "unit_price": {"value": "950000", "currency": "CNY", "raw": p_sp.text, "prov": ctx_ctr.prov(p_sp, 0.9, method="rule")},
                "unit_price_unit": ctx_ctr.text(u_sp, method="rule"),
            }],
        },
        "lots": [{
            "lot_key": "1",
            "items": [{
                "name": ctx_ctr.text(n_sp, method="rule"),
                "unit_price": {"value": "950000", "currency": "CNY", "raw": p_sp.text, "prov": ctx_ctr.prov(p_sp, 0.9, method="rule")},
                "unit_price_unit": ctx_ctr.text(u_sp, method="rule"),
            }],
        }],
    }
    full_ctr = {
        "notice_type": "contract",
        "budget": {"value": "10012194.9", "currency": "CNY", "raw": a_sp.text, "prov": ctx_ctr.prov(a_sp, 0.88, method="model")},
        "lots": [{
            "lot_key": "1",
            "items": [{
                "name": ctx_ctr.text(n_sp, method="model"),
                "unit_price": {"value": "950000", "currency": "CNY", "raw": p_sp.text, "prov": ctx_ctr.prov(p_sp, 0.88, method="model")},
                "unit_price_unit": ctx_ctr.text(u_sp, method="model"),
            }],
        }],
    }
    cleaner._apply_full_notice_overlay(composed_ctr, full_ctr)
    assert "budget" not in composed_ctr
    assert "items" not in composed_ctr["lots"][0]


def test_w3a_shared_span_no_eviction_corrupt_rule_upgrades_and_consortium_split():
    """W3-A: rejected spec/model never evicts shared ev_* used by subject_categories;
    label-prefixed specs strip cleanly; corrupt rule buyer/project_code upgrade; consortium winners split."""
    from miaoqia_pack_procurement.extractors.llm_verified import verify_model_extraction
    from miaoqia.sdk.validation import evidence_links as _ev_links

    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None

    # 1. Shared-span non-eviction + label-prefixed spec stripping + duplicate spec == model drop
    doc_sh = Document({
        "snapshot_ref": "snp_" + "J" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "某环保工程施工招标公告"},
            {"index": 1, "kind": "paragraph", "text": "通道机 维保包 规格型号（或服务要求）：G6080 有效单通道尺寸(WH)mm：≥670*800 1年维保服务"},
        ],
    })
    ctx_sh = ExtractionContext(doc_sh, "proc.overlay-v3.full-notice@3.0.0")
    res_sh = verify_model_extraction(
        doc_sh,
        ctx_sh,
        {
            "notice_type": "tender",
            "title_quote": "某环保工程施工招标公告",
            "subject_categories": [
                {"code": "environmental_protection", "evidence_quote": "环保"},
                {"code": "construction_engineering", "evidence_quote": "1年维保服务"},
            ],
            "lots": [{
                "lot_key": "1",
                "items": [
                    {
                        "name_quote": "G6080",
                        "model_required_quote": "G6080",
                        "spec_quote": "规格型号（或服务要求）：G6080",
                    },
                    {
                        "name_quote": "通道机",
                        "spec_quote": "有效单通道尺寸(WH)mm：≥670*800",
                    },
                    {
                        "name_quote": "维保包",
                        "spec_quote": "1年维保服务",
                    },
                ],
            }],
        },
        pure_invariant_mode=True,
    )
    assert res_sh.facts
    f_sh = res_sh.facts[0]
    used_sh = {ref for _, ref in _ev_links([f_sh])}
    assert used_sh and used_sh.issubset(set(ctx_sh.evidence.keys()))
    it0, it1, it2 = f_sh["lots"][0]["items"]
    assert it0["model_required"]["value"] == "G6080" and "spec" not in it0
    assert it1["spec"]["value"] == "≥670*800"
    assert "spec" not in it2

    # 2. Corrupt rule buyer (embedded phone/addr & person title) + corrupt 74-char rule project_code + consortium split
    doc_up = Document({
        "snapshot_ref": "snp_" + "K" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "某项目中标公告 采购人：隆回县第二中学 项目编号：0747-2660SCCZUL26 中标人：沐川县交通建设发展有限公司（贵州中辰建筑设计有限公司）"},
        ],
    })
    ctx_up = ExtractionContext(doc_up, "proc.result-notice@0.2.36")
    t_sp = NoticeInvariantSpec.verify_quote_span(doc_up, "某项目中标公告")
    b_sp = NoticeInvariantSpec.verify_quote_span(doc_up, "隆回县第二中学")
    c_sp = NoticeInvariantSpec.verify_quote_span(doc_up, "0747-2660SCCZUL26")
    w_lead_sp = NoticeInvariantSpec.verify_quote_span(doc_up, "沐川县交通建设发展有限公司")
    w_mem_sp = NoticeInvariantSpec.verify_quote_span(doc_up, "贵州中辰建筑设计有限公司")
    w_cat_sp = NoticeInvariantSpec.verify_quote_span(doc_up, "沐川县交通建设发展有限公司（贵州中辰建筑设计有限公司）")
    assert all(x is not None for x in (t_sp, b_sp, c_sp, w_lead_sp, w_mem_sp, w_cat_sp))

    composed = {
        "id": "ntc_" + "K" * 26,
        "notice_type": "award",
        "title": ctx_up.text(t_sp, method="rule"),
        "buyer": {"name_raw": "隆回县第二中学、湖南省 ·邵阳市 · 隆回县 · 隆回县花门街道澄水路 438 号、肖佐凡、13349699888", "prov": ctx_up.prov(b_sp, 0.95, method="rule")},
        "project_code": {"value": "0747-2660SCCZUL26 3、变更内容：招标文件第一章5.1投标文件递交截止时间由2026年变更为2026年。 4、联系方式：", "prov": ctx_up.prov(c_sp, 0.95, method="rule")},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": "bdr_" + "K" * 26,
                "stage": "award",
                "is_winner": True,
                "bidder": ctx_up.org(w_cat_sp, confidence=0.95, method="rule"),
            }],
        }],
    }
    full_ov = {
        "notice_type": "award",
        "buyer": ctx_up.org(b_sp, confidence=0.88, method="model"),
        "project_code": ctx_up.text(c_sp, confidence=0.88, method="model"),
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": "bdr_" + "L" * 26,
                "stage": "award",
                "is_winner": True,
                "bidder": ctx_up.org(w_lead_sp, confidence=0.88, method="model"),
                "consortium_members": [ctx_up.org(w_mem_sp, confidence=0.88, method="model")],
            }],
        }],
    }
    applied, _blocked = cleaner._apply_full_notice_overlay(composed, full_ov)
    assert composed["buyer"]["name_raw"] == "隆回县第二中学"
    assert composed["project_code"]["value"] == "0747-2660SCCZUL26"
    br0 = composed["lots"][0]["bid_results"][0]
    assert br0["bidder"]["name_raw"] == "沐川县交通建设发展有限公司"
    assert [m["name_raw"] for m in br0["consortium_members"]] == ["贵州中辰建筑设计有限公司"]
    assert "lots.bid_results.bidder.consortium_split" in applied

    # Also verify person-title rule buyer ('叶经理 （业主代表）') triggers upgrade
    composed_mgr = {
        "id": "ntc_" + "M" * 26,
        "notice_type": "award",
        "buyer": {"name_raw": "叶经理 （业主代表）", "prov": ctx_up.prov(b_sp, 0.95, method="rule")},
        "lots": [{"lot_key": "1"}],
    }
    cleaner._apply_full_notice_overlay(composed_mgr, {"notice_type": "award", "buyer": ctx_up.org(b_sp, confidence=0.88, method="model")})
    assert composed_mgr["buyer"]["name_raw"] == "隆回县第二中学"


def test_w3a_audit_ambiguity_triggers_and_candidate_ranks_merge():
    """W3-A audit fixes: diagnose_ambiguities catches amendment diff, missing location, and solicitation
    multi-lot/requirements gaps; candidate overlay appends ranks 2/3 with is_winner=False without adding award winners."""
    cleaner = evd_packs.load_enrichment_cleaner(PACKS)
    assert cleaner is not None

    # 1. Amendment without changes + missing location
    doc_amd = Document({
        "snapshot_ref": "snp_" + "N" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{"index": 0, "kind": "paragraph", "text": "某设备采购更正公告 现将开标时间延期。"}],
    })
    amb_amd = cleaner.diagnose_ambiguities(
        doc_amd,
        {"notice_type": "amendment", "title": {"value": "某设备采购更正公告"}, "amendment": {"changes": []}},
    )
    assert "AMBIGUOUS_AMENDMENT_DIFF" in amb_amd
    assert "AMBIGUOUS_MISSING_LOCATION" in amb_amd

    # 2. Tender with single empty lot and multi-lot/qualification cues
    doc_ten = Document({
        "snapshot_ref": "snp_" + "P" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{"index": 0, "kind": "paragraph", "text": "某采购项目招标公告 特定资格要求：具备甲级资质；第二包预算50万元。"}],
    })
    amb_ten = cleaner.diagnose_ambiguities(
        doc_ten,
        {
            "notice_type": "tender",
            "title": {"value": "某采购项目招标公告"},
            "location": {"code": "330100"},
            "lots": [{"lot_key": "1"}],
        },
    )
    assert "AMBIGUOUS_LOT_OR_REQUIREMENTS" in amb_ten
    assert "AMBIGUOUS_MISSING_LOCATION" not in amb_ten

    # 3. Candidate notice merges ranks 2 and 3 with is_winner=False
    cand_doc = Document({
        "snapshot_ref": "snp_" + "Q" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [{"index": 0, "kind": "paragraph", "text": "第一：甲公司；第二：乙公司；第三：丙公司。"}],
    })
    c_ctx = ExtractionContext(cand_doc, "proc.result-notice@0.2.36")
    sp_a = NoticeInvariantSpec.verify_quote_span(cand_doc, "甲公司")
    sp_b = NoticeInvariantSpec.verify_quote_span(cand_doc, "乙公司")
    sp_c = NoticeInvariantSpec.verify_quote_span(cand_doc, "丙公司")
    assert all(x is not None for x in (sp_a, sp_b, sp_c))

    composed_cand = {
        "notice_type": "candidate",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{"id": "bdr_1", "stage": "candidate", "rank": 1, "is_winner": False, "bidder": c_ctx.org(sp_a, method="rule")}],
        }],
    }
    full_cand = {
        "notice_type": "candidate",
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"id": "bdr_1m", "stage": "candidate", "rank": 1, "is_winner": False, "bidder": c_ctx.org(sp_a, method="model")},
                {"id": "bdr_2m", "stage": "candidate", "rank": 2, "is_winner": True, "bidder": c_ctx.org(sp_b, method="model")},
                {"id": "bdr_3m", "stage": "candidate", "rank": 3, "is_winner": False, "bidder": c_ctx.org(sp_c, method="model")},
            ],
        }],
    }
    applied_c, _ = cleaner._apply_full_notice_overlay(composed_cand, full_cand)
    brs_c = composed_cand["lots"][0]["bid_results"]
    assert [b["bidder"]["name_raw"] for b in brs_c] == ["甲公司", "乙公司", "丙公司"]
    assert all(b["is_winner"] is False and b["stage"] == "candidate" for b in brs_c)
    assert "lots.bid_results.candidate_ranks" in applied_c

    # 4. Award notice MUST NOT append extra is_winner=True rows when match_tb is None
    composed_awd = {
        "notice_type": "award",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{"id": "bdr_w1", "stage": "award", "is_winner": True, "bidder": c_ctx.org(sp_a, method="rule")}],
        }],
    }
    full_awd = {
        "notice_type": "award",
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"id": "bdr_w1m", "stage": "award", "is_winner": True, "bidder": c_ctx.org(sp_a, method="model")},
                {"id": "bdr_w2m", "stage": "award", "is_winner": True, "bidder": c_ctx.org(sp_b, method="model")},
            ],
        }],
    }
    cleaner._apply_full_notice_overlay(composed_awd, full_awd)
    assert [b["bidder"]["name_raw"] for b in composed_awd["lots"][0]["bid_results"]] == ["甲公司"]


def test_w3e_deficit_first_selection_and_workers_cap(pg_factory, tmp_path):
    from datetime import datetime, timezone
    from miaoqia.evidence.application import overlay_composer
    from miaoqia.evidence.application.pipeline import Artifact, Pipeline
    from miaoqia.evidence.extensions import packs as evd_packs
    from miaoqia.kernel import db, ids, reqctx
    from miaoqia.kernel.objectstore import FilesystemObjectStore

    evd_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    evd_db = db.Database(evd_dsns["owner"])
    store = FilesystemObjectStore(tmp_path / "obj_w3e_deficit")
    pipeline = Pipeline(store, evd_packs.load(PACKS))

    # Older snapshot missing buyer/category/location (P1 deficit)
    p1_html = "<html><body><h1>关于某设备采购项目的通知</h1><p>详细内容请见附件</p></body></html>".encode("utf-8")
    snap_p1 = _ingest(
        evd_db,
        pipeline,
        Artifact(
            source_id="zhejiang-government-procurement",
            source_key="w3e-p1-deficit",
            media_type="text/html",
            raw=p1_html,
            rights_tags=("public:zhejiang-government-procurement",),
            observed_at=datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc),
            source_url="https://example.gov.cn/w3e-p1",
        ),
    )
    # Newer snapshot with complete buyer, category, and location (P2)
    p2_html = (
        "<html><body>"
        "<h1>杭州市第一人民医院监护仪采购公开招标公告</h1>"
        "<p>采购人：杭州市第一人民医院</p>"
        "<p>预算金额：120万元</p>"
        "<p>地点：浙江省杭州市上城区</p>"
        "</body></html>"
    ).encode("utf-8")
    snap_p2 = _ingest(
        evd_db,
        pipeline,
        Artifact(
            source_id="zhejiang-government-procurement",
            source_key="w3e-p2-complete",
            media_type="text/html",
            raw=p2_html,
            rights_tags=("public:zhejiang-government-procurement",),
            observed_at=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
            source_url="https://example.gov.cn/w3e-p2",
        ),
    )
    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        # Insert newer rule revisions (evd_extraction_revisions is append-only / immutable).
        r1 = conn.execute(
            text("""
                INSERT INTO public.evd_extraction_revisions (
                    id, snapshot_id, extractor, pack_id, pack_version,
                    facts, quality_status, warnings, created_at
                )
                VALUES (
                    :new_id, :sid, 'proc.rule-test@1.0.0', 'INF-PROC', '0.1.0',
                    '[{"notice_type":"tender","title":{"value":"通知"},"location":{},"buyer":{},"subject_categories":[]}]'::jsonb,
                    'ok', '[]'::jsonb, now() + interval '1 second'
                )
            """),
            {"new_id": ids.new("exr"), "sid": snap_p1.snapshot_ref},
        )
        r2 = conn.execute(
            text("""
                INSERT INTO public.evd_extraction_revisions (
                    id, snapshot_id, extractor, pack_id, pack_version,
                    facts, quality_status, warnings, created_at
                )
                VALUES (
                    :new_id, :sid, 'proc.rule-test@1.0.0', 'INF-PROC', '0.1.0',
                    '[{"notice_type":"award","title":{"value":"杭州市第一人民医院监护仪采购中标公告"},"location":{"code":"330100"},"buyer":{"name_raw":"杭州市第一人民医院"},"award_amount":{"value":"1000000"},"subject_categories":[{"category":{"code":"medical_equipment"}}],"lots":[{"lot_key":"1","winners":[{"bidder":{"name_raw":"甲公司"}}]}]}]'::jsonb,
                    'ok', '[]'::jsonb, now() + interval '1 second'
                )
            """),
            {"new_id": ids.new("exr"), "sid": snap_p2.snapshot_ref},
        )
        assert r1.rowcount == 1 and r2.rowcount == 1

    class _NoopProposer:
        model = "gpt-6.1-terra-test"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort=None):
            return None, {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}, 1, "skip"

    # With max_snapshots=1 and dry_run=True, verify workers=24 is accepted and P1 deficit is selected before newer P2.
    seen_sids: list[str] = []
    orig_load = overlay_composer._load_snapshot_evidence_records

    def _spy(conn, sid):
        seen_sids.append(sid)
        return orig_load(conn, sid)

    overlay_composer._load_snapshot_evidence_records = _spy
    try:
        overlay_composer.run_micro_arbitration_v3(
            evd_db,
            store,
            PACKS,
            _NoopProposer(),
            snapshot_ids=[],
            max_snapshots=1,
            dry_run=True,
            workers=24,
        )
    finally:
        overlay_composer._load_snapshot_evidence_records = orig_load

    assert seen_sids == [snap_p1.snapshot_ref], f"expected P1 deficit first, got {seen_sids} (p2={snap_p2.snapshot_ref})"


def test_w3e2_tender_and_amendment_deficits_prioritized_as_p1(pg_factory, tmp_path):
    from datetime import datetime, timezone
    from miaoqia.evidence.application import overlay_composer
    from miaoqia.evidence.application.pipeline import Artifact, Pipeline
    from miaoqia.evidence.extensions import packs as evd_packs
    from miaoqia.kernel import db, ids, reqctx
    from miaoqia.kernel.objectstore import FilesystemObjectStore

    evd_dsns = pg_factory()
    db.migrate(evd_dsns["owner"], EVD_MIGRATIONS)
    evd_db = db.Database(evd_dsns["owner"])
    store = FilesystemObjectStore(tmp_path / "obj_w3e2_deficit")
    pipeline = Pipeline(store, evd_packs.load(PACKS))

    html = "<html><body><h1>测试公告</h1></body></html>".encode("utf-8")
    snap_complete = _ingest(
        evd_db, pipeline,
        Artifact(
            source_id="zhejiang-government-procurement", source_key="w3e2-complete",
            media_type="text/html", raw=html, rights_tags=("public:zhejiang-government-procurement",),
            observed_at=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc), source_url="https://example.gov.cn/c",
        ),
    )
    snap_amend = _ingest(
        evd_db, pipeline,
        Artifact(
            source_id="zhejiang-government-procurement", source_key="w3e2-amend",
            media_type="text/html", raw=html, rights_tags=("public:zhejiang-government-procurement",),
            observed_at=datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc), source_url="https://example.gov.cn/a",
        ),
    )
    snap_tender = _ingest(
        evd_db, pipeline,
        Artifact(
            source_id="zhejiang-government-procurement", source_key="w3e2-tender",
            media_type="text/html", raw=html, rights_tags=("public:zhejiang-government-procurement",),
            observed_at=datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc), source_url="https://example.gov.cn/t",
        ),
    )
    with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
        for sid, facts_json in (
            (
                snap_complete.snapshot_ref,
                '[{"notice_type":"award","title":{"value":"完整中标"},"location":{"code":"330100"},"buyer":{"name_raw":"采购人"},"award_amount":{"value":"100000"},"subject_categories":[{"category":{"code":"medical_equipment"}}],"lots":[{"lot_key":"1","winners":[{"bidder":{"name_raw":"甲公司"}}]}]}]',
            ),
            (
                snap_amend.snapshot_ref,
                '[{"notice_type":"amendment","title":{"value":"更正公告"},"location":{"code":"330100"},"buyer":{"name_raw":"采购人"},"subject_categories":[{"category":{"code":"medical_equipment"}}],"amendment":{"changes":[]}}]',
            ),
            (
                snap_tender.snapshot_ref,
                '[{"notice_type":"tender","title":{"value":"招标公告"},"location":{"code":"330100"},"buyer":{"name_raw":"采购人"},"subject_categories":[{"category":{"code":"medical_equipment"}}],"lots":[{"lot_key":"1","deadlines":[]}]}]',
            ),
        ):
            conn.execute(
                text("""
                    INSERT INTO public.evd_extraction_revisions (
                        id, snapshot_id, extractor, pack_id, pack_version,
                        facts, quality_status, warnings, created_at
                    ) VALUES (
                        :new_id, :sid, 'proc.rule-w3e2@1.0.0', 'INF-PROC', '0.1.0',
                        CAST(:facts AS jsonb), 'ok', '[]'::jsonb, now() + interval '1 second'
                    )
                """),
                {"new_id": ids.new("exr"), "sid": sid, "facts": facts_json},
            )

    class _NoopProposer:
        model = "gpt-6.1-terra-test"

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort=None):
            return None, {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}, 1, "skip"

    seen: list[str] = []
    orig_load = overlay_composer._load_snapshot_evidence_records
    overlay_composer._load_snapshot_evidence_records = lambda conn, sid: (seen.append(sid) or orig_load(conn, sid))
    try:
        overlay_composer.run_micro_arbitration_v3(
            evd_db, store, PACKS, _NoopProposer(), snapshot_ids=[], max_snapshots=2, dry_run=True, workers=1,
        )
    finally:
        overlay_composer._load_snapshot_evidence_records = orig_load

    assert set(seen) == {snap_amend.snapshot_ref, snap_tender.snapshot_ref}, f"expected both P1 deficits before complete award, got {seen}"
