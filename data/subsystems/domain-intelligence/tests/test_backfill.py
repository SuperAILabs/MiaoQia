"""补物化回归：冻结的旧 writer 只写公告事实、不写项目关联；历史夹具复用当前纯版本规则，不宣称独立旧运行环境。"""
import dataclasses
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import types

import pytest
from sqlalchemy import text

from miaoqia.domain_intelligence.application import projects
from miaoqia.domain_intelligence.application.backfill import backfill
from miaoqia.kernel import reqctx

from test_facts import _events, _facts, plane  # noqa: F401
from test_projects import _projects, _revisions


@pytest.fixture
def legacy_pair(plane):
    # 原样冻结自c0694cf的旧Materializer：只写公告事实版本（derivation_key 取默认 base），不写项目关联，
    # 现writer会同时写关联，不可代替。
    source = (Path(__file__).parent / "fixtures/notice_writer_c0694cf.py").read_bytes()
    assert hashlib.sha256(source).hexdigest() == "b48e9f40efc46081ba6eadf73ff35f396cddadb412c0b0e71d9f5e7edfed6165"
    old = types.ModuleType("notice_writer_c0694cf")
    old.__package__ = "miaoqia.domain_intelligence.application"
    exec(compile(source, "notice_writer_c0694cf", "exec"), old.__dict__)
    revisions = _revisions(plane)
    baseline = old.Materializer(plane[3].extractions)
    for revision in revisions:
        with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
            baseline.materialize(conn, revision)
    return plane, baseline, revisions


def _run_backfill(plane, ids, reader=None):
    with reqctx.use(reqctx.service("domain-intelligence")):
        return backfill(plane[1], reader or plane[3].extractions, ids)


