"""Milestone C2 (M1.4b) real-PG end-to-end tests: explicit non-procurement / manual fact retraction."""
from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
import json
from pathlib import Path
import types


from alembic import command
from alembic.config import Config
import psycopg
from sqlalchemy import text

from miaoqia import domain_intelligence
from miaoqia.domain_intelligence import MIGRATIONS as DOM_MIGRATIONS
from miaoqia.domain_intelligence.api import Basis
from miaoqia.domain_intelligence.application import search_snapshot
from miaoqia.evidence.application.cleaning import DEFAULT_CLEANER_VERSION, retract_snapshot
from miaoqia.evidence.application.pipeline import Artifact
from miaoqia.kernel import db, reqctx

from test_facts import _events, plane  # noqa: F401
from test_search_projection import _mutations, export  # noqa: F401

PACKS_DIR = Path(__file__).resolve().parents[4] / "packs"


def test_migration_0016_and_end_to_end_retraction_lifecycle(plane, export, pg_factory):
    # 1. Verify 0016 upgrade -> downgrade (0015) -> upgrade (head) on dom_fact_retractions.
    pg = pg_factory()
    db.migrate(pg["owner"], DOM_MIGRATIONS)
    cfg = Config()
    cfg.set_main_option("script_location", str(DOM_MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", pg["owner"])
    command.downgrade(cfg, "0015")
    with psycopg.connect(pg["owner"]) as conn:
        assert conn.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='dom_fact_retractions')"
        ).fetchone()[0] is False
    command.upgrade(cfg, "head")
    with psycopg.connect(pg["owner"]) as conn:
        assert conn.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='dom_fact_retractions')"
        ).fetchone()[0] is True

    evd_db, dom_db, pipeline, materializer, _ = plane
    proj_handler, _, _ = export
    obs = datetime(2026, 12, 15, 7, 0, tzinfo=timezone.utc)
    art = Artifact(
        source_id="official-qzygjy",
        source_key="notice:m14b-retract-1",
        media_type="text/html",
        raw="""<html><body>
          <h1>某医院信息化平台建设中标结果公告</h1>
          <p>采购人：某市第一人民医院</p>
          <p>中标供应商：甲科技有限公司</p>
          <p>中标金额：1800000元</p>
        </body></html>""".encode("utf-8"),
        rights_tags=("public:official-qzygjy",),
        observed_at=obs,
        source_url="https://example.gov.cn/m14b-retract",
    )
    with reqctx.use(reqctx.service("test")), evd_db.tx() as conn:
        ing = pipeline.ingest(conn, art)
    rev1 = materializer.extractions.revision(ing.revisions[0])
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        pub = materializer.materialize(conn, rev1)
    assert len(pub) == 1
    fid = pub[0]["id"]

    # Export to OpenSearch projection while active (`withdrawn=False`) and confirm snapshot includes fid.
    ev_up = next(e for e in reversed(_events(dom_db, "domain.fact.upserted.v1")) if e["subject"] == fid)
    mut_live = _mutations(proj_handler, ev_up)
    assert any(m["ref"]["id"] == fid and m["withdrawn"] is False for m in mut_live)
    snap_before = search_snapshot.capture(dom_db)
    assert any(item["id"] == fid for page in snap_before["pages"] for item in page)

    # 2. Explicitly retract snapshot in evidence -> produces suspect empty revision + EXTRACTION_RETRACTED outbox event!
    ret_info = retract_snapshot(
        evd_db,
        snapshot_id=ing.snapshot_ref,
        packs_dir=PACKS_DIR,
        reason_code="non_procurement",
        cleaner_version=DEFAULT_CLEANER_VERSION,
    )
    assert ret_info["retracted"] is True and ret_info["outbox_event_emitted"] is True
    ret_events = _events(evd_db, "evidence.extraction.retracted.v1")
    assert len(ret_events) == 1

    # 3. Consume evidence.extraction.retracted.v1 in domain-intelligence Materializer -> retracts current read,
    #    clears derived tables, excludes snapshot, emits domain.fact.retracted.v1 -> search_projection withdraws!
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        materializer.on_extraction_retracted(conn, ret_events[-1])

    class _StubProv:
        def resolve(self, closure, *, deadline=None):
            return [types.SimpleNamespace(dto=lambda: {"source_id": "official-qzygjy", "tags": ["public:official-qzygjy"]})]

    q = domain_intelligence.queries(dom_db, provenance=_StubProv(), allowed=lambda *_: True)
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        assert q.get_fact(fid, Basis("current")) is None
        # Fixed historical version remains inspectable in immutable ledger
        assert q.get_fact(fid, Basis("current"), version=1) is not None
        assert len(q.query_facts("INF-PROC", "tendering.notice", Basis("current")).items) == 0

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        assert conn.execute(text("SELECT count(*) FROM dom_fact_retractions WHERE fact_id = :f"), {"f": fid}).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM dom_proc_notices_current WHERE fact_id = :f"), {"f": fid}).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM dom_award_lines WHERE fact_id = :f"), {"f": fid}).scalar_one() == 0

    snap_after = search_snapshot.capture(dom_db)
    assert not any(item["id"] == fid for page in snap_after["pages"] for item in page)

    ev_ret = next(e for e in reversed(_events(dom_db, "domain.fact.retracted.v1")) if e["subject"] == fid)
    assert ev_ret["data"]["fact_id"] == fid and ev_ret["data"]["reason_code"] == "non_procurement"
    mut_withdrawn = _mutations(proj_handler, ev_ret)
    notice_mut = next(m for m in mut_withdrawn if m["ref"]["id"] == fid)
    assert notice_mut["withdrawn"] is True
    assert notice_mut["revision"] > 1

    # 4. Subsequent re-materialization with a new valid core version un-retracts cleanly!
    f2 = dict(rev1.facts[0])
    f2["title"] = {**f2["title"], "value": f2["title"]["value"] + "（复核恢复）"}
    rev2 = dataclasses.replace(rev1, id=ret_info["revision_id"][:4] + "R" * 26, facts=(f2,))
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        pub2 = materializer.materialize(conn, rev2)
    assert len(pub2) == 1 and pub2[0]["version"] == 2
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        assert q.get_fact(fid, Basis("current")) is not None
    ev_revive = next(e for e in reversed(_events(dom_db, "domain.fact.upserted.v1")) if e["subject"] == fid)
    mut_revived = _mutations(proj_handler, ev_revive)
    assert any(m["ref"]["id"] == fid and m["withdrawn"] is False for m in mut_revived)


