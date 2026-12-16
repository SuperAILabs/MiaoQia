"""Milestone C2 regression suite (M1.5): prompt block selector, selective skip, preview/replay/retract & CLI."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from opentelemetry import context as otel_context
from sqlalchemy import text

from miaoqia.evidence import MIGRATIONS
from miaoqia.evidence.application.cleaning import (
    DEFAULT_CLEANER_VERSION,
    clean_snapshots_with_llm,
    preview_snapshot,
    replay_snapshot,
    retract_snapshot,
)
from miaoqia.evidence.application.live import root_traceparent
from miaoqia.evidence.application.pipeline import Artifact, Pipeline
from miaoqia.evidence.extensions import packs
from miaoqia.evidence.infrastructure.llm_proposer import ProposalOutcome, select_prompt_blocks
from miaoqia.kernel import db, reqctx, tracing
from miaoqia.kernel.objectstore import FilesystemObjectStore
from miaoqia.sdk import Document

REPO = Path(__file__).resolve().parents[4]
PACKS = REPO / "packs"


@pytest.fixture
def m15_env(pg_factory, tmp_path):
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


def test_select_prompt_blocks_preserves_headers_units_headings_totals_and_footer():
    filler = "本项目按照公开公平公正原则组织实施采购活动，请各潜在供应商按规定时间提交响应材料。" * 4
    rows = [
        [{"text": "包号"}, {"text": "中标供应商名称"}, {"text": "单价"}, {"text": "核心产品"}],
        [{"text": "标段(1-15)"}, {"text": "单位全称"}, {"text": "(万元)"}, {"text": "主要设备"}],
    ]
    for i in range(1, 16):
        rows.append([{"text": f"第{i:02d}包"}, {"text": f"医疗科技公司{i}"}, {"text": str(100 + i)}, {"text": f"检验分析仪{i}"}])
    rows.append([{"text": "合计"}, {"text": "15家供应商"}, {"text": "1620万元"}, {"text": "全套检验设备"}])

    blocks = [{"index": 0, "kind": "heading", "text": "某市人民医院医学检验设备中标结果公告"}]
    for idx in range(1, 6):
        blocks.append({"index": idx, "kind": "paragraph", "text": f"第{idx}段说明：{filler}"})
    blocks.append({"index": 6, "kind": "heading", "text": "第一标段 检验设备中标明细表"})
    blocks.append({"index": 7, "kind": "table", "rows": rows})
    for idx in range(8, 12):
        blocks.append({"index": idx, "kind": "paragraph", "text": f"补充条款{idx}：{filler}"})
    blocks.append({"index": 12, "kind": "paragraph", "text": "采购人：某市人民医院 联系方式：0551-88886666"})

    doc = Document({"doc_id": "doc_tbl", "snapshot_ref": "snp_" + "t" * 26, "blocks": blocks})
    rendered, meta = select_prompt_blocks(doc, max_chars=950, focus_keywords=("中标", "检验设备"))

    assert meta["truncated"] is True
    assert "[...table rows omitted...]" in rendered
    assert "包号 | 中标供应商名称 | 单价 | 核心产品" in rendered
    assert "标段(1-15) | 单位全称 | (万元) | 主要设备" in rendered
    assert "合计 | 15家供应商 | 1620万元 | 全套检验设备" in rendered
    assert "第一标段 检验设备中标明细表" in rendered
    assert "采购人：某市人民医院 联系方式：0551-88886666" in rendered
    assert len(rendered) <= 950


def test_clean_selective_skips_zero_tokens_and_passes_focus_keywords(m15_env):
    database, store, pipeline, _dsns = m15_env
    now = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)

    # 1. Scanned empty text snapshot -> claimed (no rev), must be skipped by --selective with 0 LLM calls.
    scanned = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:m15-scanned",
            media_type="text/html",
            raw=b"<html><body></body></html>",
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/m15/scanned",
        ),
    )

    # 2. Attachment-pending award notice -> missing buyer/budget so claimed, skipped by --selective.
    att_pending = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:m15-att-pending",
            media_type="text/html",
            raw="<html><body><h1>某单位仪器采购中标结果公告</h1><p>具体中标结果及供应商名单详见PDF附件。</p></body></html>".encode(
                "utf-8"
            ),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/m15/att",
        ),
    )

    # 3. Rule-invariant failed (disclosed cues in text, no rule revision) -> must invoke proposer with focus_keywords.
    disclosed = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:m15-disclosed",
            media_type="text/html",
            raw=(
                "<html><body>"
                "<h1>2026年检验中心采购说明通知</h1>"
                "<p>发包方：某市检验中心。项目预算：120万元。开标时间：2026年12月30日。</p>"
                "</body></html>"
            ).encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/m15/disclosed",
        ),
    )

    invocations: list[tuple[str, tuple[str, ...]]] = []

    class SpyProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document, *, focus_keywords=()) -> ProposalOutcome:
            invocations.append((doc.snapshot_ref, tuple(focus_keywords)))
            heading = doc.blocks[0]["text"]
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "title_quote": heading,
                    "buyer_quote": "某市检验中心",
                    "budget_quote": "120万元",
                    "subject_categories": [{"code": "medical_equipment", "evidence_quote": "检验中心"}],
                },
                status="ok",
                model=self.model,
                prompt_tokens=320,
                completion_tokens=90,
                latency_ms=10,
            )

    summary = clean_snapshots_with_llm(
        database,
        store,
        PACKS,
        SpyProposer(),
        limit=10,
        workers=1,
        selective=True,
    )
    assert summary.skipped >= 2
    assert summary.cleaned == 1
    assert summary.prompt_tokens == 320
    assert summary.completion_tokens == 90
    assert [sid for sid, _kws in invocations] == [disclosed.snapshot_ref]
    assert any(kw in invocations[0][1] for kw in ("采购人", "发包方", "预算"))

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        scan_row = conn.execute(
            text("SELECT status, prompt_tokens, error, verification_stats FROM evd_cleaning_runs WHERE snapshot_id = :s"),
            {"s": scanned.snapshot_ref},
        ).one()
        assert scan_row[0] == "skipped" and scan_row[1] == 0
        assert "selective_skip:scanned_no_text" in scan_row[2]
        assert scan_row[3]["gap_diagnosis"]["diagnosis"] == "scanned_no_text"

        att_row = conn.execute(
            text("SELECT status, prompt_tokens, error FROM evd_cleaning_runs WHERE snapshot_id = :s"),
            {"s": att_pending.snapshot_ref},
        ).one()
        assert att_row[0] == "skipped" and att_row[1] == 0
        assert "selective_skip:attachment_pending" in att_row[2]

        clean_row = conn.execute(
            text("SELECT status, verification_stats FROM evd_cleaning_runs WHERE snapshot_id = :s"),
            {"s": disclosed.snapshot_ref},
        ).one()
        assert clean_row[0] == "cleaned"
        assert clean_row[1]["gap_diagnosis"]["diagnosis"] == "rule_invariant_failed"


def test_preview_replay_retract_end_to_end_and_cli(m15_env):
    database, store, pipeline, dsns = m15_env
    now = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
    html = """<html><body>
      <h1>合肥市某医院医疗器械采购公开招标公告</h1>
      <p>招标人：合肥市某医院</p>
      <p>预算金额：500万元</p>
      <p>采购范围：全院医学影像设备及监护仪系统采购</p>
      <p>投标截止时间：2026年12月28日09时30分</p>
      <p>投标人资格要求：具有独立承担民事责任的能力，并取得医疗器械经营许可证。</p>
    </body></html>""".encode("utf-8")
    ing = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:m15-preview-replay",
            media_type="text/html",
            raw=html,
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/m15/preview-replay",
        ),
    )
    sid = ing.snapshot_ref

    # 1. preview_snapshot must be strictly read-only.
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        rev_before = conn.execute(text("SELECT count(*) FROM evd_extraction_revisions WHERE snapshot_id = :s"), {"s": sid}).scalar_one()
        outbox_before = conn.execute(text("SELECT count(*) FROM kernel_outbox")).scalar_one()

    prev = preview_snapshot(database, store, PACKS, snapshot_id=sid)
    assert prev["snapshot_id"] == sid
    assert prev["prompt_selection"]["selected_blocks"] >= 1
    assert isinstance(prev["reextract_preview"], list) and len(prev["reextract_preview"]) >= 1
    assert prev["gap_diagnosis"]["diagnosis"] in {"complete", "rule_invariant_failed", "field_undisclosed"}

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        rev_after = conn.execute(text("SELECT count(*) FROM evd_extraction_revisions WHERE snapshot_id = :s"), {"s": sid}).scalar_one()
        outbox_after = conn.execute(text("SELECT count(*) FROM kernel_outbox")).scalar_one()
    assert rev_after == rev_before and outbox_after == outbox_before

    # 2. Clean once on DEFAULT_CLEANER_VERSION, then retract -> handles existing cleaner_version cleanly & is idempotent.
    class _CleanProposer:
        model = "gpt-6.1-terra"

        def propose_with_usage(self, doc: Document, *, focus_keywords=()) -> ProposalOutcome:
            return ProposalOutcome(
                candidate={
                    "is_procurement_notice": True,
                    "notice_type": "tender",
                    "trading_system": "government_procurement",
                    "title_quote": doc.blocks[0]["text"],
                    "procurement_category": "goods",
                    "subject_categories": [{"code": "medical_equipment", "evidence_quote": "医疗器械采购"}],
                    "lots": [{
                        "lot_key": "1",
                        "conditions": {"scope_quote": "全院医学影像设备及监护仪系统采购"},
                        "deadlines": [],
                        "items": [],
                        "bid_results": [],
                    }],
                },
                status="ok",
                model=self.model,
                prompt_tokens=200,
                completion_tokens=60,
            )

    res_clean = clean_snapshots_with_llm(
        database, store, PACKS, _CleanProposer(), snapshot_ids=[sid], limit=1, workers=1,
    )
    assert res_clean.cleaned == 1

    ret1 = retract_snapshot(database, snapshot_id=sid, packs_dir=PACKS, reason_code="manual_bad_source")
    assert ret1["retracted"] is True and ret1["outbox_event_emitted"] is True
    ret2 = retract_snapshot(database, snapshot_id=sid, packs_dir=PACKS, reason_code="manual_bad_source")
    assert ret2["retracted"] is True and ret2["outbox_event_emitted"] is False

    # 3. replay_snapshot with force_replay=True revives rule revision AND runs LLM on +replay version.
    rep = replay_snapshot(
        database,
        store,
        PACKS,
        snapshot_id=sid,
        proposer=_CleanProposer(),
        with_llm=True,
        force_replay=True,
        cleaner_version=DEFAULT_CLEANER_VERSION,
    )
    assert rep["forced_rule_revision_id"] is not None
    assert rep["llm_cleaning"]["cleaned"] == 1

    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        retracted_ev = conn.execute(
            text("SELECT envelope FROM kernel_outbox WHERE envelope->>'type' = 'evidence.extraction.retracted.v1'"),
        ).all()
        assert len(retracted_ev) == 1
        assert retracted_ev[0][0]["data"]["reason_code"] == "manual_bad_source"

    # 4. CLI subprocess verification for --preview, --replay, and --retract.
    env = dict(os.environ)
    env["MIAOQIA_EVIDENCE_DB_DSN"] = dsns["owner"]
    env["MIAOQIA_EVIDENCE_OBJECT_STORE_DIR"] = str(store.root)
    env["MIAOQIA_PACKS_DIR"] = str(PACKS)

    p_prev = subprocess.run(
        ["mq-evidence-clean", "--preview", sid, "--packs", str(PACKS)],
        env=env, check=True, capture_output=True, text=True,
    )
    assert json.loads(p_prev.stdout)["snapshot_id"] == sid

    p_ret = subprocess.run(
        ["mq-evidence-clean", "--retract", sid, "--reason", "cli_manual", "--packs", str(PACKS)],
        env=env, check=True, capture_output=True, text=True,
    )
    assert json.loads(p_ret.stdout)["retracted"] is True

    p_rep = subprocess.run(
        ["mq-evidence-clean", "--replay", sid, "--force-replay", "--packs", str(PACKS)],
        env=env, check=True, capture_output=True, text=True,
    )
    assert json.loads(p_rep.stdout)["forced_rule_revision_id"] is not None

    scanned_cli = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:m15-cli-selective-scanned",
            media_type="text/html",
            raw=b"<html><body></body></html>",
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/m15/cli-scanned",
        ),
    )
    sel_env = dict(env)
    sel_env["MIAOQIA_LLM_CLEAN_ENABLED"] = "1"
    sel_env["MIAOQIA_LLM_CLEAN_BASE_URL"] = "http://127.0.0.1:1/v1"
    sel_env["MIAOQIA_LLM_CLEAN_API_KEY"] = "test-key"
    sel_env["MIAOQIA_LLM_CLEAN_MODEL"] = "gpt-6.1-terra"
    p_sel = subprocess.run(
        ["mq-evidence-clean", "--clean-llm", "--selective", "--snapshot-ids", scanned_cli.snapshot_ref, "--packs", str(PACKS)],
        env=sel_env, check=True, capture_output=True, text=True,
    )
    sel_out = json.loads(p_sel.stdout)
    assert sel_out["skipped"] == 1 and sel_out["cleaned"] == 0 and sel_out["errors"] == 0

    # P1-3: --selective waste-only skips ONLY scanned_no_text & attachment_pending, keeping complete notices needing brief/keywords.
    complete_cli = _ingest(
        database,
        pipeline,
        Artifact(
            source_id="ccgp-central",
            source_key="notice:m15-cli-waste-only-complete",
            media_type="text/html",
            raw="""<html><body>
              <h1>某医院全自动生化分析仪采购中标公告</h1>
              <p>采购人：某县人民医院</p>
              <p>中标供应商：江苏某医疗设备有限公司</p>
              <p>中标金额：120万元</p>
            </body></html>""".encode("utf-8"),
            rights_tags=("public-official-review",),
            observed_at=now,
            source_url="https://example.gov.cn/m15/cli-waste-complete",
        ),
    )
    res_waste = clean_snapshots_with_llm(
        database,
        store,
        PACKS,
        _CleanProposer(),
        snapshot_ids=[complete_cli.snapshot_ref],
        limit=1,
        workers=1,
        cleaner_version="proc.llm-cleaner@0.9.8",
        selective="waste-only",
    )
    assert res_waste.cleaned == 1 and res_waste.skipped == 0

    # P0-3: Every provenance extractor and revision extractor from replay_snapshot(--force-replay) satisfies Notice semver contract.
    import re
    from miaoqia.contracts import models

    strict_semver_re = re.compile(r"^[a-z0-9_.-]+@[0-9]+\.[0-9]+\.[0-9]+$")
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        revs = conn.execute(
            text("SELECT extractor, facts FROM evd_extraction_revisions WHERE snapshot_id = :s"),
            {"s": sid},
        ).all()
        assert revs
        for rev_ext, rev_facts in revs:
            base_ext = rev_ext.split("+retract.", 1)[0]
            if "+retract." not in rev_ext:
                assert strict_semver_re.fullmatch(rev_ext), rev_ext
            else:
                assert strict_semver_re.fullmatch(base_ext), rev_ext
            for fobj in rev_facts or ():
                stack = [fobj]
                while stack:
                    cur = stack.pop()
                    if isinstance(cur, dict):
                        if "extractor" in cur and cur["extractor"] is not None:
                            assert strict_semver_re.fullmatch(cur["extractor"]), cur["extractor"]
                        stack.extend(cur.values())
                    elif isinstance(cur, list):
                        stack.extend(cur)
        # Latest forced rule revision must validate as a canonical Notice contract when hydrated.
        latest_rev_ext, latest_facts = conn.execute(
            text("SELECT extractor, facts FROM evd_extraction_revisions WHERE id = :id"),
            {"id": rep["forced_rule_revision_id"]},
        ).one()
        assert strict_semver_re.fullmatch(latest_rev_ext)
        full_notice = {
            **latest_facts[0],
            "id": "ntc_" + "1" * 26,
            "schema_version": "1.10.10",
            "version": 1,
            "info_domain": "INF-PROC",
            "snapshot_ref": sid,
            "revision_ref": rep["forced_rule_revision_id"],
            "rights_tags": ["public-official-review"],
            "classification": "public",
            "observed_at": "2026-12-15T09:00:00Z",
            "recorded_at": "2026-12-15T09:01:00Z",
        }
        models.Notice.model_validate(full_notice)