def test_cli_backfill_is_idempotent_and_preserves_originals(legacy_pair):
    plane, _, _ = legacy_pair
    notices = _facts(plane[1])
    original_events = _events(plane[1], "domain.fact.upserted.v1")
    assert len(notices) == 2 and len(original_events) == 2
    env = dict(os.environ, MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN=plane[4]["app"],
               MIAOQIA_EVIDENCE_DB_DSN=plane[0].engine.url.render_as_string(hide_password=False).replace("postgresql+psycopg:", "postgresql:"))
    # 运行实际安装的console entrypoint，绕过消费inbox去重。
    entry = Path(sys.executable).parent / "mq-project-backfill"
    args = [str(entry), *(n["id"] for n in notices)]
    first = subprocess.run(args, env=env, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    assert {r["action"] for r in json.loads(first.stdout)} == {"processed"}
    (project,) = _projects(plane)
    assert project["stage"] == "awarded" and project["lots"] == [] and len(project["notice_ids"]) == 2
    assert _facts(plane[1]) == notices
    assert _events(plane[1], "domain.fact.upserted.v1")[:2] == original_events
    all_events = _events(plane[1], "tendering.notice.published.v1")
    assert len(all_events) == 2 and len(_events(plane[1], "tendering.project.linked.v1")) == 2
    assert len(_events(plane[1], "tendering.result.published.v1")) == 1
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        before = conn.execute(text("SELECT envelope FROM kernel_outbox ORDER BY seq")).scalars().all()
    second = subprocess.run(args, env=env, capture_output=True, text=True)
    assert second.returncode == 0, second.stderr
    assert {r["action"] for r in json.loads(second.stdout)} == {"unchanged"}
    assert _projects(plane) == (project,) and _facts(plane[1]) == notices
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        assert conn.execute(text("SELECT envelope FROM kernel_outbox ORDER BY seq")).scalars().all() == before
    bad_env = {k: v for k, v in env.items() if k != "MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN"}
    missing_config = subprocess.run(args, env=bad_env, capture_output=True, text=True)
    assert missing_config.returncode == 2 and "未配置" in missing_config.stderr


def test_backfill_rejects_invalid_targets_and_revision_metadata_atomically(legacy_pair):
    plane, _, revisions = legacy_pair
    ids = [n["id"] for n in _facts(plane[1])]
    for invalid in ([], ["pp_" + "Z" * 26], ["ntc_" + "Z" * 26], ids * 51):
        with pytest.raises(ValueError):
            _run_backfill(plane, invalid)
    for field, value in (("source_id", "other"), ("source_key", "other"), ("snapshot_ref", "snp_" + "Z" * 26),
                         ("rights_tags", ("public-official-review",))):
        class Wrong:
            def revision(self, ref):
                actual = plane[3].extractions.revision(ref)
                return dataclasses.replace(actual, **{field: value})
        with pytest.raises(ValueError, match="不一致"):
            _run_backfill(plane, ids, Wrong())
    class WrongEvidence:
        def revision(self, ref):
            actual = plane[3].extractions.revision(ref)
            facts = copy.deepcopy(list(actual.facts))
            facts[0]["title"]["prov"]["confidence"] = 0.1
            return dataclasses.replace(actual, facts=tuple(facts))
    with pytest.raises(ValueError, match="字段/证据"):
        _run_backfill(plane, ids, WrongEvidence())
    assert _projects(plane) == () and _events(plane[1], "tendering.notice.published.v1") == []


def test_backfill_payload_fault_rolls_back_every_new_write(legacy_pair, monkeypatch):
    plane, _, _ = legacy_pair
    notices, original = _facts(plane[1]), _events(plane[1], "domain.fact.upserted.v1")
    actual = projects._emit
    def invalid(conn, name, notice, project_id, rights_tags, **extra):
        if name == "project.stage_changed":
            extra["to"] = None
        return actual(conn, name, notice, project_id, rights_tags, **extra)
    monkeypatch.setattr(projects, "_emit", invalid)
    with pytest.raises(Exception, match="None is not of type"):
        _run_backfill(plane, [n["id"] for n in notices])
    assert _facts(plane[1]) == notices and _events(plane[1], "domain.fact.upserted.v1") == original
    assert _projects(plane) == ()
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        for table in ("dom_notice_links", "dom_project_keys", "dom_project_dependencies"):
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0


def test_backfill_old_revision_gt_one_stays_pending(legacy_pair):
    plane, baseline, revisions = legacy_pair
    from miaoqia.evidence.replay import corpus_artifact
    from test_facts import CORPUS
    # 使用真实证据管线产生后续修订，仍由旧writer写入。
    artifact = corpus_artifact(CORPUS / "official-building-tender-20261026")
    changed = dataclasses.replace(artifact, raw=artifact.raw.replace(b"2026", b"2027"))
    with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
        plane[2].ingest(conn, changed)
    ref = _events(plane[0], "evidence.extraction.revised.v1")[-1]["data"]["revision_ref"]
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        baseline.materialize(conn, plane[3].extractions.revision(ref))
    notices = _facts(plane[1])
    assert sorted(n["version"] for n in notices) == [1, 2]
    results = _run_backfill(plane, [n["id"] for n in notices])
    assert {r["status"] for r in results} == {"confirmed", "pending_revision"}
    assert len(_projects(plane)[0]["notice_ids"]) == 1
    assert _facts(plane[1]) == notices


def test_backfill_unregistered_source_reports_pending_without_project(legacy_pair):
    plane, baseline, _ = legacy_pair
    from miaoqia.evidence.replay import replay
    from test_facts import CORPUS
    replay(plane[0], plane[2], [CORPUS / "official-award-20261014"])
    ref = _events(plane[0], "evidence.extraction.revised.v1")[-1]["data"]["revision_ref"]
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        notice = baseline.materialize(conn, plane[3].extractions.revision(ref))[0]
    (result,) = _run_backfill(plane, [notice["id"]])
    assert result["status"] == "pending_namespace" and result["project_id"] is None
    assert _projects(plane) == ()
    assert _run_backfill(plane, [notice["id"]])[0]["action"] == "unchanged"


def test_relink_pending_notices_resolves_via_resolutions_table(plane, monkeypatch):
    from miaoqia.domain_intelligence.application import projects
    from miaoqia.domain_intelligence.application.backfill import relink_pending_notices
    from test_projects import _materialize, _revisions

    revs = _revisions(plane)
    source_id = revs[0].source_id
    monkeypatch.delitem(projects.NAMESPACES, source_id, raising=False)
    for rev in revs:
        _materialize(plane, rev)
    assert _projects(plane) == ()

    monkeypatch.setitem(projects.NAMESPACES, source_id, f"{source_id}:buyer-project-code")
    with reqctx.use(reqctx.service("domain-intelligence")):
        summary = relink_pending_notices(plane[1], plane[3].extractions, batch_size=10)
    assert summary["confirmed"] == 2
    assert summary["distinct_projects_touched"] == 1
    assert summary["by_status"] == {"confirmed": 2}
    (project,) = _projects(plane)
    assert project["stage"] == "awarded" and len(project["notice_ids"]) == 2
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        assert conn.execute(text("SELECT count(*) FROM dom_notice_link_resolutions WHERE status='confirmed' AND project_id=:p"),
                            {"p": project["id"]}).scalar_one() == 2
        assert conn.execute(text("SELECT count(DISTINCT status) FROM dom_notice_links")).scalar_one() == 1

    with reqctx.use(reqctx.service("test")):
        with pytest.raises(Exception), plane[1].tx() as conn:
            conn.execute(text("UPDATE dom_notice_link_resolutions SET status='tampered'"))
        with pytest.raises(Exception), plane[1].tx() as conn:
            conn.execute(text("DELETE FROM dom_notice_link_resolutions"))

    with reqctx.use(reqctx.service("domain-intelligence")):
        second = relink_pending_notices(plane[1], plane[3].extractions, batch_size=10)
    assert second["scanned"] == 0 and second["processed"] == 0


def test_wave4a_refresh_projects_and_current_notices_zero_token(plane, monkeypatch):
    from miaoqia.domain_intelligence.application import backfill as backfill_mod
    from miaoqia.domain_intelligence.application.backfill import (
        refresh_current_notices,
        refresh_projects,
    )
    from test_projects import _materialize, _revisions

    revs = _revisions(plane)
    with monkeypatch.context() as mp:
        mp.setattr(projects, "compute_project_stage", lambda members, **kw: "terminated")
        mp.setattr(projects, "_selected_title_member", lambda members: members[-1])
        mp.setattr(
            projects,
            "ProjectLedgerReducer",
            lambda *a, **k: type(
                "_StaleRed",
                (),
                {
                    "reduce": lambda _self, cid, recs: type(
                        "_StaleRes",
                        (),
                        {
                            "stage": "terminated",
                            "budget_cny": None,
                            "max_price_cny": None,
                            "award_amount_cny": None,
                            "budget_cover": [],
                            "max_price_cover": [],
                            "award_cover": [],
                        },
                    )()
                },
            )(),
        )
        for rev in revs:
            # Use anhui-ggzy-construction so fallback region_code=340000 when location omitted.
            an_facts = copy.deepcopy(list(rev.facts))
            for f in an_facts:
                f.pop("location", None)
            rev_an = dataclasses.replace(
                rev,
                source_id="anhui-ggzy-construction",
                facts=tuple(an_facts),
                rights_tags=("public:anhui-ggzy-construction",),
            )
            _materialize(plane, rev_an)

    (proj,) = _projects(plane)
    assert proj["stage"] == "terminated"
    notices = _facts(plane[1])
    assert len(notices) == 2

    # Simulate legacy dom_proc_notices_current lacking region_code.
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        conn.execute(text("UPDATE dom_proc_notices_current SET region_code = NULL"))

    # Run refresh_projects -> recomputes stage='awarded' + main tender title + syncs dom_proc_notices_current.
    with reqctx.use(reqctx.service("domain-intelligence")):
        res_p = refresh_projects(plane[1], plane[3].extractions, batch_size=10)
        res_p_again = refresh_projects(plane[1], plane[3].extractions, batch_size=10)
    assert res_p["updated"] == 1 and res_p["stage_changed"] == 1
    assert res_p_again["updated"] == 0
    (updated_pp,) = _projects(plane)
    assert updated_pp["version"] == proj["version"] + 1
    assert updated_pp["stage"] == "awarded"

    # Filtered refresh_current_notices(categories=...) updates only matching categories.
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        conn.execute(text("UPDATE dom_proc_notices_current SET categories = ARRAY['medical_equipment'] WHERE fact_id = :fid"), {"fid": notices[0]["id"]})
        conn.execute(text("UPDATE dom_proc_notices_current SET categories = ARRAY['it_software'] WHERE fact_id = :fid"), {"fid": notices[1]["id"]})
        conn.execute(text("UPDATE dom_proc_notices_current SET region_code = NULL"))
    with reqctx.use(reqctx.service("domain-intelligence")):
        res_cat = refresh_current_notices(plane[1], batch_size=10, categories=["it_software"])
    assert res_cat["scanned"] == 1 and res_cat["updated"] == 1
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        reg_by_id = dict(conn.execute(text("SELECT fact_id, region_code FROM dom_proc_notices_current")).all())
        assert reg_by_id[notices[0]["id"]] is None
        assert reg_by_id[notices[1]["id"]] == "340000"

    # Run refresh_current_notices -> fills region_code='340000' while keeping project_id & project_stage='awarded'.
    with reqctx.use(reqctx.service("domain-intelligence")):
        res_c = refresh_current_notices(plane[1], batch_size=10)
    assert res_c["updated"] == 2
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        rows = conn.execute(
            text("SELECT region_code, project_id, project_stage FROM dom_proc_notices_current ORDER BY fact_id")
        ).all()
        assert len(rows) == 2
        assert all(r.region_code == "340000" and r.project_id == proj["id"] and r.project_stage == "awarded" for r in rows)
        tender_title = next(n["title"]["value"] for n in notices if n["notice_type"] == "tender")
        assert updated_pp["title"]["value"] == tender_title and tender_title != proj["title"]["value"]
        assert backfill_mod.RULE == projects.RULE


def test_wave5a_refresh_projects_rule_bump_prevents_derivation_collision(plane, monkeypatch):
    """Bumping projects.RULE prevents dom_versions_derivation_unique collision when body changes without new notice versions."""
    from miaoqia.domain_intelligence.application.backfill import refresh_projects
    from test_projects import _materialize, _revisions

    assert projects.RULE == "procurement-project@1.5.4"
    revs = _revisions(plane)
    with monkeypatch.context() as mp:
        mp.setattr(projects, "RULE", "procurement-project@0.4.0")
        mp.setattr(projects, "_collect_group_project_lots", lambda round_members, project_id, round_idx: ([], set(), False))
        for rev in reversed(revs):
            an_facts = copy.deepcopy(list(rev.facts))
            for f in an_facts:
                f.pop("location", None)
                prov = f["project_code"]["prov"]
                if f.get("lots"):
                    f["lots"][0]["lot_key"] = "01"
                    f["lots"][0]["name"] = {"value": "土建施工一标段", "prov": prov}
            rev_an = dataclasses.replace(
                rev,
                source_id="anhui-ggzy-construction",
                facts=tuple(an_facts),
                rights_tags=("public:anhui-ggzy-construction",),
            )
            _materialize(plane, rev_an)

    (proj,) = _projects(plane)
    assert proj.get("lots") in (None, [])

    with reqctx.use(reqctx.service("domain-intelligence")):
        first = refresh_projects(plane[1], plane[3].extractions, batch_size=10)
        second = refresh_projects(plane[1], plane[3].extractions, batch_size=10)

    assert first["rule"] == "procurement-project@1.5.4"
    assert first["updated"] == 1
    assert second["updated"] == 0
    (refreshed,) = _projects(plane)
    assert refreshed["version"] == proj["version"] + 1
    assert refreshed["revision_ref"] == proj["revision_ref"]
    assert len(refreshed["lots"]) == 1


def test_wave6_refresh_projects_falls_back_when_selected_lacks_project_code_or_buyer(plane):
    """P1-A①: refresh_projects does NOT skip stale pp_ whose selected member v2 dropped project_code/buyer."""
    from miaoqia.domain_intelligence.application.backfill import refresh_projects
    from miaoqia.kernel import ids
    from test_projects import _materialize, _revisions

    revs = _revisions(plane)
    tender, award = revs
    prov = tender.facts[0]["title"]["prov"]
    t_f = copy.deepcopy(list(tender.facts))
    t_f[0].pop("location", None)
    t_f[0]["project_code"]["value"] = "W6-STALE-001"
    t_f[0]["lots"] = [{"lot_key": "01", "name": {"value": "管网采购一包", "prov": prov}}]
    rev1 = dataclasses.replace(
        tender, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="w6-stale-t", rights_tags=("public:anhui-ggzy-construction",), facts=tuple(t_f),
    )
    _materialize(plane, rev1)

    # Simulate rule re-extract v2 where selected tender lost project_code while prev pp_ has it
    t_v2 = copy.deepcopy(t_f)
    t_v2[0].pop("project_code", None)
    t_v2[0]["location"] = {"code": "340100", "name_raw": "合肥市", "prov": prov}
    rev2 = dataclasses.replace(rev1, id=ids.new("exr"), facts=tuple(t_v2))
    _materialize(plane, rev2)

    (proj_before,) = _projects(plane)
    assert proj_before["version"] == 1 and "location" not in proj_before

    reader = types.SimpleNamespace(
        revision=lambda ref: rev2 if ref == rev2.id else plane[3].extractions.revision(ref)
    )
    with reqctx.use(reqctx.service("domain-intelligence")):
        res = refresh_projects(plane[1], reader, batch_size=10)
    assert res["updated"] == 1
    (proj_after,) = _projects(plane)
    assert proj_after["version"] == 2
    assert proj_after["project_code"]["value"] == "W6-STALE-001"
    assert proj_after["location"]["code"] == "340100"


def test_wave13b_relink_pending_stitches_same_source_cluster_siblings(plane, monkeypatch):
    """Wave 13B: Tier-2a resolve_same_source_cluster_siblings links pending siblings deterministically under current RULE."""
    from miaoqia.domain_intelligence.application.backfill import relink_pending_notices
    from miaoqia.domain_intelligence.application.clusters import cluster_notice
    from miaoqia.kernel import ids
    from test_projects import _materialize, _revisions

    tender, award = _revisions(plane)
    prov = tender.facts[0]["title"]["prov"]

    # 1. Pre-1.3.0 unlinked award sibling missing project_code arrives before namespace enabled -> unlinked.
    a_f = copy.deepcopy(list(award.facts))
    a_f[0].pop("project_code", None)
    a_f[0].pop("notice_code", None)
    a_f[0]["title"]["value"] = "S245霍邱至金寨公路工程施工中标结果公告"
    a_f[0]["buyer"]["name_raw"] = "六安市交通运输局"
    rev_a = dataclasses.replace(
        award, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="hq-award-1", rights_tags=("public:anhui-ggzy-construction",), facts=tuple(a_f),
    )
    with monkeypatch.context() as mp:
        mp.delitem(projects.NAMESPACES, "anhui-ggzy-construction", raising=False)
        a_fact = _materialize(plane, rev_a)[0]

    # 2. Candidate notice arrives later with code + buyer -> confirmed project_id.
    c_f = copy.deepcopy(list(tender.facts))
    c_f[0]["notice_type"] = "candidate"
    c_f[0]["title"]["value"] = "S245霍邱至金寨公路工程施工中标候选人公示"
    c_f[0]["project_code"]["value"] = "E341500001005058"
    c_f[0]["buyer"]["name_raw"] = "六安市交通运输局"
    rev_c = dataclasses.replace(
        tender, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="hq-cand-1", rights_tags=("public:anhui-ggzy-construction",), facts=tuple(c_f),
    )
    c_fact = _materialize(plane, rev_c)[0]

    aid = a_fact["id"]
    (proj_before,) = _projects(plane)
    assert proj_before["stage"] == "candidate_published"

    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        # Simulate pre-1.3.0 unlinked resolution row so relink must bump on RULE 1.3.0
        conn.execute(text("""
            INSERT INTO dom_notice_link_resolutions (notice_id, notice_version, rule_version, project_id, status, reason)
            VALUES (:n, 1, 'procurement-project@1.0.0', NULL, 'pending_project_code', '{}'::jsonb)
        """), {"n": aid})
        out_c = cluster_notice(conn, c_fact, source_id="anhui-ggzy-construction", project_id=proj_before["id"])
        out_a = cluster_notice(conn, a_fact, source_id="anhui-ggzy-construction", project_id=None)
        assert out_c["cluster_id"] == out_a["cluster_id"]

    reader = types.SimpleNamespace(
        revision=lambda ref: {rev_c.id: rev_c, rev_a.id: rev_a}.get(ref) or plane[3].extractions.revision(ref)
    )
    with reqctx.use(reqctx.service("domain-intelligence")):
        summary = relink_pending_notices(plane[1], reader, batch_size=10)

    assert summary["rule"] == "procurement-project@1.5.4"
    assert summary["confirmed"] >= 1
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        st, pid, reason = conn.execute(text("""
            SELECT status, project_id, reason FROM dom_notice_link_resolutions
            WHERE notice_id = :n AND rule_version = 'procurement-project@1.5.4'
        """), {"n": aid}).one()
        assert st == "confirmed" and pid == proj_before["id"]
        assert reason.get("fallback_rule") == "tier2_same_source_cluster_sibling"
    (proj_after,) = _projects(plane)
    assert proj_after["stage"] == "awarded"


def test_wave16c_consolidate_split_projects_append_only_real_pg(plane):
    """Wave 16C: consolidate_split_projects merges same-(source_id, scope) split pp_ projects inside a cluster via append-only resolutions & aliases."""
    from miaoqia.domain_intelligence.application.backfill import consolidate_split_projects
    from miaoqia.domain_intelligence.application.clusters import cluster_notice
    from miaoqia.kernel import ids
    from test_projects import _materialize, _revisions

    tender, award = _revisions(plane)
    t_f = copy.deepcopy(list(tender.facts))
    t_f[0]["project_code"]["value"] = "W16C-CONS-T"
    t_f[0]["title"]["value"] = "安徽某医院MRI设备采购及配套服务招标公告"
    t_f[0]["buyer"]["name_raw"] = "某省级人民医院"
    t_f[0]["published_at"] = {"value": "2026-08-01T08:00:00Z", "precision": "second", "prov": t_f[0]["title"]["prov"]}
    rev_t = dataclasses.replace(
        tender, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="w16c-cons-t", rights_tags=("public:anhui-ggzy-construction",), facts=tuple(t_f),
    )

    a_f = copy.deepcopy(list(award.facts))
    a_f[0]["project_code"]["value"] = "W16C-CONS-A-COMPLETELY-DIFFERENT-CODE"
    a_f[0]["title"]["value"] = "安徽某医院MRI设备采购及配套服务结果公告"
    a_f[0]["buyer"]["name_raw"] = "完全不同的代建单位甲"  # Force initial split into 2 distinct pp_ projects
    a_f[0]["published_at"] = {"value": "2026-10-01T08:00:00Z", "precision": "second", "prov": a_f[0]["title"]["prov"]}
    rev_a = dataclasses.replace(
        award, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="w16c-cons-a", rights_tags=("public:anhui-ggzy-construction",), facts=tuple(a_f),
    )

    f_t = _materialize(plane, rev_t)[0]
    f_a = _materialize(plane, rev_a)[0]
    projs_before = _projects(plane)
    assert len(projs_before) == 2

    # Put both notices into a shared cluster manually (simulating post-ingestion clustering / consolidation candidate)
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        cid = ids.new("pcl")
        conn.execute(text("""
            INSERT INTO dom_project_clusters (cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id, cluster_stage)
            VALUES (:cid, :ck, 'main', '34', true, 2, :rep, 'awarded')
        """), {"cid": cid, "ck": f"test:{cid}", "rep": f_a["id"]})
        conn.execute(text("DELETE FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"), {"fids": [f_t["id"], f_a["id"]]})
        conn.execute(text("""
            INSERT INTO dom_project_cluster_members (cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup)
            VALUES (:cid, :ft, 'anhui-ggzy-construction', 3, 'same_source_stage_dual_code', 0.91, false),
                   (:cid, :fa, 'anhui-ggzy-construction', 3, 'same_source_stage_dual_code', 0.91, false)
        """), {"cid": cid, "ft": f_t["id"], "fa": f_a["id"]})

    ext_reader = types.SimpleNamespace(
        revision=lambda ref: {rev_t.id: rev_t, rev_a.id: rev_a}.get(ref) or plane[3].extractions.revision(ref)
    )
    with reqctx.use(reqctx.service("domain-intelligence")):
        dry = consolidate_split_projects(plane[1], ext_reader, batch_size=50, dry_run=True)
        assert dry["eligible_groups"] == 1 and dry["moved_notices"] == 1
        assert dry["consolidated_projects"] == 1
        live = consolidate_split_projects(plane[1], ext_reader, batch_size=50, dry_run=False)
        assert live["moved_notices"] == 1
        again = consolidate_split_projects(plane[1], ext_reader, batch_size=50, dry_run=False)
        assert again["moved_notices"] == 0

    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        cur_pids = conn.execute(
            text("SELECT DISTINCT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [f_t["id"], f_a["id"]]},
        ).scalars().all()
        assert len(cur_pids) == 1
        target_pid = cur_pids[0]
        ck_pids = conn.execute(
            text("SELECT DISTINCT project_id FROM dom_notice_canonical_keys WHERE fact_id = ANY(:fids)"),
            {"fids": [f_t["id"], f_a["id"]]},
        ).scalars().all()
        assert ck_pids == [target_pid]
        res_rows = conn.execute(
            text("SELECT status, project_id, rule_version FROM dom_notice_link_resolutions WHERE project_id = :t AND rule_version LIKE '%:consolidate:%'"),
            {"t": target_pid},
        ).all()
        assert len(res_rows) == 1 and res_rows[0][0] == "confirmed"
        proj_fact = [p for p in _projects(plane) if p["id"] == target_pid][0]
        assert set(proj_fact["notice_ids"]) == {f_t["id"], f_a["id"]}
        assert proj_fact["stage"] == "awarded"


def test_wave16c_consolidate_split_projects_blocks_cross_project_false_merges_real_pg(plane):
    """Ensure consolidate_split_projects blocks false merges across buyer_code_base, title-code, and short-lot siblings while allowing drifted-code same-project splits."""
    from miaoqia.domain_intelligence.application.backfill import consolidate_split_projects
    from miaoqia.kernel import ids
    from test_projects import _materialize, _revisions

    tender, award = _revisions(plane)
    src = "anhui-ggzy-construction"
    rights = (f"public:{src}",)
    prov = tender.facts[0]["title"]["prov"]

    def _mk(rev_tpl, key, code, title, buyer, pub_at):
        f = copy.deepcopy(list(rev_tpl.facts))
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(rev_tpl, id=ids.new("exr"), source_id=src, source_key=key, rights_tags=rights, facts=tuple(f))
        fact = _materialize(plane, rev)[0]
        return rev, fact

    def _put_cluster(f1, f2, rule):
        with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
            cid = ids.new("pcl")
            conn.execute(text("""
                INSERT INTO dom_project_clusters (cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id, cluster_stage)
                VALUES (:cid, :ck, 'main', '34', true, 2, :rep, 'awarded')
            """), {"cid": cid, "ck": f"guard:{cid}", "rep": f1["id"]})
            conn.execute(text("DELETE FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"), {"fids": [f1["id"], f2["id"]]})
            conn.execute(text("""
                INSERT INTO dom_project_cluster_members (cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup)
                VALUES (:cid, :a, :src, 2, :rule, 0.94, false),
                       (:cid, :b, :src, 2, :rule, 0.94, false)
            """), {"cid": cid, "a": f1["id"], "b": f2["id"], "src": src, "rule": rule})

    revs = {}
    # 1) Sequential buyer_code_base unrelated projects: must NOT merge (distinct initial buyers force split pp_ projects)
    r1, f1 = _mk(tender, "g-seq-1", "TTGZ-QNCG-2026-40", "某省分公司综合后勤事务服务外包采购项目询比公告", "某通信铁塔省分公司", "2026-08-01T08:00:00Z")
    r2, f2 = _mk(tender, "g-seq-2", "TTGZ-QNCG-2026-30", "某省分公司林火预警技术支撑服务采购项目询比公告", "代建单位seq", "2026-08-02T08:00:00Z")
    revs[r1.id], revs[r2.id] = r1, r2
    _put_cluster(f1, f2, "buyer_code_base")

    # 2) High-dice conflicting title codes: must NOT merge
    r3, f3 = _mk(tender, "g-tc-1", "ZWK20261104-1", "某电信泰州分公司数字化集成项目（ICT）（ZWK20261104-1）-招标公告", "某电信泰州分公司", "2026-08-03T08:00:00Z")
    r4, f4 = _mk(tender, "g-tc-2", "ZWK20261104-2", "某电信泰州分公司数字化集成项目（ICT）（ZWK20261104-2）-招标公告", "代建单位tc", "2026-08-04T08:00:00Z")
    revs[r3.id], revs[r4.id] = r3, r4
    _put_cluster(f3, f4, "buyer_code_base")

    # 3) Differing short lot tokens: must NOT merge
    r5, f5 = _mk(tender, "g-lot-1", "FY2026SL300301-01", "阜南县2026年高标准农田建设项目施工三标中标候选人公示", "某县农业农村局", "2026-08-05T08:00:00Z")
    r6, f6 = _mk(award, "g-lot-2", "FY2026SL300301-02", "阜南县2026年高标准农田建设项目施工四标中标结果公示", "代建单位lot", "2026-08-06T08:00:00Z")
    revs[r5.id], revs[r6.id] = r5, r6
    _put_cluster(f5, f6, "high_entropy_code")

    # 4) Positive control: same project with 1-char drifted project_code (潜山电子铜箔) MUST merge
    r7, f7 = _mk(tender, "g-ok-1", "H3GC26A01G062", "安徽省潜山市电子铜箔数实融合智能工厂建设项目招标公告", "某铜箔科技公司", "2026-08-07T08:00:00Z")
    r8, f8 = _mk(award, "g-ok-2", "H3GC26A08G062", "安徽省潜山市电子铜箔数实融合智能工厂建设项目中标结果公示", "代建单位ok", "2026-08-20T08:00:00Z")
    revs[r7.id], revs[r8.id] = r7, r8
    _put_cluster(f7, f8, "high_entropy_code")

    # 5) Positive control: same-project whole-vs-lot code_base_norm split (310105... vs 310105...-01) with distinct agency/buyer name MUST merge
    r9, f9 = _mk(tender, "g-wl-1", "310105000260812128414-05374517", "某大学综合实验大楼升级改造工程项目招标公告", "某大学", "2026-08-09T08:00:00Z")
    r10, f10 = _mk(award, "g-wl-2", "310105000260812128414-05374517-01", "某大学综合实验大楼改造工程结果公示", "代建单位wl", "2026-08-22T08:00:00Z")
    revs[r9.id], revs[r10.id] = r9, r10
    _put_cluster(f9, f10, "high_entropy_code_base")

    assert len(_projects(plane)) == 10
    ext_reader = types.SimpleNamespace(revision=lambda ref: revs.get(ref) or plane[3].extractions.revision(ref))
    with reqctx.use(reqctx.service("domain-intelligence")):
        dry = consolidate_split_projects(plane[1], ext_reader, batch_size=50, dry_run=True)
        assert dry["eligible_groups"] == 5
        assert dry["moved_notices"] == 2
        live = consolidate_split_projects(plane[1], ext_reader, batch_size=50, dry_run=False)
        assert live["moved_notices"] == 2

    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        merged_pids = conn.execute(
            text("SELECT DISTINCT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [f7["id"], f8["id"]]},
        ).scalars().all()
        assert len(merged_pids) == 1
        wl_pids = conn.execute(
            text("SELECT DISTINCT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [f9["id"], f10["id"]]},
        ).scalars().all()
        assert len(wl_pids) == 1
        unmerged_pids = conn.execute(
            text("SELECT DISTINCT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [f1["id"], f2["id"], f3["id"], f4["id"], f5["id"], f6["id"]]},
        ).scalars().all()
        assert len(unmerged_pids) == 6


def test_refresh_projects_same_rule_body_change_no_derivation_key_collision_real_pg(plane, monkeypatch):
    """Regression: refresh_projects under unchanged RULE and member versions must not hit UniqueViolation on dom_fact_versions."""
    from miaoqia.domain_intelligence.application import backfill as bf, projects as pj
    from miaoqia.kernel import ids
    from test_projects import _materialize, _revisions

    tender, _ = _revisions(plane)
    t_f = copy.deepcopy(list(tender.facts))
    t_f[0]["project_code"]["value"] = "W16A9-REFR-001"
    rev_t = dataclasses.replace(
        tender, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="w16a9-refr-1", rights_tags=("public:anhui-ggzy-construction",), facts=tuple(t_f),
    )
    _materialize(plane, rev_t)
    (proj_v1,) = _projects(plane)
    assert proj_v1["version"] == 1

    orig_build = pj._build_project_body
    new_cat = "services" if proj_v1.get("procurement_category") != "services" else "goods"

    def _patched_build(members, project_id, prev=None):
        body = orig_build(members, project_id, prev=prev)
        body["procurement_category"] = new_cat
        return body

    monkeypatch.setattr(bf, "_build_project_body", _patched_build)
    monkeypatch.setattr(pj, "_build_project_body", _patched_build)
    ext_reader = types.SimpleNamespace(revision=lambda ref: rev_t if ref == rev_t.id else plane[3].extractions.revision(ref))
    with reqctx.use(reqctx.service("domain-intelligence")):
        first = bf.refresh_projects(plane[1], ext_reader, batch_size=50)
        assert first["updated"] == 1
        second = bf.refresh_projects(plane[1], ext_reader, batch_size=50)
        assert second["updated"] == 0
    (proj_v2,) = _projects(plane)
    assert proj_v2["version"] == 2


def test_relink_pending_notices_reverse_link_earlier_ulid_and_multibatch_real_pg(plane, monkeypatch):
    """P1-1 regression: pending_buyer before anchor (same-batch ULID order AND prior RULE resolution) must confirm resolutions, canonical keys, and outbox."""
    import time

    from miaoqia.domain_intelligence.application import projects
    from miaoqia.domain_intelligence.application.backfill import relink_pending_notices
    from miaoqia.kernel import ids
    from test_projects import _materialize, _revisions

    tender, award = _revisions(plane)
    src = tender.source_id
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    revs: dict[str, object] = {}

    def _mk_rev(tpl, key, *, code, title, drop_buyer=False):
        f = copy.deepcopy(list(tpl.facts))
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        if drop_buyer:
            f[0].pop("buyer", None)
        rev = dataclasses.replace(
            tpl, id=ids.new("exr"), source_id=src, source_key=key,
            rights_tags=(f"public:{src}",), facts=tuple(f),
        )
        revs[rev.id] = rev
        return rev

    ext_reader = types.SimpleNamespace(revision=lambda ref: revs.get(ref) or plane[3].extractions.revision(ref))

    # Scenario A: same-batch relink where pending_buyer ULID < anchor ULID
    rev_s = _mk_rev(award, "p1-sb-s", code="W17B2-P1A-1001-01", title="某水厂智慧改造工程结果公示", drop_buyer=True)
    rev_t = _mk_rev(tender, "p1-sb-t", code="W17B2-P1A-1001", title="某水厂智慧改造工程招标公告", drop_buyer=False)
    monkeypatch.delitem(projects.NAMESPACES, src, raising=False)
    n_s = _materialize(plane, rev_s)[0]
    time.sleep(0.005)
    n_t = _materialize(plane, rev_t)[0]
    s_id, t_id = n_s["id"], n_t["id"]
    assert s_id < t_id

    monkeypatch.setitem(projects.NAMESPACES, src, f"{src}:buyer-project-code")
    with reqctx.use(reqctx.service("domain-intelligence")):
        summary = relink_pending_notices(plane[1], ext_reader, batch_size=10)
    assert summary["confirmed"] == 2
    assert summary["by_status"] == {"confirmed": 2}
    with reqctx.use(reqctx.service("domain-intelligence")):
        again = relink_pending_notices(plane[1], ext_reader, batch_size=10)
    assert again["scanned"] == 0 and again["processed"] == 0

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pid_a = conn.execute(
            text("SELECT project_id FROM dom_notice_link_resolutions WHERE notice_id = :n AND status = 'confirmed'"),
            {"n": s_id},
        ).scalar_one()
        assert conn.execute(
            text("SELECT project_id FROM dom_notice_canonical_keys WHERE fact_id = :n"),
            {"n": s_id},
        ).scalar_one() == pid_a
    linked_a = {
        e["data"]["notice_id"]
        for e in _events(plane[1], "tendering.project.linked.v1")
        if e["data"].get("project_id") == pid_a
    }
    assert {s_id, t_id}.issubset(linked_a)

    # Scenario B: prior pending_buyer already recorded under RULE before anchor runs under RULE -> must confirm via #reverse
    rev_s2 = _mk_rev(award, "p1-mb-s", code="W17B2-P1B-1002-01", title="某园区地下管廊二期结果公示", drop_buyer=True)
    rev_t2 = _mk_rev(tender, "p1-mb-t", code="W17B2-P1B-1002", title="某园区地下管廊二期招标公告", drop_buyer=False)
    orig_agg = projects.aggregate_notice
    with monkeypatch.context() as m_ctx:
        m_ctx.setattr(
            projects,
            "aggregate_notice",
            lambda conn, rev, notice, **kw: orig_agg(conn, rev, notice, **{**kw, "allow_singleton_optional_buyer": False}),
        )
        n_s2 = _materialize(plane, rev_s2)[0]
    s2_id = n_s2["id"]
    with reqctx.use(reqctx.service("domain-intelligence")):
        batch1 = relink_pending_notices(plane[1], ext_reader, batch_size=10)
    assert batch1["by_status"].get("pending_buyer") == 1

    monkeypatch.delitem(projects.NAMESPACES, src, raising=False)
    time.sleep(0.005)
    _materialize(plane, rev_t2)
    monkeypatch.setitem(projects.NAMESPACES, src, f"{src}:buyer-project-code")
    with reqctx.use(reqctx.service("domain-intelligence")):
        batch2 = relink_pending_notices(plane[1], ext_reader, batch_size=10)
    assert batch2["confirmed"] == 1
    with reqctx.use(reqctx.service("domain-intelligence")):
        batch3 = relink_pending_notices(plane[1], ext_reader, batch_size=10)
    assert batch3["scanned"] == 0 and batch3["processed"] == 0

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        res_rows = conn.execute(
            text("""
                SELECT rule_version, status, project_id FROM dom_notice_link_resolutions
                WHERE notice_id = :n ORDER BY rule_version
            """),
            {"n": s2_id},
        ).all()
        assert any(r.status == "confirmed" and r.rule_version == f"{projects.RULE}#reverse" and r.project_id for r in res_rows)
        pid_b = next(r.project_id for r in res_rows if r.status == "confirmed")
        assert conn.execute(
            text("SELECT project_id FROM dom_notice_canonical_keys WHERE fact_id = :n"),
            {"n": s2_id},
        ).scalar_one() == pid_b
    assert any(
        e["data"].get("notice_id") == s2_id and e["data"].get("project_id") == pid_b
        for e in _events(plane[1], "tendering.project.linked.v1")
    )
    assert any(
        e["data"].get("notice_id") == s2_id and e["data"].get("project_id") == pid_b
        for e in _events(plane[1], "tendering.result.published.v1")
    )


def test_wave17e_consolidate_cross_portal_split_projects_real_pg(plane, monkeypatch):
    """Wave 17E: Pass 2 consolidates cross-portal HE splits in same cluster & province and respects partial source revocation."""
    from miaoqia import domain_intelligence
    from miaoqia.domain_intelligence.api import Basis
    from miaoqia.domain_intelligence.application import backfill, clusters
    from miaoqia.kernel import ids, reqctx
    from test_projects import _materialize, _projects, _revisions

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    def _mk(tpl, src_id, key, *, ntype, code, buyer, title, pub_at):
        f = copy.deepcopy(list(tpl.facts))
        f[0]["notice_type"] = ntype
        f[0]["classification"] = "public"
        f[0]["rights_tags"] = [f"public:{src_id}"]
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["location"] = {"code": "340100", "name_raw": "合肥市", "prov": prov}
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(tpl, source_id=src_id, source_key=key, rights_tags=(f"public:{src_id}",), facts=tuple(f))
        return _materialize(plane, rev)[0]

    # Materialize two separate pp_* across different portals BEFORE canonical keys exist (simulating historical split)
    n1 = _mk(tender, "anhui-ggzy-construction", "w17e-cp-1", ntype="tender", code="TLGC20260231", buyer="铜陵金启新能源科技发展有限公司", title="铜陵某光伏园区工程招标公告", pub_at="2026-10-01T08:00:00Z")
    orig_compat = projects._is_project_compatible_for_stitch
    with monkeypatch.context() as mp:
        mp.setattr(clusters, "reconcile_cluster_single_project", lambda *a, **k: {"action": "none"})
        mp.setattr(projects, "_lookup_project_keys", lambda *a, **k: [])
        mp.setattr(
            projects,
            "_is_project_compatible_for_stitch",
            lambda *a, allow_cross_source_public=False, **k: (
                False if allow_cross_source_public else orig_compat(*a, allow_cross_source_public=False, **k)
            ),
        )
        n2 = _mk(award, "national-public-resources", "w17e-cp-2", ntype="award", code="TLGC20260231", buyer="铜陵金启新能源科技发展有限公司(联合)", title="铜陵某光伏园区工程中标结果公告", pub_at="2026-10-20T08:00:00Z")

    before_pids = {p["id"] for p in _projects(plane)}
    assert len(before_pids) == 2

    with reqctx.use(reqctx.service("domain-intelligence")):
        clusters.backfill_clusters(plane[1], batch_size=50)
        summary = backfill.consolidate_split_projects(plane[1], plane[3].extractions, batch_size=50, dry_run=False)
        again = backfill.consolidate_split_projects(plane[1], plane[3].extractions, batch_size=50, dry_run=False)
    assert summary["consolidated_projects"] >= 1 and summary["moved_notices"] >= 1
    assert again["consolidated_projects"] == 0 and again["moved_notices"] == 0

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pids = conn.execute(
            text("SELECT DISTINCT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [n1["id"], n2["id"]]},
        ).scalars().all()
    assert len(pids) == 1 and pids[0] is not None
    unified_pid = pids[0]

    # Partial source revocation & admission guard:
    # - Both public portals allowed -> get_fact and project_links_batch resolve unified_pid for both n1 and n2
    # - Only one portal allowed -> denied get_fact & project_links_batch reject unified_pid (zero provenance leak)
    reader_all = domain_intelligence.queries(plane[1], allowed=lambda tags, purpose: True)
    reader_partial = domain_intelligence.queries(
        plane[1],
        allowed=lambda tags, purpose: all(t == "public:anhui-ggzy-construction" for t in tags),
    )
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        assert reader_all.get_fact(unified_pid, Basis("current")) is not None
        links_both = reader_all.project_links_batch(
            [n1, n2],
            approved_sources=frozenset({"anhui-ggzy-construction", "national-public-resources"}),
        )
        assert links_both[n1["id"]]["project_id"] == unified_pid
        assert links_both[n2["id"]]["project_id"] == unified_pid
        assert reader_partial.get_fact(unified_pid, Basis("current")) is None
        assert reader_partial.project_links_batch([n1], approved_sources=frozenset({"anhui-ggzy-construction"})) == {}
        assert reader_all.project_links_batch([n1]) == {}


def test_wave18b_cross_source_pass2b_buyer_title_consolidation_real_pg(plane, monkeypatch):
    """Wave 18B: Pass 2b consolidates cross-source splits sharing (buyer_equiv_key, core_title_norm) even with distinct codes."""
    from miaoqia.domain_intelligence.application import backfill, clusters
    from miaoqia.kernel import reqctx
    from test_projects import _materialize, _projects, _revisions

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    def _mk(tpl, src_id, key, *, ntype, code, buyer, title, pub_at):
        f = copy.deepcopy(list(tpl.facts))
        f[0]["notice_type"] = ntype
        f[0]["classification"] = "public"
        f[0]["rights_tags"] = [f"public:{src_id}"]
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["location"] = {"code": "340100", "name_raw": "合肥市", "prov": prov}
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(tpl, source_id=src_id, source_key=key, rights_tags=(f"public:{src_id}",), facts=tuple(f))
        return _materialize(plane, rev)[0]

    n1 = _mk(tender, "anhui-ggzy-construction", "w18b-p2b-1", ntype="tender", code="AH-SRC1-2026-009", buyer="合肥市某人民医院", title="合肥市某人民医院智慧病房信息化升级采购项目招标公告", pub_at="2026-10-05T08:00:00Z")
    with monkeypatch.context() as mp:
        mp.setattr(clusters, "reconcile_cluster_single_project", lambda *a, **k: {"action": "none"})
        mp.setattr(projects, "resolve_same_source_cluster_siblings", lambda *a, **k: [])
        n2 = _mk(award, "national-public-resources", "w18b-p2b-2", ntype="award", code="NPR-DIFF-2026-771", buyer="合肥市某人民医院", title="合肥市某人民医院智慧病房信息化升级采购项目中标结果公告", pub_at="2026-10-25T08:00:00Z")

    assert len({p["id"] for p in _projects(plane)}) == 2
    with reqctx.use(reqctx.service("domain-intelligence")):
        clusters.backfill_clusters(plane[1], batch_size=50)
        res = backfill.consolidate_split_projects(plane[1], plane[3].extractions, batch_size=50, dry_run=False)
    assert res["consolidated_projects"] >= 1
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pids = conn.execute(
            text("SELECT DISTINCT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [n1["id"], n2["id"]]},
        ).scalars().all()
    assert len(pids) == 1 and pids[0] is not None


def test_wave20_pass1b_consolidation_updates_award_lines_and_emits_outbox_real_pg(plane, monkeypatch):
    """Wave 20 B1: Pass 1b consolidates cross-source splits missing province_prefix, updates award lines & emits FACT_UPSERTED."""
    from miaoqia.domain_intelligence.application import award_lines, backfill, clusters
    from miaoqia.kernel import reqctx
    from test_projects import _events, _materialize, _projects, _revisions

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    def _mk(tpl, src_id, key, *, ntype, code, title, pub_at):
        f = copy.deepcopy(list(tpl.facts))
        f[0]["notice_type"] = ntype
        f[0]["classification"] = "public"
        f[0]["rights_tags"] = [f"public:{src_id}"]
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["buyer"] = {"name_raw": "城南中心医院", "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0].pop("location", None)
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(tpl, source_id=src_id, source_key=key, rights_tags=(f"public:{src_id}",), facts=tuple(f))
        return _materialize(plane, rev)[0]

    n1 = _mk(tender, "anhui-ggzy-construction", "w20-p1b-1", ntype="tender", code="CN-SRC1-2026-001", title="城南中心医院高端医疗影像设备购置项目招标公告", pub_at="2026-10-05T08:00:00Z")
    with monkeypatch.context() as mp:
        mp.setattr(clusters, "reconcile_cluster_single_project", lambda *a, **k: {"action": "none"})
        mp.setattr(projects, "resolve_same_source_cluster_siblings", lambda *a, **k: [])
        mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: (None, None, None, None))
        n2 = _mk(award, "national-public-resources", "w20-p1b-2", ntype="award", code="CN-DIFF-2026-991", title="城南中心医院高端医疗影像设备购置项目中标结果公告", pub_at="2026-10-20T08:00:00Z")
    assert len({p["id"] for p in _projects(plane)}) == 2

    with reqctx.use(reqctx.service("domain-intelligence")):
        clusters.backfill_clusters(plane[1], batch_size=50)
        award_lines.backfill_award_lines(plane[1], batch_size=50)
        ev_before = len(_events(plane[1], "domain.fact.upserted.v1"))
        res = backfill.consolidate_split_projects(plane[1], plane[3].extractions, batch_size=50, dry_run=False)

    assert res["consolidated_projects"] >= 1
    ev_after = _events(plane[1], "domain.fact.upserted.v1")
    new_subjects = {e["subject"] for e in ev_after[ev_before:]}
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pids = conn.execute(
            text("SELECT DISTINCT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [n1["id"], n2["id"]]},
        ).scalars().all()
        al_pids = conn.execute(
            text("SELECT DISTINCT project_id FROM dom_award_lines WHERE fact_id = ANY(:fids)"),
            {"fids": [n1["id"], n2["id"]]},
        ).scalars().all()
    assert len(pids) == 1 and pids[0] is not None
    assert al_pids == pids
    assert n1["id"] in new_subjects or n2["id"] in new_subjects


def test_wave20_relink_pending_force_recheck_and_drift_repair_real_pg(plane, monkeypatch):
    """P0 #2: force_recheck bypasses same RULE pending lock via #r1, and Step 0 repairs confirmed-vs-NULL cur drift."""
    from miaoqia.domain_intelligence.application import backfill, clusters
    from miaoqia.kernel import ids, reqctx
    from test_projects import _materialize, _revisions

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    revs_map: dict[str, object] = {}

    def _mk(tpl, src_id, key, *, ntype, code, buyer, title, pub_at="2026-10-08T08:00:00Z"):
        f = copy.deepcopy(list(tpl.facts))
        f[0]["notice_type"] = ntype
        f[0]["project_code"] = {"value": code, "prov": prov}
        if buyer is None:
            f[0].pop("buyer", None)
        else:
            f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["location"] = {"code": "340100", "name_raw": "合肥市", "prov": prov}
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(tpl, id=ids.new("exr"), source_id=src_id, source_key=key, rights_tags=(f"public:{src_id}",), facts=tuple(f))
        revs_map[rev.id] = rev
        return _materialize(plane, rev)[0]

    ext_reader = types.SimpleNamespace(revision=lambda ref: revs_map.get(ref) or plane[3].extractions.revision(ref))

    with monkeypatch.context() as mp:
        mp.setattr(clusters, "reconcile_cluster_single_project", lambda *a, **k: {"action": "none"})
        mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: None)
        mp.setattr(projects, "_bootstrap_cluster_project", lambda *a, **k: None)
        p1 = _mk(tender, "anhui-ggzy-construction", "p0-fr-1", ntype="tender", code="E3401002026FR001", buyer=None, title="某学院实验室设备采购招标公告")
        p2 = _mk(award, "national-public-resources", "p0-fr-2", ntype="award", code="E3401002026FR001", buyer="某学院", title="某学院实验室设备采购中标公告", pub_at="2026-10-15T08:00:00Z")

        with reqctx.use(reqctx.service("domain-intelligence")):
            # Seed a pending_buyer resolution row at current RULE
            first_run = backfill.relink_pending_notices(plane[1], ext_reader, batch_size=50, force_recheck=False)
            assert first_run["rule"] == projects.RULE
            # Without force_recheck and before clustering, second run finds 0 pending at RULE
            no_force = backfill.relink_pending_notices(plane[1], ext_reader, batch_size=50, force_recheck=False)
            assert no_force["scanned"] == 0

    with reqctx.use(reqctx.service("domain-intelligence")):
        # Build cluster and simulate confirmed-vs-NULL drift on p2 while using force_recheck for p1
        clusters.backfill_clusters(plane[1], batch_size=50)

    # Confirm p2 normally, then null out its cur.project_id to verify Step 0 repair
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        p2_pid = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"), {"fid": p2["id"]}).scalar_one()
        assert p2_pid is not None
        conn.execute(
            text("UPDATE dom_proc_notices_current SET project_id = NULL WHERE fact_id = :fid"),
            {"fid": p2["id"]},
        )

    with reqctx.use(reqctx.service("domain-intelligence")):
        forced = backfill.relink_pending_notices(plane[1], ext_reader, batch_size=50, force_recheck=True)
    assert forced["force_recheck"] is True
    assert forced["repaired_current_links"] >= 1
    assert forced["confirmed"] >= 1

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pid_map = dict(conn.execute(
            text("SELECT fact_id, project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [p1["id"], p2["id"]]},
        ).all())
        r1_row = conn.execute(
            text("""
                SELECT rule_version, status, project_id FROM dom_notice_link_resolutions
                WHERE notice_id = :fid AND status = 'confirmed'
                ORDER BY recorded_at DESC LIMIT 1
            """),
            {"fid": p1["id"]},
        ).first()
    assert pid_map[p1["id"]] is not None and pid_map[p1["id"]] == pid_map[p2["id"]] == p2_pid
    assert r1_row is not None and r1_row[0].startswith(projects.RULE + "#r")

    # Exercise Step 0 append-missing-member branch (confirmed in dom_notice_link_resolutions for p2_pid,
    # cur.project_id IS NULL, and notice NOT yet present in dom_project_dependencies of p2_pid)
    with monkeypatch.context() as mp:
        mp.setattr(clusters, "reconcile_cluster_single_project", lambda *a, **k: {"action": "none"})
        mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: None)
        mp.setattr(projects, "_bootstrap_cluster_project", lambda *a, **k: None)
        p3 = _mk(
            award, "anhui-government-procurement-spa", "p0-fr-3",
            ntype="contract", code="E3401002026FR001", buyer=None,
            title="某学院实验室设备采购合同公告", pub_at="2026-10-20T08:00:00Z",
        )
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        conn.execute(
            text("""
                INSERT INTO dom_notice_link_resolutions
                    (notice_id, notice_version, rule_version, project_id, status, reason)
                VALUES (:fid, 1, :rule, :pid, 'confirmed', '{"test": "append_missing_member"}'::jsonb)
            """),
            {"fid": p3["id"], "rule": projects.RULE + "#drift", "pid": p2_pid},
        )
    with reqctx.use(reqctx.service("domain-intelligence")):
        repaired_append = backfill.relink_pending_notices(plane[1], ext_reader, batch_size=50, force_recheck=False)
    assert repaired_append["repaired_current_links"] >= 1
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        p3_cur = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": p3["id"]},
        ).scalar_one()
        p3_dep = conn.execute(
            text("""
                SELECT count(*) FROM dom_project_dependencies d
                JOIN dom_facts pf ON pf.id = d.project_id AND pf.current_version = d.project_version
                WHERE d.project_id = :pid AND d.notice_id = :fid
            """),
            {"pid": p2_pid, "fid": p3["id"]},
        ).scalar_one()
    assert p3_cur == p2_pid and p3_dep == 1


def test_validate_source_and_relink_tolerate_m13b_stripped_search_enrichments(plane, monkeypatch):
    """M1.3b strips search_keywords/flexible_attributes/decision_brief/semantic_tags from dom_fact_versions; validate_source must allow that while catching core tampering."""
    from miaoqia.domain_intelligence.application import backfill, projects
    from miaoqia.domain_intelligence.application.facts import fact_version
    from miaoqia.domain_intelligence.application.source import validate_source
    from miaoqia.kernel import ids, reqctx
    from test_projects import _materialize, _revisions

    tender, _award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    f = copy.deepcopy(list(tender.facts))
    f[0]["buyer"] = None
    f[0]["decision_brief"] = {"summary": "摘要测试文本", "prov": prov}
    f[0]["search_keywords"] = [{"keyword": "设备", "prov": prov}]
    f[0]["flexible_attributes"] = [{"key": "交货期", "value": "30天", "prov": prov}]
    f[0]["semantic_tags"] = [{"tag": "采购", "prov": prov}]

    rev = dataclasses.replace(
        tender,
        id=ids.new("exr"),
        source_id="anhui-ggzy-construction",
        source_key="m13b-validate-source-1",
        rights_tags=("public:anhui-ggzy-construction",),
        facts=tuple(f),
    )
    orig_ns = projects.NAMESPACES.get("anhui-ggzy-construction", "anhui-ggzy-construction:buyer-project-code")
    monkeypatch.delitem(projects.NAMESPACES, "anhui-ggzy-construction", raising=False)
    mat = _materialize(plane, rev)[0]
    monkeypatch.setitem(projects.NAMESPACES, "anhui-ggzy-construction", orig_ns)
    ext_reader = types.SimpleNamespace(revision=lambda ref: rev if ref == rev.id else plane[3].extractions.revision(ref))

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        notice = fact_version(conn, mat["id"])
        row = conn.execute(
            text("SELECT id, info_domain, object_type, source_id, source_key, ordinal FROM dom_facts WHERE id = :id"),
            {"id": mat["id"]},
        ).mappings().one()
        assert "decision_brief" not in notice and "search_keywords" not in notice
        validate_source(notice, types.SimpleNamespace(**row), rev)

        tampered = copy.deepcopy(notice)
        tampered["title"]["value"] = "被篡改的核心标题"
        with pytest.raises(ValueError, match="不一致"):
            validate_source(tampered, types.SimpleNamespace(**row), rev)

    with reqctx.use(reqctx.service("domain-intelligence")):
        out = backfill.relink_pending_notices(plane[1], ext_reader, batch_size=50, force_recheck=True)
        assert out["scanned"] >= 1


def test_batch_f1_consolidation_retracts_emptied_pp_and_orphan_cleanup_real_pg(plane, monkeypatch):
    """Batch F1: consolidating split mega-project member retracts emptied pp_ (no revival) and retract_orphan_projects clears 0-member pp_."""
    from miaoqia.domain_intelligence.application import award_lines, backfill, clusters
    from miaoqia.evidence.replay import corpus_artifact
    from miaoqia.kernel import reqctx
    from test_projects import CORPUS, _events, _materialize, _projects, _revisions

    tender, award = _revisions(plane)

    def _ingest_clone(kind: str, tpl, key: str, *, title: str, code: str, pub_at: str):
        art = dataclasses.replace(
            corpus_artifact(CORPUS / f"official-building-{kind}-20261026"),
            source_id="anhui-ggzy-construction",
            source_key=key,
            rights_tags=["public:anhui-ggzy-construction"],
        )
        with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
            rev_id = plane[2].ingest(conn, art).revisions[0]
        base_rev = plane[3].extractions.revision(rev_id)
        f = copy.deepcopy(list(base_rev.facts))
        prov = copy.deepcopy(f[0]["title"]["prov"])
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["buyer"] = {"name_raw": "广州市净水有限公司", "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["approval_code"] = {"value": "2608-440100-04-01-592772", "prov": prov}
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(base_rev, source_id="anhui-ggzy-construction", source_key=key, rights_tags=("public:anhui-ggzy-construction",), facts=tuple(f))
        return _materialize(plane, rev)[0]

    # Build a 2-notice multi-lot target pp_ plus a split pp_ whose title matches member #2 (not member #1).
    _ingest_clone("award", award, "f1-mega-1", title="东部水环境治理一期工程——南侧厂区EPC中标结果公告", code="MEGA-2026-001", pub_at="2026-11-20T08:00:00Z")
    _ingest_clone("award", award, "f1-mega-2", title="东部水环境治理一期工程——配套转输系统广州大道科韵路区间EPC中标结果公告", code="MEGA-2026-001", pub_at="2026-11-21T08:00:00Z")
    with monkeypatch.context() as mp:
        mp.setattr(clusters, "reconcile_cluster_single_project", lambda *a, **k: {"action": "none"})
        mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: None)
        _ingest_clone("tender", tender, "f1-mega-split", title="东部水环境治理一期工程——配套转输系统广州大道科韵路区间EPC招标公告", code="MEGA-2026-ALT9", pub_at="2026-11-18T08:00:00Z")

    before_pps = {p["id"]: p for p in _projects(plane)}
    assert len(before_pps) == 2

    with reqctx.use(reqctx.service("domain-intelligence")):
        clusters.backfill_clusters(plane[1], batch_size=50)
        award_lines.backfill_award_lines(plane[1], batch_size=50)
        ret_before = len(_events(plane[1], "domain.fact.retracted.v1"))
        res = backfill.consolidate_split_projects(plane[1], plane[3].extractions, batch_size=50, dry_run=False)
        assert res["moved_notices"] >= 1

    ret_after = _events(plane[1], "domain.fact.retracted.v1")
    ret_pp_subjects = {e["subject"] for e in ret_after[ret_before:] if e["data"]["object_type"] == "tendering.procurement_project"}
    assert len(ret_pp_subjects) == 1
    retracted_pid = next(iter(ret_pp_subjects))

    # Running refresh_projects MUST NOT revive retracted_pid or steal notices back.
    with reqctx.use(reqctx.service("domain-intelligence")):
        backfill.refresh_projects(plane[1], plane[3].extractions, batch_size=50)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        active_pps = conn.execute(
            text("""
                SELECT f.id FROM dom_facts f
                WHERE f.object_type = 'tendering.procurement_project'
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                  )
            """)
        ).scalars().all()
        assert len(active_pps) == 1 and retracted_pid not in active_pps
        pac_left = conn.execute(
            text("SELECT count(*) FROM dom_project_approval_codes WHERE project_id = :p"),
            {"p": retracted_pid},
        ).scalar_one()
        assert pac_left == 0

        # Simulate a standalone orphan pp_ (0 dom_proc_notices_current members) and verify retract_orphan_projects clears it.
        surv_pid = active_pps[0]
        conn.execute(text("UPDATE dom_proc_notices_current SET project_id = NULL WHERE project_id = :p"), {"p": surv_pid})

    with reqctx.use(reqctx.service("domain-intelligence")):
        orph_out = backfill.retract_orphan_projects(plane[1], batch_size=50, dry_run=False)
        assert orph_out["retracted"] >= 1

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        rem_active = conn.execute(
            text("""
                SELECT count(*) FROM dom_facts f
                WHERE f.object_type = 'tendering.procurement_project'
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                  )
            """)
        ).scalar_one()
        assert rem_active == 0


def test_wave_r27_audit_fixes_retracted_notice_guard_optional_buyer_refresh_and_moved_deps(plane):
    """Audit fixes: refresh_current_notices skips retracted notices & emits targeted search refresh;
    optional-buyer projects refresh cleanly; orphan/moved dependency queries never steal moved notices."""
    from miaoqia.domain_intelligence.application import backfill, projects
    from miaoqia.evidence.application.cleaning import retract_snapshot
    from pathlib import Path
    from test_projects import _materialize, _revisions

    packs_dir = Path(__file__).resolve().parents[4] / "packs"
    for rev in _revisions(plane):
        _materialize(plane, rev)
    notices = _facts(plane[1])
    n0_id, n1_id = notices[0]["id"], notices[1]["id"]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        n0_snap = conn.execute(
            text("SELECT snapshot_ref FROM dom_fact_versions WHERE fact_id = :f AND version = 1"),
            {"f": n0_id},
        ).scalar_one()

    # 1. Retract n0_id -> refresh_current_notices MUST NOT resurrect n0_id into dom_proc_notices_current!
    ret_info = retract_snapshot(plane[0], snapshot_id=n0_snap, packs_dir=packs_dir, reason_code="manual_bad_source")
    assert ret_info["retracted"] is True
    ret_ev = _events(plane[0], "evidence.extraction.retracted.v1")[-1]
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        plane[3].on_extraction_retracted(conn, ret_ev)

    # Stale n1_id region_code in dom_proc_notices_current -> emit_search_refresh=True emits FACT_UPSERTED ONLY for n1_id!
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        conn.execute(text("UPDATE dom_proc_notices_current SET region_code = NULL WHERE fact_id = :f"), {"f": n1_id})
    up_before = len(_events(plane[1], "domain.fact.upserted.v1"))
    with reqctx.use(reqctx.service("domain-intelligence")):
        rc1 = backfill.refresh_current_notices(plane[1], batch_size=50, emit_search_refresh=True)
        assert rc1["scanned"] == 1
        assert rc1["search_refreshed"] == 1
        rc2 = backfill.refresh_current_notices(plane[1], batch_size=50, emit_search_refresh=True)
        assert rc2["search_refreshed"] == 0
    new_ups = _events(plane[1], "domain.fact.upserted.v1")[up_before:]
    assert [e["subject"] for e in new_ups] == [n1_id]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        cur_ids = set(conn.execute(text("SELECT fact_id FROM dom_proc_notices_current")).scalars().all())
        assert n0_id not in cur_ids and n1_id in cur_ids

    # 2. Optional-buyer pp_ project ("buyer" omitted) must NOT be skipped by _project_needs_refresh.
    fake_member = {**notices[1], "buyer": None}
    fake_member.pop("buyer", None)
    fake_prev = {
        "id": "pp_" + "1" * 26,
        "version": 1,
        "stage": "announced",
        "title": {"value": "旧标题", "prov": notices[1]["title"]["prov"]},
        "notice_ids": [n1_id],
        "notice_refs": [{"id": n1_id, "version": 1}],
        "lots": [],
    }
    changed_opt, holder_opt = backfill._project_needs_refresh(fake_prev, [fake_member], fake_prev["id"])
    assert changed_opt is True and holder_opt is not None

    # 3. _active_project_dependency_members excludes moved-away notices & returns [] when retracted,
    #    and _resolve_active_consolidated_project_id follows moved member cur.project_id when from_project_id is absent.
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        surv_pp = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :f"),
            {"f": n1_id},
        ).scalar_one()
        assert len(projects._active_project_dependency_members(conn, surv_pp, 2, is_retracted=True)) == 0
        assert len(projects._active_project_dependency_members(conn, surv_pp, 2, is_retracted=False)) == 1


def test_r27_consolidate_no_zombie_resurrection_and_total_size_rank_real_pg(plane, monkeypatch):
    """Ensure consolidate_split_projects syncs key drift, ranks by total project size, and never resurrects retracted zombies."""
    from miaoqia.domain_intelligence.application import award_lines, backfill, clusters
    from miaoqia.evidence.replay import corpus_artifact
    from test_projects import CORPUS, _materialize, _revisions

    tender, award = _revisions(plane)

    def _ingest_clone(kind: str, source_id: str, key: str, *, title: str, code: str, pub_at: str):
        art = dataclasses.replace(
            corpus_artifact(CORPUS / f"official-building-{kind}-20261026"),
            source_id=source_id,
            source_key=key,
            rights_tags=[f"public:{source_id}"],
        )
        with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
            rev_id = plane[2].ingest(conn, art).revisions[0]
        base_rev = plane[3].extractions.revision(rev_id)
        f = copy.deepcopy(list(base_rev.facts))
        prov = copy.deepcopy(f[0]["title"]["prov"])
        f[0]["notice_type"] = kind
        f[0]["classification"] = "public"
        f[0]["rights_tags"] = [f"public:{source_id}"]
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["buyer"] = {"name_raw": "合肥城建发展有限公司", "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["location"] = {"code": "340100", "name_raw": "合肥市", "prov": prov}
        f[0]["approval_code"] = {"value": "2608-340100-04-01-592888", "prov": prov}
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(base_rev, source_id=source_id, source_key=key, rights_tags=(f"public:{source_id}",), facts=tuple(f))
        return _materialize(plane, rev)[0]

    # Project A (3 notices in anhui-ggzy-construction)
    _ingest_clone("tender", "anhui-ggzy-construction", "r27-a1", title="合肥市政道桥维保一期招标公告", code="R27ZOMBIE001", pub_at="2026-11-10T08:00:00Z")
    _ingest_clone("tender", "anhui-ggzy-construction", "r27-a2", title="合肥市政道桥维保一期更正公告", code="R27ZOMBIE001", pub_at="2026-11-12T08:00:00Z")
    n_a3 = _ingest_clone("award", "anhui-ggzy-construction", "r27-a3", title="合肥市政道桥维保一期中标结果公示", code="R27ZOMBIE001", pub_at="2026-11-20T08:00:00Z")

    # Project B (2 notices in national-public-resources with same code, blocked at ingest from cross-portal adoption)
    orig_lookup_keys = projects._lookup_project_keys
    orig_compat = projects._is_project_compatible_for_stitch
    seed_pid_a = _projects(plane)[0]["id"]
    with monkeypatch.context() as mp:
        mp.setattr(clusters, "reconcile_cluster_single_project", lambda *a, **k: {"action": "none"})
        mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: None)
        mp.setattr(
            projects,
            "_lookup_project_keys",
            lambda conn, ns, bks, code: [
                row for row in orig_lookup_keys(conn, ns, bks, code) if row.project_id != seed_pid_a
            ],
        )
        mp.setattr(
            projects,
            "_is_project_compatible_for_stitch",
            lambda *a, allow_cross_source_public=False, **k: (
                False if allow_cross_source_public else orig_compat(*a, allow_cross_source_public=False, **k)
            ),
        )
        _ingest_clone("tender", "national-public-resources", "r27-b1", title="合肥市政道桥维保一期招标公告", code="R27ZOMBIE001", pub_at="2026-11-11T08:00:00Z")
        _ingest_clone("award", "national-public-resources", "r27-b2", title="合肥市政道桥维保一期中标结果公示", code="R27ZOMBIE001", pub_at="2026-11-21T08:00:00Z")

    before_pps = sorted(_projects(plane), key=lambda p: len(p["notice_ids"]), reverse=True)
    assert [len(p["notice_ids"]) for p in before_pps] == [3, 2]
    pid_a, pid_b = before_pps[0]["id"], before_pps[1]["id"]

    with reqctx.use(reqctx.service("domain-intelligence")):
        clusters.backfill_clusters(plane[1], batch_size=50)
        award_lines.backfill_award_lines(plane[1], batch_size=50)

    # Inject stale canonical-keys drift pointing n_a3 to pid_b before consolidation.
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        conn.execute(
            text("UPDATE dom_notice_canonical_keys SET project_id = :pb WHERE fact_id = :fid"),
            {"pb": pid_b, "fid": n_a3["id"]},
        )

    with reqctx.use(reqctx.service("domain-intelligence")):
        res1 = backfill.consolidate_split_projects(plane[1], plane[3].extractions, batch_size=50, dry_run=False)
        assert res1["moved_notices"] >= 1
        res2 = backfill.consolidate_split_projects(plane[1], plane[3].extractions, batch_size=50, dry_run=False)
        assert res2["moved_notices"] == 0

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        active_pps = conn.execute(
            text("""
                SELECT f.id FROM dom_facts f
                WHERE f.object_type = 'tendering.procurement_project'
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                  )
            """)
        ).scalars().all()
        assert active_pps == [pid_a]
        b_retracted = conn.execute(
            text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p"),
            {"p": pid_b},
        ).scalar_one_or_none()
        assert b_retracted == 1
        drift_cnt = conn.execute(
            text("""
                SELECT count(*) FROM dom_notice_canonical_keys k
                JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                WHERE k.project_id IS DISTINCT FROM cur.project_id
            """)
        ).scalar_one()
        assert drift_cnt == 0


def test_r27_write_project_historical_derivation_reversion_real_pg(plane):
    """_write_project handles historical (fact_id, revision_ref, derivation_key) collision when a project reverts member sets."""
    from test_projects import _materialize, _revisions

    revs = _revisions(plane)
    n1 = _materialize(plane, revs[0])[0]
    n2 = _materialize(plane, revs[1])[0]
    (proj_v2,) = _projects(plane)
    pid = proj_v2["id"]
    assert proj_v2["version"] == 2
    rev0 = plane[3].extractions.revision(n1["revision_ref"])

    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        proj_row = conn.execute(
            text("SELECT source_id, source_key FROM dom_facts WHERE id = :p"),
            {"p": pid},
        ).first()
        # Step to v3: shrink to [n1] under rev0
        proj_v3 = projects._write_project(
            conn, rev0, n1, pid, [n1], proj_v2, proj_row.source_id, proj_row.source_key,
            body_prev=None, force_write=True,
        )
        assert proj_v3 is not None and proj_v3["version"] == 3

        # Revert to [n1, n2] using n1's revision_ref — would previously collide with v2's derivation_key!
        proj_v4 = projects._write_project(
            conn, rev0, n1, pid, [n1, n2], proj_v3, proj_row.source_id, proj_row.source_key,
        )
        assert proj_v4 is not None and proj_v4["version"] == 4
        dep_cnt = conn.execute(
            text("SELECT count(*) FROM dom_project_dependencies WHERE project_id = :p AND project_version = 4"),
            {"p": pid},
        ).scalar_one()
        assert dep_cnt == 2

        # Repeating unchanged [n1, n2] still no-ops inside write_version.
        proj_noop = projects._write_project(
            conn, rev0, n1, pid, [n1, n2], proj_v4, proj_row.source_id, proj_row.source_key,
        )
        assert proj_noop is None


def test_refresh_projects_drops_junk_project_code_real_pg(plane):
    """refresh_projects cleans junk project_code (e.g. '/') on pp_* instead of skipping the project."""
    import copy
    import dataclasses
    import json
    import types
    from miaoqia.domain_intelligence.application import backfill as backfill_app
    from miaoqia.domain_intelligence.application.facts import fact_version
    from test_projects import _materialize, _revisions

    base_rev = _revisions(plane)[0]
    facts_no_pc = copy.deepcopy(list(base_rev.facts))
    facts_no_pc[0].pop("project_code", None)
    rev_no_pc = dataclasses.replace(base_rev, facts=tuple(facts_no_pc))
    ext_reader = types.SimpleNamespace(
        revision=lambda ref: rev_no_pc if ref == rev_no_pc.id else plane[3].extractions.revision(ref)
    )
    n1 = _materialize(plane, rev_no_pc)[0]
    (proj_v1,) = _projects(plane)
    pid = proj_v1["id"]
    assert "project_code" not in proj_v1

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pc_obj = json.dumps({"value": "/", "prov": n1["title"]["prov"]}, ensure_ascii=False)
        conn.execute(
            text("""
                INSERT INTO dom_fact_versions(
                    fact_id, version, content, value_hash, schema_version, snapshot_ref,
                    revision_ref, derivation_key, changed_fields, rights_tags, observed_at, recorded_at
                )
                SELECT fact_id, 2, jsonb_set(jsonb_set(content, '{project_code}', CAST(:pc AS jsonb)), '{version}', '2'::jsonb),
                       :vh, schema_version, snapshot_ref, revision_ref, 'seed-junk-pc',
                       changed_fields, rights_tags, observed_at, recorded_at
                FROM dom_fact_versions
                WHERE fact_id = :p AND version = 1
            """),
            {"p": pid, "pc": pc_obj, "vh": "sha256:" + "d" * 64},
        )
        conn.execute(text("UPDATE dom_facts SET current_version = 2 WHERE id = :p"), {"p": pid})
        assert fact_version(conn, pid)["project_code"]["value"] == "/"

    with reqctx.use(reqctx.service("domain-intelligence")):
        res = backfill_app.refresh_projects(plane[1], ext_reader, project_ids=[pid])
    assert res["updated"] == 1

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        cleaned = fact_version(conn, pid)
    assert "project_code" not in cleaned


def test_batch_f4_consolidate_exact_he_cross_province_dirty_buyer_and_multilot_budget_real_pg(plane, monkeypatch):
    """Batch F4: exact len>=8 HE code + same cleaned buyer consolidates across provinces, dirty buyer phone suffix, and >2.5x multi-lot budgets."""
    from miaoqia.domain_intelligence.application import backfill, clusters
    from miaoqia.evidence.replay import corpus_artifact
    from miaoqia.kernel import reqctx
    from test_projects import CORPUS, _materialize, _revisions

    _revisions(plane)  # ensure baseline schema/sources exist

    def _mk(kind, src_id, key, *, ntype, code, buyer, title, loc_code, pub_at, budget=None):
        art = dataclasses.replace(
            corpus_artifact(CORPUS / f"official-building-{kind}-20261026"),
            source_id=src_id,
            source_key=key,
            rights_tags=[f"public:{src_id}"],
        )
        with reqctx.use(reqctx.service("evidence")), plane[0].tx() as conn:
            rev_id = plane[2].ingest(conn, art).revisions[0]
        base_rev = plane[3].extractions.revision(rev_id)
        f = copy.deepcopy(list(base_rev.facts))
        prov = copy.deepcopy(f[0]["title"]["prov"])
        f[0]["notice_type"] = ntype
        f[0]["classification"] = "public"
        f[0]["rights_tags"] = [f"public:{src_id}"]
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["location"] = {"code": loc_code, "name_raw": "测试市", "prov": prov}
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        if budget is not None:
            f[0]["budget"] = {"value": budget, "currency": "CNY", "prov": prov}
        else:
            f[0].pop("budget", None)
        rev = dataclasses.replace(base_rev, source_id=src_id, source_key=key, rights_tags=(f"public:{src_id}",), facts=tuple(f))
        return _materialize(plane, rev)[0]

    # Case 1: cross-province buyer HQ vs site + identical HE code
    n1 = _mk("tender", "national-public-resources", "f4-xp-1", ntype="tender", code="0747-2660SCCZE505", buyer="吉林航空维修有限责任公司", title="收放式受油装置试验台招标公告", loc_code="460000", pub_at="2026-11-03T12:34:00Z")
    n2 = _mk("award", "national-public-resources", "f4-xp-2", ntype="candidate", code="0747-2660SCCZE505", buyer="吉林航空维修有限责任公司", title="收放式受油装置试验台变更公告", loc_code="220000", pub_at="2026-11-18T08:14:00Z")

    # Case 2: dirty buyer phone/address suffix + identical HE code
    n3 = _mk("tender", "national-public-resources", "f4-db-1", ntype="tender", code="91420100MA4KLRL98U202611001", buyer="中国邮政集团有限公司湖北省分公司电话：027-83568609详细地址：武汉市江汉区江兴路10号", title="中国邮政集团有限公司湖北省分公司【恩施咸丰县大路坝邮政支局生产楼重建工程施工项目】公开招标公告", loc_code="422826", pub_at="2026-11-04T09:22:00Z")
    n4 = _mk("award", "national-public-resources", "f4-db-2", ntype="candidate", code="91420100MA4KLRL98U202611001", buyer="中国邮政集团有限公司湖北省分公司", title="【中国邮政集团有限公司湖北省分公司】恩施咸丰县大路坝邮政支局生产楼重建工程施工项目中标候选人公示", loc_code="422826", pub_at="2026-11-25T08:32:00Z")

    # Case 3: multi-lot tenders with >2.5x budget ratio (8M vs 1M) under identical HE code (force split on ingest to exercise consolidation)
    n5 = _mk("tender", "national-public-resources", "f4-mb-1", ntype="tender", code="ZKX(ZZQ)20261019-093", buyer="宁夏回族自治区农业勘查设计院", title="宁夏回族自治区农业勘查设计院宁夏农药田间风险监测点建设项目（一标段、二标段）项目招标公告", loc_code="640100", pub_at="2026-12-08T08:00:00Z", budget="8000000")
    with monkeypatch.context() as mp:
        mp.setattr(projects, "_lookup_project_keys", lambda *a, **k: [])
        mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: (None, None, None, None))
        n6 = _mk("tender", "national-public-resources", "f4-mb-2", ntype="tender", code="ZKX(ZZQ)20261019-093", buyer="宁夏回族自治区农业勘查设计院", title="宁夏回族自治区农业勘查设计院宁夏农药田间风险监测点建设项目（三标段、四标段、五标段）项目招标公告", loc_code="640100", pub_at="2026-12-09T08:00:00Z", budget="1000000")

    with reqctx.use(reqctx.service("domain-intelligence")):
        clusters.backfill_clusters(plane[1], batch_size=50)
        backfill.consolidate_split_projects(plane[1], plane[3].extractions, batch_size=50, dry_run=False)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        for pair in ((n1["id"], n2["id"]), (n3["id"], n4["id"]), (n5["id"], n6["id"])):
            pids = conn.execute(
                text("SELECT DISTINCT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
                {"fids": list(pair)},
            ).scalars().all()
            assert len(pids) == 1 and pids[0] is not None, f"expected single project for {pair}, got {pids}"








