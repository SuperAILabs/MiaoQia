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

    ev_ret = _events(dom_db, "domain.fact.retracted.v1")[-1]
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