def _deliver_new_evidence_events(plane, *, revised_from: int = 0, retracted_from: int = 0) -> tuple[int, int]:
    evd_db, dom_db, _, materializer, _ = plane
    revised = _events(evd_db, "evidence.extraction.revised.v1")
    retracted = _events(evd_db, "evidence.extraction.retracted.v1")
    svc = reqctx.service("domain-intelligence")
    for env in revised[revised_from:]:
        with reqctx.use(svc), dom_db.tx() as conn:
            materializer.on_extraction_revised(conn, env)
    for env in retracted[retracted_from:]:
        with reqctx.use(svc), dom_db.tx() as conn:
            materializer.on_extraction_retracted(conn, env)
    return len(revised), len(retracted)


def _ingest_corpus_sample(plane, sample_name: str, *, source_id: str, url: str) -> str:
    from miaoqia.evidence.replay import corpus_artifact

    evd_db, _, pipeline, _, _ = plane
    art = corpus_artifact(PACKS_DIR / f"information_domains/procurement/corpus/{sample_name}")
    art = dataclasses.replace(
        art,
        source_id=source_id,
        source_key=url,
        source_url=url,
        rights_tags=[f"public:{source_id}"],
    )
    with reqctx.use(reqctx.service("search-projection-test")), evd_db.tx() as conn:
        res = pipeline.ingest(conn, art)
    return res.snapshot_ref


def _snapshot_ids(dom_db) -> set[str]:
    snap = search_snapshot.capture(dom_db)
    return {item["id"] for page in snap["pages"] for item in page}


