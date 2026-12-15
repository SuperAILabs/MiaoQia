"""Real-PostgreSQL tests for AwardLineProjectSyncService across linking, recompute, split consolidation, and cluster unification."""
from __future__ import annotations

import copy
import dataclasses

from sqlalchemy import text

from miaoqia.domain_intelligence.application.award_line_sync import AwardLineProjectSyncService
from miaoqia.domain_intelligence.application.award_lines import recompute_cluster_award_lines
from miaoqia.domain_intelligence.application.backfill import consolidate_split_projects
from miaoqia.domain_intelligence.application.clusters import unify_project_clusters
from miaoqia.domain_intelligence.application.projects import _sync_notices_current_project
from miaoqia.kernel import ids, reqctx

from test_facts import plane  # noqa: F401
from test_projects import _materialize, _revisions


def _find_drifted_counts(conn) -> tuple[int, int]:
    al_drift = conn.execute(
        text("""
            SELECT count(*)
            FROM dom_award_lines AS al
            JOIN dom_proc_notices_current AS c ON c.fact_id = al.fact_id
            WHERE al.project_id IS DISTINCT FROM c.project_id
               OR (c.project_stage IS NOT NULL AND al.project_stage IS DISTINCT FROM c.project_stage)
        """)
    ).scalar_one()
    abl_drift = conn.execute(
        text("""
            SELECT count(*)
            FROM dom_award_brand_lines AS abl
            JOIN dom_proc_notices_current AS c ON c.fact_id = abl.fact_id
            WHERE abl.project_id IS DISTINCT FROM c.project_id
        """)
    ).scalar_one()
    return int(al_drift), int(abl_drift)


def _with_award_brand_and_winner(award_rev):
    f = copy.deepcopy(award_rev.facts[0])
    prov = f["title"]["prov"]
    if f.get("lots") and f["lots"][0].get("bid_results"):
        br = f["lots"][0]["bid_results"][0]
        br["awarded_items"] = [{"name": {"value": "MRI", "prov": prov}, "brand": {"value": "联影", "prov": prov}}]
        br["bidder"] = {"name_raw": "上海联影医疗科技股份有限公司", "prov": prov}
    return dataclasses.replace(award_rev, facts=(f,))


def test_sync_notices_current_project_updates_award_and_brand_lines_real_pg(plane):
    """_sync_notices_current_project atomically updates dom_award_lines & dom_award_brand_lines in the same tx."""
    _, dom_db, _, _, _ = plane
    tender, award = _revisions(plane)
    rev_aw = _with_award_brand_and_winner(award)
    t_id = _materialize(plane, tender)[0]["id"]
    aw_id = _materialize(plane, rev_aw)[0]["id"]

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        new_pid = ids.new("pp")
        conn.execute(
            text("UPDATE dom_award_lines SET project_id = NULL, project_stage = 'announced' WHERE fact_id = :fid"),
            {"fid": aw_id},
        )
        conn.execute(
            text("UPDATE dom_award_brand_lines SET project_id = 'pp_01ZZZZZZZZZZZZZZZZZZZZZZ' WHERE fact_id = :fid"),
            {"fid": aw_id},
        )
        assert _find_drifted_counts(conn) == (1, 1)

        _sync_notices_current_project(
            conn,
            new_pid,
            {"stage": "awarded", "notice_ids": [t_id, aw_id]},
        )
        assert _find_drifted_counts(conn) == (0, 0)
        row = conn.execute(
            text("SELECT project_id, project_stage FROM dom_award_lines WHERE fact_id = :fid"),
            {"fid": aw_id},
        ).mappings().one()
        assert row["project_id"] == new_pid
        assert row["project_stage"] == "awarded"


def test_recompute_cluster_and_batch_repair_heal_historical_drift_real_pg(plane):
    """Reproduces Track B P1 (stale/NULL dom_award_lines.project_id) and verifies both cluster recompute and CLI batch repair."""
    _, dom_db, _, _, _ = plane
    tender, award = _revisions(plane)
    rev_aw = _with_award_brand_and_winner(award)
    _materialize(plane, tender)
    aw_id = _materialize(plane, rev_aw)[0]["id"]

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        cid = conn.execute(
            text("SELECT cluster_id FROM dom_award_lines WHERE fact_id = :fid LIMIT 1"),
            {"fid": aw_id},
        ).scalar_one()
        conn.execute(
            text("UPDATE dom_award_lines SET project_id = NULL WHERE fact_id = :fid"),
            {"fid": aw_id},
        )
        conn.execute(
            text("UPDATE dom_award_brand_lines SET project_id = NULL WHERE fact_id = :fid"),
            {"fid": aw_id},
        )
        recompute_cluster_award_lines(conn, cid)
        assert _find_drifted_counts(conn) == (0, 0)

        conn.execute(text("UPDATE dom_award_lines SET project_id = NULL"))
        conn.execute(text("UPDATE dom_award_brand_lines SET project_id = 'pp_01ZZZZZZZZZZZZZZZZZZZZZZ'"))

    with reqctx.use(reqctx.service("domain-intelligence")):
        dry = AwardLineProjectSyncService.sync_all_drifted_project_metadata(dom_db, batch_size=1, dry_run=True)
        assert dry["distinct_facts_synced"] >= 2
        with dom_db.tx() as conn:
            drifted_after_dry, _ = _find_drifted_counts(conn)
            assert drifted_after_dry > 0

        res = AwardLineProjectSyncService.sync_all_drifted_project_metadata(
            dom_db, batch_size=1, dry_run=False, emit_outbox=True,
        )
        assert res["error_count"] == 0
        assert res["award_lines_updated"] >= 2
        assert res["outbox_emitted"] >= 2

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        assert _find_drifted_counts(conn) == (0, 0)


def test_split_consolidation_and_unify_clusters_leave_zero_project_id_drift_real_pg(plane):
    """consolidate_split_projects & unify_project_clusters leave 0 drifted award_lines / award_brand_lines rows."""
    _, dom_db, _, _, _ = plane
    tender, award = _revisions(plane)
    rev_t = copy.deepcopy(tender)
    rev_a = _with_award_brand_and_winner(award)
    t_id = _materialize(plane, rev_t)[0]["id"]
    a_id = _materialize(plane, rev_a)[0]["id"]

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        conn.execute(text("UPDATE dom_award_lines SET project_id = NULL"))
        cid_a = conn.execute(text("SELECT cluster_id FROM dom_award_lines WHERE fact_id = :f LIMIT 1"), {"f": a_id}).scalar_one()
        unify_project_clusters(conn, emit_outbox=False)
        recompute_cluster_award_lines(conn, cid_a)
        assert _find_drifted_counts(conn) == (0, 0)
        assert conn.execute(
            text("SELECT count(*) FROM dom_award_lines WHERE fact_id = ANY(:ids) AND project_id IS NULL"),
            {"ids": [t_id, a_id]},
        ).scalar_one() == 0

    with reqctx.use(reqctx.service("domain-intelligence")):
        summary = consolidate_split_projects(dom_db, plane[3].extractions, dry_run=False)
        assert isinstance(summary, dict)
        with dom_db.tx() as conn:
            assert _find_drifted_counts(conn) == (0, 0)