class _PublicStubProv:
    def __init__(self, source_id: str) -> None:
        self.source_id = source_id

    def resolve(self, closure, *, deadline=None):
        return [types.SimpleNamespace(dto=lambda: {"source_id": self.source_id, "tags": [f"public:{self.source_id}"]})]


def test_singleton_project_retracted_and_revived_unchanged_end_to_end(plane, export):
    from miaoqia.evidence.application.cleaning import replay_snapshot

    evd_db, dom_db, pipeline, _, _ = plane
    proj_handler, _, _ = export
    source_id = "official-qzygjy"
    snap_id = _ingest_corpus_sample(
        plane,
        "official-building-tender-20261026",
        source_id=source_id,
        url="https://example.invalid/retract/singleton-1",
    )
    rev_idx, ret_idx = _deliver_new_evidence_events(plane)

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        ntc_id = conn.execute(
            text("SELECT id FROM dom_facts WHERE object_type = 'tendering.notice'")
        ).scalar_one()
        pp_id = conn.execute(
            text("SELECT id FROM dom_facts WHERE object_type = 'tendering.procurement_project'")
        ).scalar_one()
        conn.execute(
            text("""
                INSERT INTO public.dom_project_approval_codes (project_id, approval_code)
                VALUES (:pid, '2501-330100-04-01-998877')
                ON CONFLICT (project_id) DO NOTHING
            """),
            {"pid": pp_id},
        )

    reader = domain_intelligence.queries(dom_db, provenance=_PublicStubProv(source_id), allowed=lambda *_: True)
    obj_ctx = dataclasses.replace(reqctx.service("test"), purpose="object_page")
    with reqctx.use(obj_ctx):
        assert reader.get_fact(ntc_id, Basis("current")) is not None
        assert reader.get_fact(pp_id, Basis("current")) is not None
    assert {ntc_id, pp_id} <= _snapshot_ids(dom_db)
    pp_up_ev = next(e for e in reversed(_events(dom_db, "domain.fact.upserted.v1")) if e["subject"] == pp_id)
    pp_live = _mutations(proj_handler, pp_up_ev)
    assert len(pp_live) == 1 and pp_live[0]["withdrawn"] is False and pp_live[0]["ref"]["id"] == pp_id

    ret_out = retract_snapshot(
        evd_db,
        snapshot_id=snap_id,
        packs_dir=PACKS_DIR,
        reason_code="non_procurement_directory",
    )
    assert ret_out["retracted"] is True
    rev_idx, ret_idx = _deliver_new_evidence_events(plane, revised_from=rev_idx, retracted_from=ret_idx)

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        assert conn.execute(
            text("SELECT count(*) FROM dom_fact_retractions WHERE fact_id = ANY(:ids)"),
            {"ids": [ntc_id, pp_id]},
        ).scalar_one() == 2
        assert conn.execute(
            text("SELECT count(*) FROM public.dom_project_approval_codes WHERE project_id = :pid"),
            {"pid": pp_id},
        ).scalar_one() == 0

    ret_events = _events(dom_db, "domain.fact.retracted.v1")
    pp_ret_events = [e for e in ret_events if e["data"]["fact_id"] == pp_id]
    assert len(pp_ret_events) == 1
    assert pp_ret_events[0]["data"]["object_type"] == "tendering.procurement_project"
    pp_muts = _mutations(proj_handler, pp_ret_events[0])
    assert len(pp_muts) == 1 and pp_muts[0]["withdrawn"] is True and pp_muts[0]["ref"]["id"] == pp_id

    with reqctx.use(obj_ctx):
        assert reader.get_fact(ntc_id, Basis("current")) is None
        assert reader.get_fact(pp_id, Basis("current")) is None
    snap_after_retract = _snapshot_ids(dom_db)
    assert ntc_id not in snap_after_retract and pp_id not in snap_after_retract

    # Revive exact same unchanged snapshot -> clears dom_fact_retractions & writes v2 for both notice and pp_.
    revive_out = replay_snapshot(
        evd_db,
        pipeline.store,
        PACKS_DIR,
        snapshot_id=snap_id,
        force_replay=True,
    )
    assert revive_out["forced_rule_revision_id"] is not None
    _deliver_new_evidence_events(plane, revised_from=rev_idx, retracted_from=ret_idx)

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        assert conn.execute(
            text("SELECT count(*) FROM dom_fact_retractions WHERE fact_id = ANY(:ids)"),
            {"ids": [ntc_id, pp_id]},
        ).scalar_one() == 0
    with reqctx.use(obj_ctx):
        revived_ntc = reader.get_fact(ntc_id, Basis("current"))
        revived_pp = reader.get_fact(pp_id, Basis("current"))
        assert revived_ntc is not None and revived_ntc.fact["version"] == 2
        assert revived_pp is not None and revived_pp.fact["version"] == 2
    assert {ntc_id, pp_id} <= _snapshot_ids(dom_db)


def test_multi_notice_project_retraction_convergence_and_revival(plane):
    from miaoqia.evidence.application.cleaning import replay_snapshot

    evd_db, dom_db, pipeline, _, _ = plane
    source_id = "official-qzygjy"
    _ingest_corpus_sample(
        plane,
        "official-building-tender-20261026",
        source_id=source_id,
        url="https://example.invalid/retract/multi-tender",
    )
    rev_idx, ret_idx = _deliver_new_evidence_events(plane)
    snap_award = _ingest_corpus_sample(
        plane,
        "official-building-award-20261026",
        source_id=source_id,
        url="https://example.invalid/retract/multi-award",
    )
    rev_idx, ret_idx = _deliver_new_evidence_events(plane, revised_from=rev_idx, retracted_from=ret_idx)

    reader = domain_intelligence.queries(dom_db, provenance=_PublicStubProv(source_id), allowed=lambda *_: True)
    obj_ctx = dataclasses.replace(reqctx.service("test"), purpose="object_page")
    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        ntc_rows = conn.execute(
            text("""
                SELECT id, (v.content->>'notice_type') AS nt
                FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                WHERE f.object_type = 'tendering.notice'
            """)
        ).all()
        ntc_by_type = {r.nt: r.id for r in ntc_rows}
        ntc_tender = ntc_by_type["tender"]
        ntc_award = ntc_by_type["award"]
        pp_ids = conn.execute(
            text("SELECT id FROM dom_facts WHERE object_type = 'tendering.procurement_project'")
        ).scalars().all()
        assert len(pp_ids) == 1
        pp_id = pp_ids[0]

    with reqctx.use(obj_ctx):
        pp_before = reader.get_fact(pp_id, Basis("current")).fact
        assert pp_before["version"] == 2
        assert pp_before["stage"] == "awarded"
        assert set(pp_before["notice_ids"]) == {ntc_tender, ntc_award}
        assert len(pp_before["notice_refs"]) == 2

    retract_snapshot(
        evd_db,
        snapshot_id=snap_award,
        packs_dir=PACKS_DIR,
        reason_code="non_procurement_directory",
    )
    rev_idx, ret_idx = _deliver_new_evidence_events(plane, revised_from=rev_idx, retracted_from=ret_idx)

    with reqctx.use(obj_ctx):
        assert reader.get_fact(ntc_award, Basis("current")) is None
        pp_converged = reader.get_fact(pp_id, Basis("current"))
        assert pp_converged is not None
        assert pp_converged.fact["version"] == 3
        assert pp_converged.fact["stage"] == "announced"
        assert pp_converged.fact["notice_ids"] == [ntc_tender]
        assert pp_converged.fact["notice_refs"] == [{"id": ntc_tender, "version": 1}]

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        assert conn.execute(text("SELECT fact_id FROM dom_fact_retractions")).scalars().all() == [ntc_award]
        cur_row = conn.execute(
            text("SELECT project_id, project_stage, project_notice_count FROM dom_proc_notices_current WHERE fact_id = :id"),
            {"id": ntc_tender},
        ).one()
        assert cur_row.project_id == pp_id
        assert cur_row.project_stage == "announced"
        assert cur_row.project_notice_count == 1
    assert any(
        e["data"].get("project_id") == pp_id and e["data"].get("from") == "awarded" and e["data"].get("to") == "announced"
        for e in _events(dom_db, "tendering.project.stage_changed.v1")
    )

    # Revive retracted award notice -> writes v2 and rejoins pp_id (v4, stage="awarded").
    revive_out = replay_snapshot(
        evd_db,
        pipeline.store,
        PACKS_DIR,
        snapshot_id=snap_award,
        force_replay=True,
    )
    assert revive_out["forced_rule_revision_id"] is not None
    _deliver_new_evidence_events(plane, revised_from=rev_idx, retracted_from=ret_idx)

    with reqctx.use(obj_ctx):
        revived_award = reader.get_fact(ntc_award, Basis("current")).fact
        pp_revived = reader.get_fact(pp_id, Basis("current")).fact
        assert revived_award["version"] == 2
        assert pp_revived["version"] == 4
        assert pp_revived["stage"] == "awarded"
        assert set(pp_revived["notice_ids"]) == {ntc_tender, ntc_award}
        assert {"id": ntc_award, "version": 2} in pp_revived["notice_refs"]
    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        assert conn.execute(text("SELECT count(*) FROM dom_fact_retractions")).scalar_one() == 0


def test_retracting_cluster_rep_reactives_content_dup_and_award_lines(plane, export):
    evd_db, dom_db, _, _, _ = plane
    proj_handler, _, _ = export
    source_id = "official-qzygjy"
    _ingest_corpus_sample(
        plane,
        "official-building-award-20261026",
        source_id=source_id,
        url="https://example.invalid/retract/dup-1",
    )
    rev_idx, ret_idx = _deliver_new_evidence_events(plane)
    _ingest_corpus_sample(
        plane,
        "official-building-award-20261026",
        source_id=source_id,
        url="https://example.invalid/retract/dup-2",
    )
    rev_idx, ret_idx = _deliver_new_evidence_events(plane, revised_from=rev_idx, retracted_from=ret_idx)
    _ingest_corpus_sample(
        plane,
        "official-building-award-20261026",
        source_id=source_id,
        url="https://example.invalid/retract/dup-3",
    )
    rev_idx, ret_idx = _deliver_new_evidence_events(plane, revised_from=rev_idx, retracted_from=ret_idx)

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        key_rows = conn.execute(
            text("""
                SELECT fact_id, is_content_dup, content_dup_of
                FROM dom_notice_canonical_keys
                ORDER BY is_content_dup ASC, effective_pub_at ASC NULLS LAST, fact_id ASC
            """)
        ).all()
        assert len(key_rows) == 3
        rep_id = key_rows[0].fact_id
        dup_id = key_rows[1].fact_id
        dup3_id = key_rows[2].fact_id
        assert key_rows[0].is_content_dup is False
        assert key_rows[1].is_content_dup is True and key_rows[1].content_dup_of == rep_id
        assert key_rows[2].is_content_dup is True and key_rows[2].content_dup_of == rep_id
        assert conn.execute(
            text("SELECT bool_or(is_project_active) FROM dom_award_lines WHERE fact_id = :fid"),
            {"fid": dup_id},
        ).scalar_one() is False
        rep_snap = conn.execute(
            text("SELECT snapshot_ref FROM dom_fact_versions WHERE fact_id = :f AND version = 1"),
            {"f": rep_id},
        ).scalar_one()
        dup2_snap = conn.execute(
            text("SELECT snapshot_ref FROM dom_fact_versions WHERE fact_id = :f AND version = 1"),
            {"f": dup_id},
        ).scalar_one()

    up_before = len(_events(dom_db, "domain.fact.upserted.v1"))
    retract_snapshot(
        evd_db,
        snapshot_id=rep_snap,
        packs_dir=PACKS_DIR,
        reason_code="non_procurement_directory",
    )
    rev_idx, ret_idx = _deliver_new_evidence_events(plane, revised_from=rev_idx, retracted_from=ret_idx)

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        surv = conn.execute(
            text("SELECT is_content_dup, content_dup_of FROM dom_notice_canonical_keys WHERE fact_id = :fid"),
            {"fid": dup_id},
        ).one()
        assert surv.is_content_dup is False and surv.content_dup_of is None
        surv3 = conn.execute(
            text("SELECT is_content_dup, content_dup_of FROM dom_notice_canonical_keys WHERE fact_id = :fid"),
            {"fid": dup3_id},
        ).one()
        # 3rd identical copy must remain is_content_dup=True and re-point to dup_id (never double-activated!).
        assert surv3.is_content_dup is True and surv3.content_dup_of == dup_id
        mem_dup = conn.execute(
            text("SELECT is_content_dup FROM dom_project_cluster_members WHERE fact_id = :fid"),
            {"fid": dup_id},
        ).scalar_one()
        assert mem_dup is False
        assert conn.execute(
            text("SELECT is_content_dup FROM dom_project_cluster_members WHERE fact_id = :fid"),
            {"fid": dup3_id},
        ).scalar_one() is True
        assert conn.execute(
            text("SELECT bool_and(is_project_active) AND bool_and(is_stage_active) FROM dom_award_lines WHERE fact_id = :fid"),
            {"fid": dup_id},
        ).scalar_one() is True
        assert conn.execute(
            text("SELECT bool_or(is_project_active) OR bool_or(is_stage_active) FROM dom_award_lines WHERE fact_id = :fid"),
            {"fid": dup3_id},
        ).scalar_one() is False
        cluster_rep = conn.execute(
            text("""
                SELECT c.rep_fact_id
                FROM dom_project_clusters c
                JOIN dom_project_cluster_members m ON m.cluster_id = c.cluster_id
                WHERE m.fact_id = :fid
            """),
            {"fid": dup_id},
        ).scalar_one()
        assert cluster_rep == dup_id

    # Verify FACT_UPSERTED was emitted for the surviving cluster rep so search_projection updates OpenSearch INV-07 fields!
    new_ups = _events(dom_db, "domain.fact.upserted.v1")[up_before:]
    dup_up = next((e for e in new_ups if e["subject"] == dup_id), None)
    assert dup_up is not None
    proj_muts = {m["ref"]["id"]: m for m in _mutations(proj_handler, dup_up)}
    assert proj_muts[dup_id]["withdrawn"] is False
    assert proj_muts[dup_id]["is_content_dup"] is False
    assert proj_muts[dup_id]["is_cluster_rep"] is True
    assert proj_muts[dup3_id]["is_content_dup"] is True
    assert proj_muts[dup3_id]["is_cluster_rep"] is False

    # Chained second retraction: retracting dup_id now promotes dup3_id cleanly and re-projects it in OpenSearch!
    up_before_2 = len(_events(dom_db, "domain.fact.upserted.v1"))
    retract_snapshot(
        evd_db,
        snapshot_id=dup2_snap,
        packs_dir=PACKS_DIR,
        reason_code="non_procurement_directory",
    )
    _deliver_new_evidence_events(plane, revised_from=rev_idx, retracted_from=ret_idx)
    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        fin3 = conn.execute(
            text("SELECT is_content_dup, content_dup_of FROM dom_notice_canonical_keys WHERE fact_id = :fid"),
            {"fid": dup3_id},
        ).one()
        assert fin3.is_content_dup is False and fin3.content_dup_of is None
    new_ups_2 = _events(dom_db, "domain.fact.upserted.v1")[up_before_2:]
    dup3_up = next((e for e in new_ups_2 if e["subject"] == dup3_id), None)
    assert dup3_up is not None
    proj_muts_2 = {m["ref"]["id"]: m for m in _mutations(proj_handler, dup3_up)}
    assert proj_muts_2[dup3_id]["is_content_dup"] is False
    assert proj_muts_2[dup3_id]["is_cluster_rep"] is True
