"""冻结配对采购聚合：复用现有真实PostgreSQL plane，不另建测试基础设施。"""
import copy
import dataclasses
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import time

import pytest
from sqlalchemy import text

from miaoqia import domain_intelligence
from miaoqia.domain_intelligence.api import Basis
from miaoqia.domain_intelligence.application import projects
from miaoqia.evidence.replay import replay
from miaoqia.kernel import payloads, reqctx

from test_facts import CORPUS, _deliver, _events, _facts, plane  # noqa: F401


def _projects(plane):
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        return domain_intelligence.queries(plane[1], allowed=lambda tags, purpose: True).query_facts(
            "INF-PROC", projects.PROJECT_TYPE, Basis("current")).items


def _revisions(plane):
    replay(plane[0], plane[2], [CORPUS / f"official-building-{kind}-20261026" for kind in ("tender", "award")])
    return [plane[3].extractions.revision(e["data"]["revision_ref"])
            for e in _events(plane[0], "evidence.extraction.revised.v1")]


def _materialize(plane, revision):
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        return plane[3].materialize(conn, revision)


@pytest.mark.parametrize("reverse", [False, True])
def test_pair_links_without_lots_and_is_replay_idempotent(plane, reverse):
    revisions = _revisions(plane)
    if reverse:
        revisions.reverse()
    _materialize(plane, revisions[0])
    cutoff = datetime.now(timezone.utc)
    first = _projects(plane)[0]
    _materialize(plane, revisions[1])
    (project,) = _projects(plane)
    notices = _facts(plane[1])
    assert project["stage"] == "awarded" and project["lots"] == [] and project["version"] == 2
    assert set(project["notice_ids"]) == {n["id"] for n in notices}
    assert project["project_code"]["value"] == "XCXCG-2025-008"
    assert len(project["rights_tags"]) == 3
    assert all("project_id" not in n for n in notices)  # 不将当前关联写入固定公告
    events = sum((_events(plane[1], f"tendering.{name}.v1") for name in
                  ("notice.published", "project.linked", "project.stage_changed", "result.published")), [])
    expected = 6 if reverse else 7  # award先到时，后到tender不再改变阶段
    assert len(events) == expected
    by_id = {n["id"]: n for n in notices}
    for event in events:
        payloads.validator(event["type"], {}).validate(event["data"])
        assert event["data"]["fact_version"] == by_id[event["data"]["notice_id"]]["version"]
    (result,) = _events(plane[1], "tendering.result.published.v1")
    assert result["data"]["lot_ids"] == []
    for revision in revisions * 2:
        assert _materialize(plane, revision) == []
    assert _projects(plane) == (project,)
    assert len(_events(plane[1], "tendering.project.linked.v1")) == 2
    ctx = dataclasses.replace(reqctx.service("test"), purpose="object_page")
    with reqctx.use(ctx):
        reader = domain_intelligence.queries(plane[1], allowed=lambda tags, purpose: True)
        assert reader.get_fact(project["id"], Basis("known_at", cutoff)).fact == first
        assert reader.get_fact(project["id"], Basis("current"), version=1).fact == first
        # 任一依赖权利撤销，当前聚合不可见；不能选触发修订的较宽标签。
        denied = domain_intelligence.queries(plane[1], allowed=lambda tags, purpose:
                                            all(t != "corpus:official-building-tender-20261026" for t in tags))
        assert denied.get_fact(project["id"], Basis("current")) is None
        assert denied.query_facts("INF-PROC", projects.PROJECT_TYPE, Basis("current")).items == ()


@pytest.mark.parametrize("kind,expected", [("buyer", "confirmed"), ("missing_code", "confirmed"),
    ("missing_buyer", "confirmed"), ("conflict", "pending_conflicting_code"), ("namespace", "pending_namespace")])
def test_missing_and_conflicting_identity_never_merges(plane, kind, expected):
    tender, award = _revisions(plane)
    _materialize(plane, tender)
    facts = copy.deepcopy(list(award.facts))
    source = award.source_id
    if kind == "buyer":
        facts[0]["buyer"]["name_raw"] = "另一采购方"
    elif kind == "missing_code":
        facts[0].pop("project_code")
    elif kind == "missing_buyer":
        facts[0].pop("buyer")
    elif kind == "namespace":
        source = "unregistered-source"
    else:
        facts[0]["lots"][0]["project_code"] = {**facts[0]["project_code"], "value": "DIFFERENT-CODE"}
    notice = _materialize(plane, dataclasses.replace(award, facts=tuple(facts), source_id=source))[0]
    projects_ = _projects(plane)
    assert len(projects_) == (2 if kind == "buyer" else 1)
    if kind in ("missing_code", "missing_buyer"):
        # Paired same-source notices recover project linkage via Tier 2/3 stitching
        assert len(projects_[0]["notice_ids"]) == 2 and projects_[0]["lots"] == []
    else:
        assert all(len(p["notice_ids"]) == 1 and p["lots"] == [] for p in projects_)
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        status = conn.execute(text("SELECT status FROM dom_notice_links WHERE notice_id=:n"), {"n": notice["id"]}).scalar_one()
    assert status == expected


@pytest.mark.parametrize("kind,expected", [("short_title_missing_code", "pending_project_code"), ("missing_buyer", "pending_buyer")])
def test_standalone_missing_identity_stays_pending(plane, kind, expected):
    _, award = _revisions(plane)
    facts = copy.deepcopy(list(award.facts))
    if kind == "short_title_missing_code":
        facts[0].pop("project_code")
        facts[0]["title"]["value"] = "中标公告"
    else:
        facts[0].pop("buyer")
    notice = _materialize(plane, dataclasses.replace(award, facts=tuple(facts)))[0]
    assert _projects(plane) == ()
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        status = conn.execute(text("SELECT status FROM dom_notice_links WHERE notice_id=:n"), {"n": notice["id"]}).scalar_one()
    assert status == expected


def test_changed_notice_revision_keeps_old_aggregation_and_records_pending(plane):
    tender, award = _revisions(plane)
    first = _materialize(plane, tender)[0]
    _materialize(plane, award)
    project = _projects(plane)[0]
    facts = copy.deepcopy(list(tender.facts))
    facts[0]["project_code"]["value"] = "OTHER-CODE"
    changed = dataclasses.replace(tender, id="exr_" + "1" * 26, facts=tuple(facts))
    second = _materialize(plane, changed)[0]
    assert second["id"] == first["id"] and second["version"] == 2
    assert second["revision_ref"] == changed.id
    assert _projects(plane) == (project,)
    assert len(_events(plane[1], "tendering.notice.published.v1")) == 2
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        assert conn.execute(text("SELECT status FROM dom_notice_links WHERE notice_id=:n AND notice_version=2"),
                            {"n": first["id"]}).scalar_one() == "pending_revision"
        assert conn.execute(text("SELECT notice_version FROM dom_project_dependencies WHERE project_id=:p AND project_version=2 AND notice_id=:n"),
                            {"p": project["id"], "n": first["id"]}).scalar_one() == 1


def test_concurrent_pair_and_duplicate_deliveries_have_one_project(plane):
    revisions = _revisions(plane)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda r: _materialize(plane, r), revisions * 2))
    (project,) = _projects(plane)
    assert project["version"] == 2 and project["stage"] == "awarded"
    assert len(_events(plane[1], "tendering.notice.published.v1")) == 2
    assert len(_events(plane[1], "tendering.project.linked.v1")) == 2
    assert len(_events(plane[1], "tendering.result.published.v1")) == 1


def test_tendering_payload_failure_rolls_back_notice_project_links_and_outbox(plane, monkeypatch):
    revision = _revisions(plane)[0]
    actual_emit = projects._emit
    def fail(conn, name, notice, project_id, rights_tags, **extra):
        extra["to"] = None  # 真实契约校验拒绝阶段值；此时事实/依赖已经写入同一事务。
        return actual_emit(conn, name, notice, project_id, rights_tags, **extra)
    monkeypatch.setattr(projects, "_emit", fail)
    with pytest.raises(Exception, match="None is not of type"):
        _materialize(plane, revision)
    assert _facts(plane[1]) == [] and _projects(plane) == ()
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        for table in ("kernel_outbox", "dom_notice_links", "dom_project_keys", "dom_project_dependencies", "dom_fact_versions"):
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0


@pytest.mark.parametrize("change", ["uscc", "alias", "hyphen", "case"])
def test_identity_does_not_guess_buyer_alias_or_number_normalization(plane, change):
    tender, award = _revisions(plane)
    tf, af = copy.deepcopy(list(tender.facts)), copy.deepcopy(list(award.facts))
    if change == "uscc":
        # 同原名但明确异体不合并；不以同名覆盖显式身份。
        tf[0]["buyer"]["uscc"] = "91321283MADWT8A11R"
        af[0]["buyer"]["uscc"] = "91321283MADWT8A11X"
    elif change == "alias":
        af[0]["buyer"]["name_raw"] = "江山水务"
    elif change == "hyphen":
        af[0]["project_code"]["value"] = "XCXCG2025008"
    else:
        af[0]["project_code"]["value"] = "xcxcg-2025-008"
    _materialize(plane, dataclasses.replace(tender, facts=tuple(tf)))
    _materialize(plane, dataclasses.replace(award, facts=tuple(af)))
    assert len(_projects(plane)) == 2


def test_unlocked_namespaces_lifecycle_stages_and_v2_linking(plane):
    for sid in ("official-qzygjy", "anhui-ggzy-construction", "hunan-government-procurement", "ccgp-central-public-tenders"):
        assert sid in projects.NAMESPACES
    assert len(projects.NAMESPACES) >= 31

    assert projects.compute_project_stage([{"notice_type": "intent"}]) == "intent"
    assert projects.compute_project_stage([{"notice_type": "tender"}]) == "announced"
    assert projects.compute_project_stage([{"notice_type": "tender"}, {"notice_type": "amendment"}]) == "amended"
    assert projects.compute_project_stage([{"notice_type": "tender"}, {"notice_type": "candidate"}]) == "candidate_published"
    assert projects.compute_project_stage([{"notice_type": "tender"}, {"notice_type": "framework"}]) == "announced"
    assert projects.compute_project_stage([{"notice_type": "tender"}, {"notice_type": "failure"}]) == "failed"
    assert projects.compute_project_stage([{"notice_type": "tender"}, {"notice_type": "termination"}]) == "terminated"
    assert projects.compute_project_stage([{"notice_type": "tender"}, {"notice_type": "candidate"}, {"notice_type": "award"}]) == "awarded"
    assert projects.compute_project_stage([{"notice_type": "tender"}, {"notice_type": "award"}, {"notice_type": "contract"}]) == "contracted"
    assert projects.compute_project_stage([{"notice_type": "acceptance", "acceptance": {"result": "partial"}}]) == "partially_accepted"
    assert projects.compute_project_stage([{"notice_type": "acceptance", "acceptance": {"result": "failed"}}]) == "acceptance_failed"
    assert projects.compute_project_stage([{"notice_type": "acceptance", "acceptance": {"result": "passed"}}]) == "accepted"

    from miaoqia.kernel import ids
    from miaoqia.domain_intelligence.application import current_notices

    tender, _ = _revisions(plane)
    rev1 = copy.deepcopy(tender)
    facts1 = copy.deepcopy(list(rev1.facts))
    facts1[0].pop("project_code", None)
    rev1 = dataclasses.replace(rev1, id=ids.new("exr"), source_id="anhui-ggzy-construction", facts=tuple(facts1), rights_tags=("public:anhui-ggzy-construction",))
    _materialize(plane, rev1)
    projs_v1 = _projects(plane)
    assert len(projs_v1) == 1
    assert "project_code" not in projs_v1[0]
    assert projs_v1[0]["stage"] == "announced"

    [n1] = _facts(plane[1])
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        current_notices.upsert_proc_notice_current(conn, n1, source_id="anhui-ggzy-construction")

    facts2 = copy.deepcopy(list(tender.facts))
    rev2 = dataclasses.replace(tender, id=ids.new("exr"), source_id="anhui-ggzy-construction", facts=tuple(facts2), rights_tags=("public:anhui-ggzy-construction",))
    _materialize(plane, rev2)
    (project,) = _projects(plane)
    assert project["id"] == projs_v1[0]["id"]
    assert project["stage"] == "announced"
    assert project["notice_ids"] == [n1["id"]]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        cur = conn.execute(text("SELECT project_id, project_stage, project_notice_count FROM dom_proc_notices_current WHERE fact_id=:n"), {"n": n1["id"]}).first()
        assert tuple(cur) == (project["id"], "announced", 1)


def test_queries_project_links_batch_real_pg_and_provenance_guards(plane, monkeypatch):
    from miaoqia import domain_intelligence, evidence
    from miaoqia.domain_intelligence.application import current_notices
    from miaoqia.domain_intelligence.application.backfill import relink_pending_notices
    from miaoqia.evidence.replay import corpus_artifact
    from miaoqia.kernel import ids
    from test_facts import CORPUS

    def ingest_pub(sample, source_id, source_key, tags):
        art = dataclasses.replace(
            corpus_artifact(CORPUS / sample),
            source_id=source_id,
            source_key=source_key,
            rights_tags=list(tags),
        )
        with reqctx.use(reqctx.service("evidence-worker")), plane[0].tx() as conn:
            res = plane[2].ingest(conn, art)
        return plane[3].extractions.revision(res.revisions[0])

    # 1) dom_notice_link_resolutions confirmed link (tender materialized while unlinked) +
    #    dom_notice_links confirmed link (award materialized with NAMESPACES active).
    src = "official-qzygjy"
    rev_tender = ingest_pub("official-building-tender-20261026", src, "qry-tender-1", ("public:" + src,))
    rev_award = ingest_pub("official-building-award-20261026", src, "qry-award-1", ("public:" + src,))
    monkeypatch.delitem(projects.NAMESPACES, src, raising=False)
    _materialize(plane, rev_tender)
    monkeypatch.setitem(projects.NAMESPACES, src, f"{src}:buyer-project-code")
    _materialize(plane, rev_award)

    notices_v1 = {f["notice_type"]: f for f in _facts(plane[1]) if f["id"].startswith("ntc_")}
    n_tender_v1, n_award = notices_v1["tender"], notices_v1["award"]
    with reqctx.use(reqctx.service("domain-intelligence")):
        relink_pending_notices(plane[1], plane[3].extractions, batch_size=10)
    (p_pair,) = _projects(plane)

    # 2) Materialize v2 of n_tender (stays pending_revision in dom_notice_links, no v2 resolution row,
    #    keeps project_id in dom_proc_notices_current for fallback resolution).
    tender_v2_facts = copy.deepcopy(list(rev_tender.facts))
    tender_v2_facts[0]["title"]["value"] = "江山水务招标更正 v2"
    _materialize(plane, dataclasses.replace(rev_tender, id=ids.new("exr"), facts=tuple(tender_v2_facts)))
    n_tender_v2 = [f for f in _facts(plane[1]) if f["id"] == n_tender_v1["id"]][0]
    assert n_tender_v2["version"] == 2
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        current_notices.upsert_proc_notice_current(conn, n_tender_v2, source_id=src)

    # 3) Negative: mixed public rights (public classification, proj_rights not <= notice_rights) & restricted pp_*
    pub_tags = ("public:anhui-ggzy-construction",)
    mix_pub_facts = copy.deepcopy(list(rev_tender.facts))
    mix_pub_facts[0]["project_code"]["value"] = "MIX-PUB-001"
    _materialize(plane, dataclasses.replace(
        rev_tender, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="mix-pub-1", rights_tags=pub_tags, facts=tuple(mix_pub_facts),
    ))
    mix_extra_facts = copy.deepcopy(list(rev_award.facts))
    mix_extra_facts[0]["project_code"]["value"] = "MIX-PUB-001"
    _materialize(plane, dataclasses.replace(
        rev_award, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="mix-pub-2", rights_tags=(*pub_tags, "public:official-qzygjy"), facts=tuple(mix_extra_facts),
    ))
    n_mix_pub = [f for f in _facts(plane[1]) if f.get("project_code", {}).get("value") == "MIX-PUB-001" and len(f["rights_tags"]) == 1][0]

    nonpub_1 = copy.deepcopy(list(rev_tender.facts))
    nonpub_1[0]["project_code"]["value"] = "NONPUB-001"
    _materialize(plane, dataclasses.replace(
        rev_tender, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="nonpub-1", rights_tags=pub_tags, facts=tuple(nonpub_1),
    ))
    nonpub_2 = copy.deepcopy(list(rev_award.facts))
    nonpub_2[0]["project_code"]["value"] = "NONPUB-001"
    _materialize(plane, dataclasses.replace(
        rev_award, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="nonpub-2", rights_tags=(*pub_tags, "restricted:internal"), facts=tuple(nonpub_2),
    ))
    n_nonpub = [f for f in _facts(plane[1]) if f.get("project_code", {}).get("value") == "NONPUB-001" and len(f["rights_tags"]) == 1][0]

    query = domain_intelligence.queries(plane[1], provenance=evidence.source_requirements(plane[0]))
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        # Check dom_notice_links (n_award), dom_notice_link_resolutions (n_tender_v1), and negative guards
        links_v1 = query.project_links_batch([n_award, n_tender_v1, n_mix_pub, n_nonpub])
        assert links_v1 == {
            n_award["id"]: {
                "project_id": p_pair["id"],
                "stage": "awarded",
                "notice_count": 2,
                "project_region": "330881",
                "project_effective_amount_cny": 6000000.0,
            },
            n_tender_v1["id"]: {
                "project_id": p_pair["id"],
                "stage": "awarded",
                "notice_count": 2,
                "project_region": "330881",
                "project_effective_amount_cny": 6000000.0,
            },
        }
        # Check v2 fallback via dom_proc_notices_current when dom_proc_notices_current is synced
        links_v2 = query.project_links_batch([n_tender_v2])
        assert links_v2 == {
            n_tender_v2["id"]: {
                "project_id": p_pair["id"],
                "stage": "awarded",
                "notice_count": 2,
                "project_region": "330881",
                "project_effective_amount_cny": 6000000.0,
            },
        }


def test_queries_project_links_batch_same_source_cluster_sibling_fallback(plane, monkeypatch):
    from miaoqia import domain_intelligence, evidence
    from miaoqia.domain_intelligence.application import current_notices
    from miaoqia.evidence.replay import corpus_artifact
    from miaoqia.kernel import ids
    from test_facts import CORPUS

    def ingest_pub(sample, source_id, source_key):
        art = dataclasses.replace(
            corpus_artifact(CORPUS / sample),
            source_id=source_id,
            source_key=source_key,
            rights_tags=("public:" + source_id,),
        )
        with reqctx.use(reqctx.service("evidence-worker")), plane[0].tx() as conn:
            res = plane[2].ingest(conn, art)
        return plane[3].extractions.revision(res.revisions[0])

    src_a = "official-qzygjy"
    src_b = "anhui-ggzy-construction"
    rev_tender = ingest_pub("official-building-tender-20261026", src_a, "sib-tender-a")
    rev_award_same = ingest_pub("official-building-award-20261026", src_a, "sib-award-a")
    rev_award_other = ingest_pub("official-building-award-20261026", src_b, "sib-award-b")

    monkeypatch.setitem(projects.NAMESPACES, src_a, f"{src_a}:buyer-project-code")
    tender_facts = copy.deepcopy(list(rev_tender.facts))
    tender_facts[0]["project_code"]["value"] = "SIB-PP-01"
    _materialize(plane, dataclasses.replace(rev_tender, facts=tuple(tender_facts)))

    # Materialize awards without NAMESPACES so neither creates a direct confirmed dom_notice_links link.
    monkeypatch.delitem(projects.NAMESPACES, src_a, raising=False)
    monkeypatch.delitem(projects.NAMESPACES, src_b, raising=False)
    award_same_facts = copy.deepcopy(list(rev_award_same.facts))
    award_same_facts[0].pop("project_code", None)
    _materialize(plane, dataclasses.replace(rev_award_same, facts=tuple(award_same_facts)))

    award_other_facts = copy.deepcopy(list(rev_award_other.facts))
    award_other_facts[0].pop("project_code", None)
    _materialize(plane, dataclasses.replace(rev_award_other, facts=tuple(award_other_facts)))

    all_ntcs = [f for f in _facts(plane[1]) if f["id"].startswith("ntc_")]
    f_tender = [f for f in all_ntcs if f["notice_type"] == "tender"][0]
    f_award_same = [f for f in all_ntcs if f["notice_type"] == "award" and ("public:" + src_a) in f["rights_tags"]][0]
    f_award_other = [f for f in all_ntcs if f["notice_type"] == "award" and ("public:" + src_b) in f["rights_tags"]][0]
    (proj_a,) = _projects(plane)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        for fact in (f_tender, f_award_same, f_award_other):
            current_notices.upsert_proc_notice_current(conn, fact, source_id=fact["rights_tags"][0].split(":", 1)[1])
        cid = ids.new("pcl")
        conn.execute(
            text(
                "INSERT INTO dom_project_clusters(cluster_id, scope, province_prefix, member_count, cluster_stage) "
                "VALUES (:cid, 'construction', '33', 3, 'awarded')"
            ),
            {"cid": cid},
        )
        for fact, sid in ((f_tender, src_a), (f_award_same, src_a), (f_award_other, src_b)):
            conn.execute(
                text(
                    "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                    "VALUES (:cid, :fid, :sid, 1, 'test', 0.95) "
                    "ON CONFLICT (fact_id) DO UPDATE SET cluster_id = EXCLUDED.cluster_id, source_id = EXCLUDED.source_id"
                ),
                {"cid": cid, "fid": fact["id"], "sid": sid},
            )

    query = domain_intelligence.queries(plane[1], provenance=evidence.source_requirements(plane[0]))
    with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
        links = query.project_links_batch([f_award_same, f_award_other])
    assert f_award_same["id"] in links
    assert links[f_award_same["id"]]["project_id"] == proj_a["id"]
    assert f_award_other["id"] not in links


def test_identity_rejects_oversized_buyer_and_project_code_safely(plane):
    from miaoqia.kernel import ids

    tender, _ = _revisions(plane)
    # 1) Oversized noisy buyer paragraph (>256 UTF-8 bytes without USCC) -> pending_buyer, no btree index failure
    long_buyer_facts = copy.deepcopy(list(tender.facts))
    long_buyer_facts[0]["buyer"]["name_raw"] = "某采购单位" * 300
    _materialize(plane, dataclasses.replace(
        tender, id=ids.new("exr"), source_key="oversized-buyer", facts=tuple(long_buyer_facts),
    ))
    # 2) Oversized noisy project_code (>160 UTF-8 bytes) -> pending_project_code
    long_code_facts = copy.deepcopy(list(tender.facts))
    long_code_facts[0]["project_code"]["value"] = "CODE-" + "X" * 200
    _materialize(plane, dataclasses.replace(
        tender, id=ids.new("exr"), source_key="oversized-code", facts=tuple(long_code_facts),
    ))
    assert _projects(plane) == ()
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        statuses = conn.execute(text("""
            SELECT nl.status FROM dom_notice_links nl
            JOIN dom_facts f ON f.id = nl.notice_id
            ORDER BY f.source_key
        """)).scalars().all()
    assert statuses == ["pending_buyer", "pending_project_code"]


def test_wave1_junk_code_buyer_normalization_and_v2_stage_refresh(plane):
    from miaoqia.domain_intelligence.domain.notice_projection import is_junk_project_code
    from miaoqia.kernel import ids

    for junk in ("/", "无", "暂无", "TJ9", "__________", "123", "A-1", "见附件"):
        assert is_junk_project_code(junk) is True
    for valid in ("XCXCG-2025-008", "2026-001", "项目202601"):
        assert is_junk_project_code(valid) is False

    tender, award = _revisions(plane)

    # 1) Junk project_code ("/") is ignored -> mints clean title-fallback pp_* without storing "/".
    junk_facts = copy.deepcopy(list(tender.facts))
    junk_facts[0]["project_code"]["value"] = "/"
    _materialize(plane, dataclasses.replace(
        tender, id=ids.new("exr"), source_key="junk-slash", facts=tuple(junk_facts),
    ))
    (proj_junk,) = _projects(plane)
    assert "project_code" not in proj_junk
    assert proj_junk["stage"] == "announced"

    # 2) Same-source buyer whitespace + full/half-width parentheses normalize together, and v2 refreshes project stage.
    t_facts = copy.deepcopy(list(tender.facts))
    t_facts[0]["project_code"]["value"] = "W1-NORM-001"
    t_facts[0]["buyer"]["name_raw"] = " 宣城市  水务局 (本级) "
    _materialize(plane, dataclasses.replace(
        tender, id=ids.new("exr"), source_key="norm-pair-1", facts=tuple(t_facts),
    ))
    a_facts = copy.deepcopy(list(award.facts))
    a_facts[0]["project_code"]["value"] = "W1-NORM-001"
    a_facts[0]["buyer"]["name_raw"] = "宣城市 水务局 （本级）"
    _materialize(plane, dataclasses.replace(
        award, id=ids.new("exr"), source_id=tender.source_id, source_key="norm-pair-2", facts=tuple(a_facts),
    ))
    (proj_norm,) = [p for p in _projects(plane) if (p.get("project_code") or {}).get("value") == "W1-NORM-001"]
    assert proj_norm["stage"] == "awarded"
    assert len(proj_norm["notice_ids"]) == 2

    # 3) Single-notice v2 updating notice_type from tender -> award refreshes the project stage.
    v1_facts = copy.deepcopy(list(tender.facts))
    v1_facts[0]["project_code"]["value"] = "W1-V2-STAGE"
    _materialize(plane, dataclasses.replace(
        tender, id=ids.new("exr"), source_key="v2-stage-key", facts=tuple(v1_facts),
    ))
    (proj_v1,) = [p for p in _projects(plane) if (p.get("project_code") or {}).get("value") == "W1-V2-STAGE"]
    assert proj_v1["stage"] == "announced"

    v2_facts = copy.deepcopy(list(award.facts))
    v2_facts[0]["project_code"]["value"] = "W1-V2-STAGE"
    _materialize(plane, dataclasses.replace(
        award, id=ids.new("exr"), source_id=tender.source_id, source_key="v2-stage-key", facts=tuple(v2_facts),
    ))
    (proj_v2,) = [p for p in _projects(plane) if (p.get("project_code") or {}).get("value") == "W1-V2-STAGE"]
    assert proj_v2["id"] == proj_v1["id"]
    assert proj_v2["stage"] == "awarded"


def test_wave4a_chronological_stage_reopen_and_main_title_priority(plane):
    """Wave 4A: chronological 二次招标 re-opens terminated projects; main works beat 监理 titles."""
    from miaoqia.kernel import ids

    # 1. Pure compute_project_stage chronological re-opening tests (order-independent)
    term_m = {
        "id": "ntc_" + "1" * 26,
        "notice_type": "termination",
        "title": {"value": "某城市道路工程终止公告"},
        "published_at": {"value": "2026-10-15T08:00:00Z"},
    }
    rebid_m = {
        "id": "ntc_" + "2" * 26,
        "notice_type": "tender",
        "title": {"value": "某城市道路工程施工（二次招标）招标公告"},
        "published_at": {"value": "2026-10-20T08:00:00Z"},
    }
    same_day_rebid = {
        "id": "ntc_" + "3" * 26,
        "notice_type": "tender",
        "title": {"value": "某城市道路工程（二次）公开招标公告"},
        "published_at": {"value": "2026-10-15T08:00:00Z"},
    }
    assert projects.compute_project_stage([term_m, rebid_m]) == "announced"
    assert projects.compute_project_stage([rebid_m, term_m]) == "announced"
    assert projects.compute_project_stage([term_m, same_day_rebid]) == "announced"
    assert projects.compute_project_stage([
        term_m,
        rebid_m,
        {"id": "ntc_" + "4" * 26, "notice_type": "candidate", "title": {"value": "某城市道路工程（二次）候选人公示"}, "published_at": {"value": "2026-10-25T08:00:00Z"}},
    ]) == "candidate_published"
    # Earlier tender + later termination still stays terminated!
    old_tender = {
        "id": "ntc_" + "0" * 26,
        "notice_type": "tender",
        "title": {"value": "某城市道路工程招标公告"},
        "published_at": {"value": "2026-10-01T08:00:00Z"},
    }
    assert projects.compute_project_stage([old_tender, term_m]) == "terminated"

    # 2. Scope isolation: 监理 notice and 施工 notice sharing project_code materialize as 2 separate pp_* projects;
    #    meanwhile legacy already-merged members still keep main 施工 title ahead of ancillary 监理 in _build_project_body.
    tender, _ = _revisions(plane)
    sup_facts = copy.deepcopy(list(tender.facts))
    sup_facts[0]["project_code"]["value"] = "W4A-MAIN-TITLE"
    sup_facts[0]["title"]["value"] = "合肥市市政管网工程施工监理招标公告"
    main_facts = copy.deepcopy(list(tender.facts))
    main_facts[0]["project_code"]["value"] = "W4A-MAIN-TITLE"
    main_facts[0]["title"]["value"] = "合肥市市政管网工程施工招标公告"
    n_sup = _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w4a-sup", facts=tuple(sup_facts)))[0]
    n_main = _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w4a-main", facts=tuple(main_facts)))[0]
    w4a_projs = [p for p in _projects(plane) if p["project_code"]["value"] == "W4A-MAIN-TITLE"]
    assert len(w4a_projs) == 2
    assert {p["title"]["value"] for p in w4a_projs} == {
        "合肥市市政管网工程施工监理招标公告",
        "合肥市市政管网工程施工招标公告",
    }
    legacy_body = projects._build_project_body([n_sup, n_main], "pp_" + "L" * 26)
    assert legacy_body["title"]["value"] == "合肥市市政管网工程施工招标公告"


def test_wave4b_confirmed_project_lots_budget_location_and_round_isolation(plane):
    """Wave 4B: confirmed multi/named lots, placeholder rejection, round isolation, and project-level budget/location."""
    from miaoqia import evidence
    from miaoqia.contracts import models
    from miaoqia.domain_intelligence.application import backfill
    from miaoqia.kernel import ids

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    # 1) Placeholder lot names on single lot "1" stay empty lots == []
    ph_facts = copy.deepcopy(list(tender.facts))
    ph_facts[0]["project_code"]["value"] = "W4B-PLACEHOLDER"
    ph_facts[0]["lots"] = [{"lot_key": "1", "name": {"value": "默认标包", "prov": prov}}]
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w4b-ph", facts=tuple(ph_facts)))
    (ph_proj,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W4B-PLACEHOLDER"]
    assert ph_proj["lots"] == []

    # 2) Multi-lot tender + amendment + award merge into confirmed lots + project summary fields
    t_multi = copy.deepcopy(list(tender.facts))
    t_multi[0]["project_code"]["value"] = "W4B-MULTI-LOTS"
    t_multi[0]["title"]["value"] = "某市政道路工程施工招标公告"
    t_multi[0]["trading_system"] = "construction_bidding"
    t_multi[0]["method"] = "open_tender"
    t_multi[0]["procurement_category"] = "works"
    t_multi[0]["location"] = {"code": "420100", "name_raw": "武汉市", "prov": prov}
    t_multi[0]["agency"] = {"name_raw": "某工程咨询代理有限公司", "prov": prov}
    t_multi[0]["budget"] = {"value": "50000000", "currency": "CNY", "prov": prov}
    t_multi[0]["published_at"] = {"value": "2026-10-10T08:00:00Z", "precision": "second", "prov": prov}
    t_multi[0]["lots"] = [
        {
            "lot_key": "01",
            "name": {"value": "土建施工一标段", "prov": prov},
            "budget": {"value": "30000000", "currency": "CNY", "prov": prov},
            "deadlines": [{"id": "ddl_" + "1" * 26, "type": "bid_submission", "at": {"value": "2026-10-25T01:00:00Z", "precision": "second", "prov": prov}}],
            "consortium_allowed": True,
        },
        {
            "lot_key": "02",
            "name": {"value": "机电安装二标段", "prov": prov},
            "budget": {"value": "20000000", "currency": "CNY", "prov": prov},
        },
    ]

    amd_multi = copy.deepcopy(list(tender.facts))
    amd_multi[0].pop("budget", None)
    amd_multi[0].pop("max_price", None)
    amd_multi[0]["notice_type"] = "amendment"
    amd_multi[0]["project_code"]["value"] = "W4B-MULTI-LOTS"
    amd_multi[0]["title"]["value"] = "某市政道路工程更正公告"
    amd_multi[0]["published_at"] = {"value": "2026-10-15T08:00:00Z", "precision": "second", "prov": prov}
    amd_multi[0]["amendment"] = {"amends_notice_ids": [], "original_reference": t_multi[0]["title"], "changes": []}
    amd_multi[0]["lots"] = [
        {
            "lot_key": "01",
            "deadlines": [{"id": "ddl_" + "2" * 26, "type": "bid_submission", "at": {"value": "2026-11-02T01:00:00Z", "precision": "second", "prov": prov}}],
        }
    ]

    aw_multi = copy.deepcopy(list(award.facts))
    aw_multi[0]["project_code"]["value"] = "W4B-MULTI-LOTS"
    aw_multi[0]["published_at"] = {"value": "2026-11-10T08:00:00Z", "precision": "second", "prov": prov}
    aw_multi[0]["lots"] = [
        {
            "lot_key": "01",
            "bid_results": [{
                "id": "bdr_" + "A" * 26, "stage": "award", "is_winner": True, "price_kind": "total",
                "bidder": {"name_raw": "中建三局集团有限公司", "prov": prov},
                "price": {"value": "29500000", "currency": "CNY", "prov": prov},
            }],
        },
        {
            "lot_key": "02",
            "ending": {"ending_type": "failed_bid", "reason": {"value": "有效投标人不足三家", "prov": prov}},
        },
    ]

    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w4b-m1", facts=tuple(t_multi)))
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w4b-m2", facts=tuple(amd_multi)))
    _materialize(plane, dataclasses.replace(award, id=ids.new("exr"), source_key="w4b-m3", facts=tuple(aw_multi)))

    (mproj,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W4B-MULTI-LOTS"]
    models.ProcurementProject.model_validate(mproj)
    assert mproj["budget"]["value"] == "50000000"
    assert mproj["location"]["code"] == "420100"
    assert mproj["agency"]["name_raw"] == "某工程咨询代理有限公司"
    assert mproj["trading_system"] == "construction_bidding"
    assert mproj["procurement_category"] == "works"
    assert mproj["first_published_at"]["value"] == "2026-10-10T08:00:00Z"
    assert [l["lot_key"] for l in mproj["lots"]] == ["01", "02"]
    l1, l2 = mproj["lots"]
    assert l1["id"].startswith("lot_") and len(l1["id"]) == 30
    assert l1["status"] == "awarded"
    assert l1["budget"]["value"] == "30000000"
    assert l1["consortium_allowed"] is True
    assert l1["deadlines"][0]["at"]["value"] == "2026-11-02T01:00:00Z"
    assert l1["award_amount"]["value"] == "29500000"
    assert l1["winners"][0]["bidder"]["name_raw"] == "中建三局集团有限公司"
    assert l2["status"] == "failed"
    assert l2["ending"]["ending_type"] == "failed_bid"

    # 3) Chronological round isolation: failure in Round 1 does NOT leak into Round 2 二次招标 lots!
    r1_tender = {
        "id": "ntc_" + "1" * 26, "version": 1, "notice_type": "tender",
        "title": {"value": "某医院新建工程一期招标公告", "prov": prov},
        "buyer": {"name_raw": "某市卫健委", "prov": prov},
        "project_code": {"value": "W4B-RND", "prov": prov},
        "published_at": {"value": "2026-09-01T08:00:00Z", "prov": prov},
        "lots": [{"lot_key": "1", "name": {"value": "一标段旧预算", "prov": prov}, "budget": {"value": "999999", "currency": "CNY", "prov": prov}}],
    }
    r1_fail = {
        "id": "ntc_" + "2" * 26, "version": 1, "notice_type": "failure",
        "title": {"value": "某医院新建工程一期流标公告", "prov": prov},
        "buyer": {"name_raw": "某市卫健委", "prov": prov},
        "project_code": {"value": "W4B-RND", "prov": prov},
        "published_at": {"value": "2026-09-10T08:00:00Z", "prov": prov},
        "lots": [{"lot_key": "1", "name": {"value": "一标段旧预算", "prov": prov}, "ending": {"ending_type": "failed_bid"}}],
    }
    r2_tender = {
        "id": "ntc_" + "3" * 26, "version": 1, "notice_type": "tender",
        "title": {"value": "某医院新建工程（二次招标）公告", "prov": prov},
        "buyer": {"name_raw": "某市卫健委", "prov": prov},
        "project_code": {"value": "W4B-RND", "prov": prov},
        "published_at": {"value": "2026-09-20T08:00:00Z", "prov": prov},
        "lots": [{"lot_key": "1", "name": {"value": "一标段新招标", "prov": prov}, "budget": {"value": "12000000", "currency": "CNY", "prov": prov}}],
    }
    rnd_body = projects._build_project_body([r1_tender, r1_fail, r2_tender], "pp_" + "R" * 26)
    assert rnd_body["stage"] == "announced"
    assert len(rnd_body["lots"]) == 1
    assert rnd_body["lots"][0]["name"]["value"] == "一标段新招标"
    assert rnd_body["lots"][0]["budget"]["value"] == "12000000"
    assert rnd_body["lots"][0]["status"] == "open"
    assert "ending" not in rnd_body["lots"][0]


def test_wave5a_terminated_project_context_observed_at_single_lot_and_v2_resynth(plane):
    """Wave 5A Tasks 2 & 3: same-source multi-notice project_context on prepare_read,
    observed_at chronological fallback, nameless single-lot award merge, and same-identity v2 resynth."""
    from miaoqia import evidence
    from miaoqia.contracts import models
    from miaoqia.domain_intelligence.application import backfill
    from miaoqia.kernel import ids

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    # 1) Task 3a: v1 tender missing published_at followed later by termination, then observed_at-newer round-2 tender
    t1 = copy.deepcopy(list(tender.facts))
    t1[0]["id"], t1[0]["version"] = "ntc_" + "1" * 26, 1
    t1[0]["project_code"]["value"] = "W5A-OBS"
    t1[0].pop("published_at", None)
    t1[0]["observed_at"] = "2026-10-01T08:00:00Z"
    term = copy.deepcopy(list(tender.facts))
    term[0]["id"], term[0]["version"] = "ntc_" + "2" * 26, 1
    term[0]["notice_type"] = "termination"
    term[0]["project_code"]["value"] = "W5A-OBS"
    term[0]["title"]["value"] = "合肥某工程终止公告"
    term[0]["published_at"] = {"value": "2026-10-05T08:00:00Z", "precision": "second", "prov": prov}
    t2 = copy.deepcopy(list(tender.facts))
    t2[0]["id"], t2[0]["version"] = "ntc_" + "3" * 26, 1
    t2[0]["project_code"]["value"] = "W5A-OBS"
    t2[0]["title"]["value"] = "合肥某工程二次招标公告"
    t2[0].pop("published_at", None)
    t2[0]["observed_at"] = "2026-10-12T08:00:00Z"
    reopen_body = projects._build_project_body([t1[0], term[0], t2[0]], "pp_" + "O" * 26)
    assert reopen_body["stage"] == "announced"
    assert reopen_body["title"]["value"] == "合肥某工程二次招标公告"

    # 2) Task 3b + Task 2: tender with 1 confirmed named lot + nameless award + termination, materialized in same source
    t_s = copy.deepcopy(list(tender.facts))
    t_s[0]["project_code"]["value"] = "W5A-SL-001"
    t_s[0]["published_at"] = {"value": "2026-10-01T08:00:00Z", "precision": "second", "prov": prov}
    t_s[0]["lots"] = [{
        "lot_key": "01",
        "name": {"value": "放射科CT设备采购包", "prov": prov},
        "budget": {"value": "3000000", "currency": "CNY", "prov": prov},
    }]
    aw_s = copy.deepcopy(list(award.facts))
    aw_s[0]["project_code"]["value"] = "W5A-SL-001"
    aw_s[0]["published_at"] = {"value": "2026-10-15T08:00:00Z", "precision": "second", "prov": prov}
    aw_s[0]["lots"] = [{
        "lot_key": "default",
        "bid_results": [{
            "id": "bdr_" + "W" * 26, "stage": "award", "is_winner": True, "price_kind": "total",
            "bidder": {"name_raw": "东软医疗系统股份有限公司", "prov": prov},
            "price": {"value": "2880000", "currency": "CNY", "prov": prov},
        }],
    }]
    term_s = copy.deepcopy(list(tender.facts))
    term_s[0]["notice_type"] = "termination"
    term_s[0]["project_code"]["value"] = "W5A-SL-001"
    term_s[0]["title"]["value"] = "放射科CT设备采购废标终止公告"
    term_s[0]["published_at"] = {"value": "2026-10-20T08:00:00Z", "precision": "second", "prov": prov}

    # First materialize single-lot merge with award (using a dedicated single-lot project code so project stays awarded)
    t_m = copy.deepcopy(t_s)
    t_m[0]["project_code"]["value"] = "W5A-SL-AWARD"
    aw_m = copy.deepcopy(aw_s)
    aw_m[0]["project_code"]["value"] = "W5A-SL-AWARD"
    rev_t = dataclasses.replace(tender, id=ids.new("exr"), source_key="w5a-m-t", facts=tuple(t_m))
    rev_a = dataclasses.replace(award, id=ids.new("exr"), source_key="w5a-m-a", facts=tuple(aw_m))
    _materialize(plane, rev_t)
    _materialize(plane, rev_a)
    (sl_proj,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W5A-SL-AWARD"]
    models.ProcurementProject.model_validate(sl_proj)
    assert len(sl_proj["lots"]) == 1
    assert sl_proj["lots"][0]["lot_key"] == "01"
    assert sl_proj["lots"][0]["winners"][0]["bidder"]["name_raw"] == "东软医疗系统股份有限公司"
    assert sl_proj["lots"][0]["award_amount"]["value"] == "2880000"

    # Task 3c: same-identity v2 source update keeps pending_revision until backfill.refresh_projects resynthesizes pp_*!
    t_m_v2 = copy.deepcopy(t_m)
    t_m_v2[0]["lots"][0]["budget"]["value"] = "3500000"
    rev_v2 = dataclasses.replace(tender, id=ids.new("exr"), source_key="w5a-m-t", facts=tuple(t_m_v2))
    _materialize(plane, rev_v2)
    (sl_proj_pending,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W5A-SL-AWARD"]
    assert sl_proj_pending["version"] == 2
    by_ref = {rev_t.id: rev_t, rev_a.id: rev_a, rev_v2.id: rev_v2}

    class _Ext:
        def revision(self, ref_id):
            return by_ref.get(ref_id) or plane[3].extractions.revision(ref_id)

    with reqctx.use(reqctx.service("domain-intelligence")):
        backfill.refresh_projects(plane[1], _Ext())
    (sl_proj_v2,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W5A-SL-AWARD"]
    assert sl_proj_v2["version"] == 3
    assert sl_proj_v2["lots"][0]["budget"]["value"] == "3500000"

    # Task 2: multi-notice same-source terminated project via prepare_read (proves pp_closure.sources <= notice_closure.sources)
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w5a-term-t", facts=tuple(t_s)))
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w5a-term-x", facts=tuple(term_s)))
    tender_fact = next(n for n in _facts(plane[1]) if (n.get("project_code") or {}).get("value") == "W5A-SL-001" and n["notice_type"] == "tender")
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="opportunity_search")):
        q = domain_intelligence.queries(plane[1], provenance=evidence.source_requirements(plane[0]), authorize=lambda groups, purpose: True)
        units_page, groups = q.prepare_read(
            lambda sel: sel.fact_units(tender_fact["id"], Basis("current")),
            deadline=time.monotonic() + 30.0,
        )
    assert groups
    stages = [(u.get("display") or {}).get("project_stage") for u in units_page.items]
    assert stages and all(s == "terminated" for s in stages)


def test_wave6_project_ancillary_isolation_result_amendment_and_llm_auto_refresh(plane):
    """Wave 6-1: works+supervision isolates supervision lots/budget/stage, result amendment stages as awarded, and llm-cleaner v2 refreshes pp_."""
    from miaoqia.domain_intelligence.application import backfill
    from miaoqia.kernel import ids

    assert projects.RULE == "procurement-project@1.5.4"
    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    # 1. Mixed works + supervision (EPC监理) strictly isolate into 2 distinct pp_* projects;
    #    legacy _build_project_body still isolates supervision lots/budget/stage when pre-merged.
    works_t = copy.deepcopy(list(tender.facts))
    works_t[0]["project_code"]["value"] = "W6-MIX-001"
    works_t[0]["title"]["value"] = "怀远经开区汽车零部件产业园建设一期施工总承包招标公告"
    works_t[0]["budget"] = {"value": "120000000", "currency": "CNY", "prov": prov}
    works_t[0]["published_at"] = {"value": "2026-10-01T08:00:00Z", "precision": "second", "prov": prov}
    works_t[0]["lots"] = [{"lot_key": "01", "name": {"value": "主厂房施工标段", "prov": prov}, "consortium_allowed": True}]

    sup_aw = copy.deepcopy(list(award.facts))
    sup_aw[0]["project_code"]["value"] = "W6-MIX-001"
    sup_aw[0]["title"]["value"] = "怀远经开区汽车零部件产业园建设一期项目EPC监理中标结果公告"
    sup_aw[0]["published_at"] = {"value": "2026-10-15T08:00:00Z", "precision": "second", "prov": prov}
    sup_aw[0]["lots"] = [{"lot_key": "1", "name": {"value": "监理费率1%标段", "prov": prov}, "consortium_allowed": False}]

    n_works = _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w6-mix-w", facts=tuple(works_t)))[0]
    n_sup_aw = _materialize(plane, dataclasses.replace(award, id=ids.new("exr"), source_key="w6-mix-s", facts=tuple(sup_aw)))[0]
    w6_mix_projs = sorted(
        [p for p in _projects(plane) if p["project_code"]["value"] == "W6-MIX-001"],
        key=lambda p: p["stage"],
    )
    assert len(w6_mix_projs) == 2
    assert [p["stage"] for p in w6_mix_projs] == ["announced", "awarded"]
    works_proj = w6_mix_projs[0]
    assert works_proj["budget"]["value"] == "120000000"
    assert len(works_proj["lots"]) == 1 and works_proj["lots"][0]["name"]["value"] == "主厂房施工标段"
    assert works_proj["lots"][0]["consortium_allowed"] is True

    mix_body = projects._build_project_body([n_works, n_sup_aw], "pp_" + "M" * 26)
    assert mix_body["stage"] == "announced"
    assert mix_body["budget"]["value"] == "120000000"
    assert len(mix_body["lots"]) == 1 and mix_body["lots"][0]["name"]["value"] == "主厂房施工标段"
    assert mix_body["lots"][0]["consortium_allowed"] is True

    # 2. Result-amendment title sets project stage to awarded
    assert projects.compute_project_stage([
        {"id": "ntc_" + "A" * 26, "notice_type": "tender", "title": {"value": "某工程招标公告"}},
        {"id": "ntc_" + "B" * 26, "notice_type": "amendment", "title": {"value": "某工程中标结果变更公告"}},
    ]) == "awarded"

    # 3. proc.llm-cleaner@0.7.1 v2 arriving on linked notice refreshes pp_ automatically WITHOUT requiring manual backfill!
    t_llm_base = copy.deepcopy(list(tender.facts))
    t_llm_base[0]["project_code"]["value"] = "W6-AUTO-001"
    t_llm_base[0].pop("location", None)
    t_llm_base[0]["lots"] = [{"lot_key": "01", "name": {"value": "核心交换机标包", "prov": prov}}]
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w6-auto-1", facts=tuple(t_llm_base)))
    (auto_p1,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W6-AUTO-001"]
    assert auto_p1["version"] == 1 and "location" not in auto_p1

    t_llm_v2 = copy.deepcopy(t_llm_base)
    t_llm_v2[0]["location"] = {"code": "340100", "name_raw": "合肥市", "prov": prov}
    _materialize(plane, dataclasses.replace(
        tender, id=ids.new("exr"), extractor="proc.llm-cleaner@0.7.1", source_key="w6-auto-1", facts=tuple(t_llm_v2),
    ))
    (auto_p2,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W6-AUTO-001"]
    assert auto_p2["version"] == 2 and auto_p2["location"]["code"] == "340100"

    # 3b. proc.overlay-v3.* recomposition/arbitration revision also refreshes pp_ in real time!
    t_ovl_v3 = copy.deepcopy(t_llm_v2)
    t_ovl_v3[0]["budget"] = {"value": "1680000.00", "currency": "CNY", "prov": prov}
    _materialize(plane, dataclasses.replace(
        tender,
        id=ids.new("exr"),
        extractor="proc.overlay-v3.777061aa595b@3.0.0",
        source_key="w6-auto-1",
        facts=tuple(t_ovl_v3),
    ))
    (auto_p3,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W6-AUTO-001"]
    assert auto_p3["version"] == 3 and auto_p3["budget"]["value"] == "1680000.00"


def test_wave7b_multilot_title_split_and_budget_aggregation(plane):
    """Wave 7B: split single-lot multi-notice projects when >=2 distinct lot discriminators exist, sum budgets, skip inflated budgets, and avoid over-splitting normal tender+award."""
    from miaoqia.contracts import models

    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    def mk_notice(idx: int, title: str, budget_val: str, max_val: str | None = None, budget_raw: str | None = None) -> dict:
        out = {
            "id": f"ntc_{idx:026d}",
            "version": 1,
            "notice_type": "tender",
            "title": {"value": title, "prov": prov},
            "buyer": {"name_raw": "含山县某建设单位", "prov": prov},
            "project_code": {"value": "W7B-ML-001", "prov": prov},
            "published_at": {"value": f"2026-11-0{idx}T08:00:00Z", "precision": "second", "prov": prov},
            "observed_at": f"2026-11-0{idx}T09:00:00Z",
            "budget": {"value": budget_val, "currency": "CNY", **({"raw": budget_raw} if budget_raw else {}), "prov": prov},
            "lots": [{"lot_key": "1"}],
        }
        if max_val is not None:
            out["max_price"] = {"value": max_val, "currency": "CNY", "prov": prov}
        return out

    # 3 distinct lot discriminators (含第一标段 / 2标段 / 标段三), including 1 inflated total-investment notice budget
    n1 = mk_notice(1, "含山县某学校新建工程第一标段招标公告", "1000000")
    n2 = mk_notice(2, "含山县某学校新建工程2标段招标公告", "2000000")
    n3 = mk_notice(3, "含山县某学校新建工程标段三招标公告", "3000000")
    n_unmatched = mk_notice(4, "含山县某学校新建工程前期总投资公告", "90000000", max_val="6000000", budget_raw="总投资9000万元")

    body = projects._build_project_body([n1, n2, n3, n_unmatched], "pp_" + "M" * 26)
    models.ProcurementProject.model_validate({
        "id": "pp_" + "M" * 26,
        "version": 1,
        "schema_version": "1.4.0",
        "info_domain": "INF-PROC",
        "classification": "public",
        "rights_tags": ["public:anhui-ggzy-construction"],
        "snapshot_ref": "snp_" + "0" * 26,
        "revision_ref": "exr_" + "0" * 26,
        "observed_at": "2026-11-04T09:00:00Z",
        "recorded_at": "2026-11-04T09:00:00Z",
        **body,
    })
    assert [l["lot_key"] for l in body["lots"]] == ["seg:1", "seg:2", "seg:3"]
    assert body["budget"]["value"] == "6000000"  # Sum of per-lot budgets 1M + 2M + 3M, skipping inflated 90M total investment

    # Single-discriminator project (only 一标段 across tender + award) must NOT split
    single_t = mk_notice(5, "某医院综合楼一标段招标公告", "5000000")
    single_a = {**mk_notice(6, "某医院综合楼（一标段）中标公告", "4800000"), "notice_type": "award"}
    body_single = projects._build_project_body([single_t, single_a], "pp_" + "S" * 26)
    assert body_single["lots"] == []


def test_wave8a_project_regression_fixes(plane):
    """Wave 8A: fix 2x tender+amendment sum, multi-seg lot-name fallback to title, multi-lot raw budget sum, total-investment fallback=None, works 1.15x, and contract aggregation."""
    from miaoqia.contracts import models

    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    def mk_notice(
        idx: int,
        notice_type: str,
        title: str,
        *,
        budget_val: str | None = None,
        budget_raw: str | None = None,
        max_val: str | None = None,
        lots: list[dict] | None = None,
        contract: dict | None = None,
        proc_cat: str | None = None,
    ) -> dict:
        out: dict = {
            "id": f"ntc_{idx:026d}",
            "version": 1,
            "notice_type": notice_type,
            "title": {"value": title, "prov": prov},
            "buyer": {"name_raw": "测试采购单位", "prov": prov},
            "project_code": {"value": "W8A-001", "prov": prov},
            "published_at": {"value": f"2026-12-0{min(idx, 9)}T08:00:00Z", "precision": "second", "prov": prov},
            "observed_at": f"2026-12-0{min(idx, 9)}T09:00:00Z",
            "lots": lots if lots is not None else [{"lot_key": "1"}],
        }
        if proc_cat:
            out["procurement_category"] = proc_cat
        if budget_val is not None:
            out["budget"] = {"value": budget_val, "currency": "CNY", **({"raw": budget_raw} if budget_raw else {}), "prov": prov}
        if max_val is not None:
            out["max_price"] = {"value": max_val, "currency": "CNY", "prov": prov}
        if contract is not None:
            out["contract"] = contract
        return out

    # 1. pp_01M91CAW7BTBNGS4F16KTC34T2: tender(二标段) + amendment(lot_key="1", non-placeholder name) must NOT sum 2x
    t_dup = mk_notice(1, "tender", "某高速路基施工项目二标段招标公告", budget_val="25247753.45", lots=[{"lot_key": "二标段", "name": {"value": "路基二标段", "prov": prov}}])
    a_dup = mk_notice(2, "amendment", "某高速路基施工项目澄清变更公告", budget_val="25247753.45", lots=[{"lot_key": "1", "name": {"value": "某高速路基施工项目", "prov": prov}}])
    b_dup = projects._build_project_body([t_dup, a_dup], "pp_" + "A" * 26)
    assert len(b_dup["lots"]) == 1
    assert b_dup["budget"]["value"] == "25247753.45"

    # 2. pp_01M91BYVXVADHGQ3PW42XX3982: multi-seg lot name falls back to single-seg title instead of silent drop
    lot1 = mk_notice(
        3, "award", "省公安厅网络安全加固及大数据平台适配改造项目第1包中标（成交）结果公告",
        budget_val="24180000",
        lots=[{"lot_key": "1", "name": {"value": "省公安厅网络安全加固及大数据平台适配改造项目第1包、第2包、第5包、第6包、第7包", "prov": prov}}],
    )
    lot2 = mk_notice(4, "award", "省公安厅网络安全加固及大数据平台适配改造项目第2包中标（成交）结果公告", budget_val="10000000")
    b_drop = projects._build_project_body([lot1, lot2], "pp_" + "B" * 26)
    assert [l["lot_key"] for l in b_drop["lots"]] == ["seg:1", "seg:2"]
    assert b_drop["budget"]["value"] == "34180000"

    # 3. pp_01M91CRF3DTAV1GSKF477WYNXQ: multi-lot budget.raw summed into project budget.value
    ml_raw = mk_notice(
        5, "tender", "某医院设备一批采购招标公告",
        budget_val="980000",
        budget_raw="第1包98万元；第2包 66万元；第3包84万元；第4包27万元；第5包 20万元；第6包40万元",
    )
    b_raw = projects._build_project_body([ml_raw], "pp_" + "C" * 26)
    assert b_raw["budget"]["value"] == "3350000"

    # 4. pp_01M91BXVBAC0G7NJNPNB019MTW: inflated total-investment member budget must NOT leak via ranked[0] fallback
    p1 = mk_notice(6, "tender", "某枢纽项目一期工程招标公告")
    p2 = mk_notice(7, "tender", "某枢纽项目二期工程招标公告", budget_val="2257000000", budget_raw="项目总投资225700万元", max_val="180000000", proc_cat="works")
    b_inf = projects._build_project_body([p1, p2], "pp_" + "D" * 26)
    assert "budget" not in b_inf
    assert all("budget" not in l for l in b_inf["lots"])

    # 5. pp_01M91CEE4N7KZ9QF8PDT2DT52R: works 1.15x control-price threshold (ratio 1.485x) marks budget inflated
    w_ctrl = mk_notice(8, "tender", "某特大桥主体工程施工招标公告", budget_val="1081227800", max_val="728087300", proc_cat="works")
    b_ctrl = projects._build_project_body([w_ctrl], "pp_" + "E" * 26)
    assert "budget" not in b_ctrl

    # 6. Contract supplier & deduplicated contract amount attach on single-lot project
    ct1 = mk_notice(9, "contract", "某政务云平台合同公告（包1）", contract={"amount_kind": "fixed", "amount": {"value": "28327598.32", "currency": "CNY", "prov": prov}, "supplier": {"name_raw": "阿里云计算有限公司", "prov": prov}})
    ct_base = mk_notice(1, "tender", "某政务云平台第01包招标公告", lots=[{"lot_key": "01", "name": {"value": "云资源服务01包", "prov": prov}}])
    b_ct = projects._build_project_body([ct_base, ct1], "pp_" + "F" * 26)
    assert b_ct["lots"][0]["winners"][0]["bidder"]["name_raw"] == "阿里云计算有限公司"
    assert b_ct["lots"][0]["award_amount"]["value"] == "28327598.32"
    models.ProcurementProject.model_validate({
        "id": "pp_" + "F" * 26,
        "version": 1,
        "schema_version": "1.4.0",
        "info_domain": "INF-PROC",
        "classification": "public",
        "rights_tags": ["public:anhui-ggzy-construction"],
        "snapshot_ref": "snp_" + "0" * 26,
        "revision_ref": "exr_" + "0" * 26,
        "observed_at": "2026-12-09T09:00:00Z",
        "recorded_at": "2026-12-09T09:00:00Z",
        **b_ct,
    })

    # 7. >=2 distinct contract amounts carry valid prov & pass ProcurementProject.model_validate;
    #    award + ceiling contract with same supplier must NOT duplicate winner or erase award_amount.
    ct2 = mk_notice(8, "contract", "某政务云平台补充合同公告（包1）", contract={"amount_kind": "fixed", "amount": {"value": "1000000", "currency": "CNY", "prov": prov}, "supplier": {"name_raw": "阿里云计算有限公司", "prov": prov}})
    b_ct_multi = projects._build_project_body([ct_base, ct1, ct2], "pp_" + "G" * 26)
    assert len(b_ct_multi["lots"][0]["winners"]) == 1
    assert b_ct_multi["lots"][0]["award_amount"]["value"] == "29327598.32"
    assert isinstance(b_ct_multi["lots"][0]["award_amount"].get("prov"), dict)
    models.ProcurementProject.model_validate({
        "id": "pp_" + "G" * 26,
        "version": 1,
        "schema_version": "1.4.0",
        "info_domain": "INF-PROC",
        "classification": "public",
        "rights_tags": ["public:anhui-ggzy-construction"],
        "snapshot_ref": "snp_" + "0" * 26,
        "revision_ref": "exr_" + "0" * 26,
        "observed_at": "2026-12-09T09:00:00Z",
        "recorded_at": "2026-12-09T09:00:00Z",
        **b_ct_multi,
    })

    aw_same = {
        **mk_notice(7, "award", "某政务云平台中标公告", lots=[{
            "lot_key": "01",
            "name": {"value": "云资源服务01包", "prov": prov},
            "bid_results": [{
                "id": "bdr_" + "A" * 26,
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "price": {"value": "28327598.32", "currency": "CNY", "prov": prov},
                "bidder": {"name_raw": "阿里云计算有限公司", "prov": prov},
            }],
        }]),
    }
    ct_ceil = mk_notice(9, "contract", "某政务云平台上限合同公告", contract={"amount_kind": "ceiling", "amount": {"value": "30000000", "currency": "CNY", "prov": prov}, "supplier": {"name_raw": "阿里云计算有限公司", "prov": prov}})
    b_aw_ceil = projects._build_project_body([ct_base, aw_same, ct_ceil], "pp_" + "H" * 26)
    assert len(b_aw_ceil["lots"][0]["winners"]) == 1
    assert b_aw_ceil["lots"][0]["award_amount"]["value"] == "28327598.32"


def test_wave9a_lot_seg_hyphen_range_amend_implicit_rebid_partial_fail_and_total_invest():
    """Wave 9A: protect against code-hyphen lot regex collision, range amendment swallow, implicit rebid stale lot, partial multi-lot fail, and single-section total-invest budget."""
    base_prov = {"evidence_ref": "ev_" + "A" * 26, "method": "rule", "extractor": "test@1.0.0", "confidence": 0.9}

    def mk(nid_char: str, nt: str, title: str, *, pub: str, lots: list[dict], budget: dict | None = None, max_price: dict | None = None, proc_cat: str | None = None):
        doc = {
            "id": "ntc_" + nid_char * 26,
            "version": 1,
            "notice_type": nt,
            "title": {"value": title, "prov": base_prov},
            "published_at": {"value": pub, "prov": base_prov},
            "observed_at": pub,
            "lots": lots,
        }
        if budget is not None:
            doc["budget"] = budget
        if max_price is not None:
            doc["max_price"] = max_price
        if proc_cat is not None:
            doc["procurement_category"] = proc_cat
        return doc

    # 1. Code-suffix hyphenated number before 标包一 must NOT collide with 3标包
    n_s1 = mk("A", "tender", "某中心运维YXG261124HX-3标包一询比公告", pub="2026-11-24T09:00:00Z", lots=[{"lot_key": "1"}])
    n_s2 = mk("B", "tender", "某中心运维YXG261124HX-3标包二询比公告", pub="2026-11-24T09:05:00Z", lots=[{"lot_key": "1"}])
    body1 = projects._build_project_body([n_s1, n_s2], "pp_" + "1" * 26)
    assert [l["lot_key"] for l in body1["lots"]] == ["seg:1", "seg:2"]

    # 2. Range lot_key amendment ("第1-5包") must NOT swallow distinct confirmed lot ("第6-12包")
    n_t = mk("C", "tender", "某学院实训室第6-12包招标公告", pub="2026-11-01T09:00:00Z", lots=[{"lot_key": "第6-12包", "name": {"value": "第6-12包实训设备", "prov": base_prov}}])
    n_a = mk("D", "amendment", "某学院实训室第1-5包更正公告", pub="2026-11-02T09:00:00Z", lots=[{"lot_key": "第1-5包", "name": {"value": "第1-5包更正", "prov": base_prov}}])
    body2 = projects._build_project_body([n_t, n_a], "pp_" + "2" * 26)
    assert [l["lot_key"] for l in body2["lots"]] == ["第6-12包"]

    # 3. Implicit re-tender (later 二次公告 without termination notice) starts a new round; two lots in same round do NOT split
    n_r1 = mk("E", "tender", "某设备采购招标公告", pub="2026-10-01T09:00:00Z", lots=[{"lot_key": "包1", "budget": {"value": "100000", "currency": "CNY", "prov": base_prov}}])
    n_r2 = mk("F", "tender", "某设备采购二次招标公告", pub="2026-10-15T09:00:00Z", lots=[{"lot_key": "包2", "budget": {"value": "120000", "currency": "CNY", "prov": base_prov}}])
    body3 = projects._build_project_body([n_r1, n_r2], "pp_" + "3" * 26)
    assert [l["lot_key"] for l in body3["lots"]] == ["包2"]

    n_ml1 = mk("G", "tender", "某园区一标段招标公告", pub="2026-10-01T09:00:00Z", lots=[{"lot_key": "1"}])
    n_ml2 = mk("H", "tender", "某园区二标段二次招标公告", pub="2026-10-15T09:00:00Z", lots=[{"lot_key": "1"}])
    body3b = projects._build_project_body([n_ml1, n_ml2], "pp_" + "4" * 26)
    assert {l["lot_key"] for l in body3b["lots"]} == {"seg:1", "seg:2"}

    # 4. Partial multi-lot failure keeps active lot project stage announced/candidate_published
    n_pf1 = mk("I", "tender", "双包采购公告", pub="2026-11-01T09:00:00Z", lots=[
        {"lot_key": "包1", "name": {"value": "包1设备", "prov": base_prov}},
        {"lot_key": "包2", "name": {"value": "包2设备", "prov": base_prov}},
    ])
    n_pf2 = mk("J", "failure", "包1流标公告", pub="2026-11-10T09:00:00Z", lots=[
        {"lot_key": "包1", "ending": {"ending_type": "failed_bid", "reason": {"value": "不足三家", "prov": base_prov}}}
    ])
    body4 = projects._build_project_body([n_pf1, n_pf2], "pp_" + "5" * 26)
    assert body4["stage"] == "announced"

    # 5. Single-section works notice with >= 500M total investment budget & max_price=None suppresses inflated budget
    n_inv = mk(
        "K", "tender", "某高速一期道路工程一标段施工招标公告", pub="2026-11-01T09:00:00Z",
        proc_cat="works",
        budget={"value": "800000000", "currency": "CNY", "raw": "80000万元", "prov": base_prov},
        lots=[{"lot_key": "1"}],
    )
    n_l2 = mk(
        "L", "tender", "某高速一期道路工程二标段施工招标公告", pub="2026-11-01T09:05:00Z",
        proc_cat="works",
        lots=[{"lot_key": "1", "max_price": {"value": "90000000", "currency": "CNY", "prov": base_prov}}],
    )
    body5 = projects._build_project_body([n_inv, n_l2], "pp_" + "6" * 26)
    assert "budget" not in body5
    assert "budget" not in body5["lots"][0]

    # 6. Partial multi-lot award keeps active project stage when remaining lots are candidate_published or open
    n_pa_t1 = mk("M1", "tender", "含山县市政基础设施改造提升补短板项目01标段招标公告", pub="2026-11-01T09:00:00Z", lots=[{"lot_key": "seg:1"}])
    n_pa_a1 = mk("M2", "award", "含山县市政基础设施改造提升补短板项目01标段中标结果公告", pub="2026-11-20T09:00:00Z", lots=[
        {"lot_key": "seg:1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "安徽建工路港建设集团有限公司", "prov": base_prov}}]}
    ])
    n_pa_c1 = mk("M3", "candidate", "含山县市政基础设施改造提升补短板项目-一期中标候选人公示", pub="2026-11-25T09:00:00Z", lots=[
        {"lot_key": "phase:1", "bid_results": [{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "候选企业", "prov": base_prov}}]}
    ])
    n_pa_t2 = mk("M4", "tender", "含山县市政基础设施改造提升补短板项目-二期招标公告", pub="2026-11-26T09:00:00Z", lots=[{"lot_key": "phase:2"}])
    body6 = projects._build_project_body([n_pa_t1, n_pa_a1, n_pa_c1, n_pa_t2], "pp_" + "7" * 26)
    assert body6["stage"] == "candidate_published"
    body7 = projects._build_project_body([n_pa_t1, n_pa_a1, n_pa_t2], "pp_" + "8" * 26)
    assert body7["stage"] == "announced"
    assert projects.compute_project_stage([n_pa_t1, n_pa_a1]) == "awarded"


def test_wave10a_projects_budget_dedupe_subprojects_and_award_rollup(plane):
    """Wave 10A: amendment budget override, >=10x/ancillary >=2x multi-lot budget guard, seg:* budget suppression, flattened lot_key=1 award dedupe, subproject stem split, and top-level award_amount rollup."""
    from miaoqia.contracts import models

    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    def mk(
        nid: str,
        nt: str,
        title: str,
        *,
        pub: str,
        lots: list[dict],
        budget: dict | None = None,
        max_price: dict | None = None,
        award_amount: dict | None = None,
        proc_cat: str | None = None,
    ) -> dict:
        doc: dict = {
            "id": "ntc_" + (nid * 26)[:26],
            "version": 1,
            "notice_type": nt,
            "title": {"value": title, "prov": prov},
            "buyer": {"name_raw": "测试采购人", "prov": prov},
            "project_code": {"value": "W10A-001", "prov": prov},
            "published_at": {"value": pub, "precision": "second", "prov": prov},
            "observed_at": pub,
            "lots": lots,
        }
        if budget is not None:
            doc["budget"] = budget
        if max_price is not None:
            doc["max_price"] = max_price
        if award_amount is not None:
            doc["award_amount"] = award_amount
        if proc_cat is not None:
            doc["procurement_category"] = proc_cat
        return doc

    # 1. Amendment budget override (single-lot whole project + multi-lot lot update)
    t_b = mk("A", "tender", "某中心系统采购招标公告", pub="2026-11-01T09:00:00Z", lots=[{"lot_key": "1"}], budget={"value": "5000000", "currency": "CNY", "prov": prov})
    a_b = mk("B", "amendment", "某中心系统采购变更公告", pub="2026-11-05T09:00:00Z", lots=[{"lot_key": "1"}], budget={"value": "6200000", "currency": "CNY", "prov": prov})
    body_amd = projects._build_project_body([t_b, a_b], "pp_" + "A" * 26)
    assert body_amd["budget"]["value"] == "6200000"

    t_ml = mk("C", "tender", "某学院双包采购公告", pub="2026-11-01T09:00:00Z", budget={"value": "5000000", "currency": "CNY", "prov": prov}, lots=[
        {"lot_key": "1", "name": {"value": "第一包", "prov": prov}, "budget": {"value": "2000000", "currency": "CNY", "prov": prov}},
        {"lot_key": "2", "name": {"value": "第二包", "prov": prov}, "budget": {"value": "3000000", "currency": "CNY", "prov": prov}},
    ])
    a_ml = mk("D", "amendment", "某学院第一包更正公告", pub="2026-11-04T09:00:00Z", lots=[
        {"lot_key": "1", "name": {"value": "第一包", "prov": prov}, "budget": {"value": "2500000", "currency": "CNY", "prov": prov}},
    ])
    body_ml_amd = projects._build_project_body([t_ml, a_ml], "pp_" + "B" * 26)
    assert body_ml_amd["budget"]["value"] == "5500000"
    a_ml_down = mk("Z", "amendment", "某学院第一包下调预算更正公告", pub="2026-11-06T09:00:00Z", lots=[
        {"lot_key": "1", "name": {"value": "第一包", "prov": prov}, "budget": {"value": "1500000", "currency": "CNY", "prov": prov}},
    ])
    assert projects._build_project_body([t_ml, a_ml_down], "pp_" + "B" * 26)["budget"]["value"] == "4500000"

    # Negative _extract_subproject_stems: noise stems like 第一次/第二次/更正 must NOT split into sub:* lots
    noise_1 = mk("0", "tender", "某园区绿化工程-第一次招标公告", pub="2026-11-01T09:00:00Z", lots=[{"lot_key": "1"}])
    noise_2 = mk("2", "tender", "某园区绿化工程-第二次招标公告", pub="2026-11-10T09:00:00Z", lots=[{"lot_key": "1"}])
    assert projects._extract_subproject_stems([noise_1, noise_2]) == {}

    # 2. Multi-lot inflated budget guard (ancillary >=2x, general >=10x)
    sup_ml = mk("E", "tender", "某园区工程监理双标段招标公告", pub="2026-11-01T09:00:00Z", budget={"value": "30000000", "currency": "CNY", "prov": prov}, lots=[
        {"lot_key": "01", "name": {"value": "一标段监理", "prov": prov}, "max_price": {"value": "5000000", "currency": "CNY", "prov": prov}},
        {"lot_key": "02", "name": {"value": "二标段监理", "prov": prov}, "max_price": {"value": "5000000", "currency": "CNY", "prov": prov}},
    ])
    assert "budget" not in projects._build_project_body([sup_ml], "pp_" + "C" * 26)
    gen_ml = mk("F", "tender", "某园区物资采购双标段招标公告", pub="2026-11-01T09:00:00Z", budget={"value": "120000000", "currency": "CNY", "prov": prov}, lots=[
        {"lot_key": "01", "name": {"value": "一标段", "prov": prov}, "max_price": {"value": "5000000", "currency": "CNY", "prov": prov}},
        {"lot_key": "02", "name": {"value": "二标段", "prov": prov}, "max_price": {"value": "5000000", "currency": "CNY", "prov": prov}},
    ])
    assert "budget" not in projects._build_project_body([gen_ml], "pp_" + "D" * 26)

    # 3. seg:* must NOT copy shared whole-project m.budget onto individual segment lot (pp_01M97985V0V12KW8AZBG520WEG shape)
    s1 = mk("G", "tender", "某数字化集成项目YXG261124HX-3标包一询比公告", pub="2026-11-01T09:00:00Z", budget={"value": "27718000", "currency": "CNY", "prov": prov}, max_price={"value": "21080103", "currency": "CNY", "prov": prov}, lots=[{"lot_key": "1"}])
    s3 = mk("H", "tender", "某数字化集成项目YXG261124HX-3标包三询比公告", pub="2026-11-01T09:05:00Z", budget={"value": "27718000", "currency": "CNY", "prov": prov}, max_price={"value": "1433628", "currency": "CNY", "prov": prov}, lots=[{"lot_key": "1"}])
    body_seg = projects._build_project_body([s1, s3], "pp_" + "E" * 26)
    assert all("budget" not in l for l in body_seg["lots"])

    # 4. Flattened lot_key="1" multi-lot award dedupe + project award_amount rollup (pp_01M97P9RHAP24BV4SE516A53SM shape)
    def mk_win(name: str, val: str, ch: str) -> dict:
        return {
            "id": "bdr_" + (ch * 26)[:26],
            "stage": "award",
            "is_winner": True,
            "price_kind": "total",
            "price": {"value": val, "currency": "CNY", "prov": prov},
            "bidder": {"name_raw": name, "prov": prov},
        }

    aw_flat = mk("I", "award", "某服务体系项目定制化软件开发结果公告", pub="2026-11-10T09:00:00Z", lots=[{
        "lot_key": "1",
        "name": {"value": "风险预警与纠纷应对", "prov": prov},
        "bid_results": [
            mk_win("智慧芽信息科技（苏州）有限公司", "735000", "1"),
            mk_win("乙科技股份有限公司", "349140", "2"),
            mk_win("丙信息技术有限公司", "760000", "3"),
            mk_win("丁软件有限公司", "950000", "4"),
        ],
    }])
    l2 = mk("J", "award", "某服务体系项目标包2公告", pub="2026-11-10T09:01:00Z", lots=[{"lot_key": "2", "name": {"value": "法律服务", "prov": prov}, "bid_results": [mk_win("乙科技股份有限公司", "349140", "5")]}])
    l3 = mk("K", "award", "某服务体系项目标包3公告", pub="2026-11-10T09:02:00Z", lots=[{"lot_key": "3", "name": {"value": "侵权评估", "prov": prov}, "bid_results": [mk_win("丙信息技术有限公司", "760000", "6")]}])
    l4 = mk("L", "award", "某服务体系项目标包4公告", pub="2026-11-10T09:03:00Z", lots=[{"lot_key": "4", "name": {"value": "开发平台", "prov": prov}, "bid_results": [mk_win("丁软件有限公司", "950000", "7")]}])
    l5 = mk("M", "award", "某服务体系项目标包5公告", pub="2026-11-10T09:04:00Z", lots=[{"lot_key": "5", "name": {"value": "管理平台", "prov": prov}, "bid_results": [mk_win("戊数字有限公司", "413000", "8")]}])
    body_flat = projects._build_project_body([aw_flat, l2, l3, l4, l5], "pp_" + "H" * 26)
    assert len(body_flat["lots"][0]["winners"]) == 1
    assert body_flat["lots"][0]["award_amount"]["value"] == "735000"
    assert body_flat["award_amount"]["value"] == "3207140"

    # 5. Subproject stem split + stage (pp_01M91BY0XZEW7X4Y8679G0QYTG shape)
    sub1 = mk("N", "award", "含山县林头镇工矿区生态修复东片区项目--标准化厂房（仁盛西）工程中标结果公示", pub="2026-11-12T09:00:00Z", lots=[{"lot_key": "1", "bid_results": [mk_win("安徽某建设工程有限公司", "44193695.75", "9")]}])
    sub2 = mk("1", "tender", "含山县林头镇工矿区生态修复东片区项目-东林路道路提升改造工程招标公告", pub="2026-11-05T09:00:00Z", lots=[{"lot_key": "1"}])
    sub3 = mk("P", "tender", "含山县林头镇工矿区生态修复东片区项目-清洁能源配套产业区厂房建设招标公告", pub="2026-11-15T09:00:00Z", lots=[{"lot_key": "1"}])
    sub4 = mk("Q", "candidate", "含山县林头镇工矿区生态修复东片区项目-配套产业区部分生产用房工程中标候选人公示", pub="2026-11-18T09:00:00Z", lots=[{"lot_key": "1"}])
    body_sub = projects._build_project_body([sub1, sub2, sub3, sub4], "pp_" + "X" * 26)
    assert len(body_sub["lots"]) == 4
    assert all(l["lot_key"].startswith("sub:") for l in body_sub["lots"])
    assert body_sub["stage"] == "candidate_published"
    assert body_sub["award_amount"]["value"] == "44193695.75"
    models.ProcurementProject.model_validate({
        "id": "pp_" + "X" * 26,
        "version": 1,
        "schema_version": "1.4.0",
        "info_domain": "INF-PROC",
        "classification": "public",
        "rights_tags": ["public:anhui-ggzy-construction"],
        "snapshot_ref": "snp_" + "0" * 26,
        "revision_ref": "exr_" + "0" * 26,
        "observed_at": "2026-11-18T09:00:00Z",
        "recorded_at": "2026-11-18T09:00:00Z",
        **body_sub,
    })

    # 6. No-lots single-award notice project rolls up award_amount at top level
    nolot_aw = mk("R", "award", "某医院设备采购中标公告", pub="2026-11-20T09:00:00Z", lots=[{"lot_key": "1", "bid_results": [mk_win("迈瑞公司", "1250000", "A")]}])
    body_nolot = projects._build_project_body([nolot_aw], "pp_" + "Y" * 26)
    assert body_nolot["lots"] == []
    assert body_nolot["award_amount"]["value"] == "1250000"

    # 7. Single-lot ancillary notice with inflated notice capex budget vs lot budget (300M vs 2.33M)
    sup_t = mk(
        "S",
        "tender",
        "中信银行合肥智算中心项目施工监理服务招标公告",
        pub="2026-11-01T09:00:00Z",
        budget={"value": "300000000", "currency": "CNY", "raw": "30000万元", "prov": prov},
        lots=[{
            "lot_key": "1",
            "name": {"value": "中信银行合肥智算中心项目施工监理服务", "prov": prov},
            "budget": {"value": "2330000", "currency": "CNY", "raw": "233万元", "prov": prov},
        }],
    )
    body_sup = projects._build_project_body([sup_t], "pp_" + "S" * 26)
    assert body_sup["budget"]["value"] == "2330000"

    # 8. Single-lot amendment updating lot.budget overrides inflated tender capex budget
    amd_t = mk(
        "T",
        "tender",
        "东至县车管所项目招标公告",
        pub="2026-12-03T09:00:00Z",
        budget={"value": "152445376900", "currency": "CNY", "raw": "15244537.69万元", "prov": prov},
        lots=[{"lot_key": "1", "name": {"value": "东至县车管所项目", "prov": prov}}],
    )
    amd_fix = mk(
        "U",
        "amendment",
        "东至县车管所项目更正公告",
        pub="2026-12-07T09:00:00Z",
        lots=[{
            "lot_key": "1",
            "name": {"value": "东至县车管所项目", "prov": prov},
            "budget": {"value": "15244537.69", "currency": "CNY", "raw": "15244537.69元", "prov": prov},
        }],
    )
    body_amd = projects._build_project_body([amd_t, amd_fix], "pp_" + "T" * 26)
    assert body_amd["budget"]["value"] == "15244537.69"

    # 9. Candidate spaced-decimal '0' price repaired in project lot candidates
    cand_spaced = mk(
        "V",
        "candidate",
        "某设施农业一体化示范项目候选人公示",
        pub="2026-11-21T09:00:00Z",
        lots=[
            {"lot_key": "1", "name": {"value": "工程A标", "prov": prov}},
            {
                "lot_key": "2",
                "name": {"value": "工程B标", "prov": prov},
                "bid_results": [{
                    "id": "bdr_" + "C" * 26,
                    "stage": "candidate",
                    "rank": 1,
                    "price_kind": "total",
                    "bidder": {"name_raw": "安徽建设集团有限公司", "prov": prov},
                    "price": {"value": "0", "currency": "CNY", "raw": "925047800 .00元", "prov": prov},
                }],
            },
        ],
    )
    body_spaced = projects._build_project_body([cand_spaced], "pp_" + "U" * 26)
    assert body_spaced["lots"][1]["candidates"][0]["price"]["value"] == "925047800"

    # 10. Unconfirmed single-lot inflated notice budget falls back to lot.budget, and unconfirmed award spaced-decimal '0' is repaired
    unconf_sup = mk(
        "W",
        "tender",
        "某大楼施工监理项目招标公告",
        pub="2026-11-01T09:00:00Z",
        budget={"value": "300000000", "currency": "CNY", "raw": "30000万元", "prov": prov},
        lots=[{"lot_key": "1", "budget": {"value": "2330000", "currency": "CNY", "raw": "233万元", "prov": prov}}],
    )
    body_unconf_sup = projects._build_project_body([unconf_sup], "pp_" + "W" * 26)
    assert body_unconf_sup["budget"]["value"] == "2330000"

    unconf_aw = mk(
        "Y",
        "award",
        "某医院设备采购中标公告",
        pub="2026-11-22T09:00:00Z",
        lots=[{
            "lot_key": "1",
            "bid_results": [{
                "id": "bdr_" + "D" * 26,
                "stage": "award",
                "price_kind": "total",
                "bidder": {"name_raw": "迈瑞医疗公司", "prov": prov},
                "price": {"value": "0", "currency": "CNY", "raw": "1250000 .00元", "prov": prov},
            }],
        }],
    )
    body_unconf_aw = projects._build_project_body([unconf_aw], "pp_" + "Z" * 26)
    assert body_unconf_aw["award_amount"]["value"] == "1250000"


def test_wave11a2_intralot_winner_dedup_rebid_non_split_and_amendment_lot():
    """Wave 11A-2: deduplicate intra-lot repeat winners/contracts, avoid (二次) stem split, and materialize amended single lots."""
    prov = {"confidence": 0.9, "evidence_ref": "ev_" + "A" * 26}

    def mk(nid: str, ntype: str, title: str, *, pub: str, lots: list | None = None, contract: dict | None = None):
        out = {
            "id": "ntc_" + nid * 26,
            "version": 1,
            "observed_at": pub,
            "published_at": {"value": pub, "prov": prov},
            "notice_type": ntype,
            "title": {"value": title, "prov": prov},
            "buyer": {"name_raw": "测试采购单位", "prov": prov},
            "lots": lots or [],
        }
        if contract is not None:
            out["contract"] = contract
        return out

    # 1. pp_01M97TN2GRF7PKBR2XX19ZVT6B pattern: 3 contract notices for the same company on 1 lot -> 1 winner row, 1x award_amount
    c1 = mk("A", "contract", "常州某地块施工总承包合同", pub="2026-11-01T09:00:00Z",
            lots=[{"lot_key": "1", "name": {"value": "常州某地块施工总承包", "prov": prov}}],
            contract={"supplier": {"name_raw": "常州二建建设有限公司", "prov": prov}, "amount": {"value": "147691737.47", "currency": "CNY", "prov": prov}})
    c2 = mk("B", "contract", "常州某地块施工总承包合同补充", pub="2026-11-02T09:00:00Z",
            lots=[{"lot_key": "1", "name": {"value": "常州某地块施工总承包", "prov": prov},
                   "bid_results": [{"id": "bdr_" + "B" * 26, "stage": "award", "is_winner": True, "price_kind": "total",
                                    "bidder": {"name_raw": "常州二建建设有限公司", "prov": prov},
                                    "price": {"value": "147691737.47", "currency": "CNY", "prov": prov}}]}],
            contract={"supplier": {"name_raw": "常州二建建设有限公司", "prov": prov}, "amount": {"value": "147691737.47", "currency": "CNY", "prov": prov}})
    c3 = mk("C", "contract", "常州某地块施工总承包合同补充二", pub="2026-11-03T09:00:00Z",
            lots=[{"lot_key": "1", "name": {"value": "常州某地块施工总承包", "prov": prov},
                   "bid_results": [{"id": "bdr_" + "C" * 26, "stage": "award", "is_winner": True, "price_kind": "total",
                                    "bidder": {"name_raw": "常州二建建设有限公司", "prov": prov},
                                    "price": {"value": "147691737.47", "currency": "CNY", "prov": prov}}]}],
            contract={"supplier": {"name_raw": "常州二建建设有限公司", "prov": prov}, "amount": {"value": "147691737.47", "currency": "CNY", "prov": prov}})
    b_dup = projects._build_project_body([c1, c2, c3], "pp_" + "A" * 26)
    assert len(b_dup["lots"]) == 1
    assert len(b_dup["lots"][0]["winners"]) == 1
    assert b_dup["lots"][0]["winners"][0]["price"]["value"] == "147691737.47"
    assert b_dup["award_amount"]["value"] == "147691737.47"

    # 2. (二次) rebid notice + contract notice must NOT split into 2 lots
    rebid_aw = mk("D", "award", "某市新能源项目——基础服务平台建设工程（二次）", pub="2026-11-05T09:00:00Z",
                  lots=[{"lot_key": "1", "name": {"value": "基础服务平台建设工程（二次）", "prov": prov},
                         "bid_results": [{"id": "bdr_" + "D" * 26, "stage": "award", "is_winner": True, "price_kind": "total",
                                          "bidder": {"name_raw": "中电信数智科技有限公司", "prov": prov},
                                          "price": {"value": "8456000", "currency": "CNY", "prov": prov}}]}])
    orig_ctr = mk("E", "contract", "某市新能源项目——基础服务平台建设工程合同", pub="2026-11-10T09:00:00Z",
                  lots=[{"lot_key": "1"}],
                  contract={"supplier": {"name_raw": "中电信数智科技有限公司", "prov": prov}, "amount": {"value": "8456000", "currency": "CNY", "prov": prov}})
    b_rebid = projects._build_project_body([rebid_aw, orig_ctr], "pp_" + "D" * 26)
    assert len(b_rebid["lots"]) == 1
    assert len(b_rebid["lots"][0]["winners"]) == 1
    assert b_rebid["lots"][0]["award_amount"]["value"] == "8456000"

    # 3. Tender omitting lot_name + amendment carrying confirmed lot_name -> materialize 1 canonical lot instead of lots=[]
    t_noname = mk("F", "tender", "城乡居民养老保险信息系统村级平台建设招标公告", pub="2026-11-01T09:00:00Z",
                  lots=[{"lot_key": "1", "consortium_allowed": False}])
    a_named = mk("G", "amendment", "城乡居民养老保险信息系统村级平台建设更正公告", pub="2026-11-03T09:00:00Z",
                 lots=[{"lot_key": "1", "name": {"value": "城乡居民养老保险信息系统村级平台建设", "prov": prov}}])
    b_amend = projects._build_project_body([t_noname, a_named], "pp_" + "F" * 26)
    assert len(b_amend["lots"]) == 1
    assert b_amend["lots"][0]["name"]["value"] == "城乡居民养老保险信息系统村级平台建设"
    assert b_amend["lots"][0]["consortium_allowed"] is False


def test_commit2b_legacy_fullwidth_project_key_reused_without_duplicate(plane, monkeypatch):
    """Pre-Commit-2B fullwidth （） dom_project_keys rows stay linked to new halfwidth/fullwidth notices."""
    import re
    from miaoqia.kernel import ids

    tender, award = _revisions(plane)
    tf = copy.deepcopy(list(tender.facts))
    tf[0]["buyer"].pop("uscc", None)
    tf[0]["buyer"]["name_raw"] = "合肥工业大学设计院（集团）有限公司"
    tf[0]["project_code"]["value"] = "PRJ-LEGACY-PAREN-001"
    rev_t = dataclasses.replace(tender, facts=tuple(tf))

    # Materialize the initial notice using pre-Commit-2B fullwidth key normalization trigger-cleanly.
    monkeypatch.setattr(
        projects,
        "_normalize_buyer_key_name",
        lambda name: re.sub(r"\s+", " ", name.strip().replace("(", "（").replace(")", "）")),
    )
    _materialize(plane, rev_t)
    monkeypatch.undo()

    projs = _projects(plane)
    assert len(projs) == 1
    pid = projs[0]["id"]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        bk = conn.execute(text("SELECT buyer_key FROM dom_project_keys WHERE project_id = :pid"), {"pid": pid}).scalar_one()
        assert bk == "name:合肥工业大学设计院（集团）有限公司"

    af = copy.deepcopy(list(award.facts))
    af[0]["buyer"].pop("uscc", None)
    af[0]["buyer"]["name_raw"] = "合肥工业大学设计院(集团)有限公司"
    af[0]["project_code"]["value"] = "PRJ-LEGACY-PAREN-001"
    rev_a = dataclasses.replace(award, id=ids.new("exr"), facts=tuple(af))
    _materialize(plane, rev_a)

    after = _projects(plane)
    assert len(after) == 1
    assert after[0]["id"] == pid
    assert after[0]["stage"] == "awarded"
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        key_rows = conn.execute(text("SELECT count(*) FROM dom_project_keys")).scalar_one()
        assert key_rows == 1


def test_wave13b_gz_water_four_lot_split_and_single_lot_guard(plane):
    """Wave 13B: uniform phase:1 prefix does not block sub_stems 4-lot EPC split, while 1-lot generic stems stay unsplit."""
    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    def mk_award(ch: str, title: str, amt: str, winner: str) -> dict:
        return {
            "id": "ntc_" + (ch * 26)[:26],
            "version": 1,
            "notice_type": "award",
            "title": {"value": title, "prov": prov},
            "buyer": {"name_raw": "广州市水务投资集团有限公司", "prov": prov},
            "project_code": {"value": "GZ-EW-2026-01", "prov": prov},
            "published_at": {"value": "2026-11-10T09:00:00Z", "precision": "second", "prov": prov},
            "observed_at": "2026-11-10T09:00:00Z",
            "award_amount": {"value": amt, "currency": "CNY", "prov": prov},
            "lots": [{
                "lot_key": "1",
                "award_amount": {"value": amt, "currency": "CNY", "prov": prov},
                "bid_results": [{
                    "id": "bdr_" + (ch * 26)[:26],
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "price": {"value": amt, "currency": "CNY", "prov": prov},
                    "bidder": {"id": "org_" + (ch * 26)[:26], "name_raw": winner, "prov": prov},
                }],
            }],
        }

    gz_members = [
        mk_award("1", "广州市中心城区东部水环境治理优化布局一期工程——南侧厂区EPC中标结果公告-广州市中心城区东部水环境治理优化布局一期工程", "1800000000", "中建某局A"),
        mk_award("2", "广州市中心城区东部水环境治理优化布局一期工程——配套转输系统（广州大道——科韵路区间）EPC中标结果公告", "2100000000", "中铁某局B"),
        mk_award("3", "广州市中心城区东部水环境治理优化布局一期工程——配套转输系统（东圃——化龙区间）EPC中标结果公告", "2300000000", "中交某局C"),
        mk_award("4", "广州市中心城区东部水环境治理优化布局一期工程——北侧厂区EPC中标信息-广州市中心城区东部水环境治理优化布局一期工程", "1500000000", "广东建工D"),
        mk_award("5", "广州市中心城区东部水环境治理优化布局一期工程——南侧厂区EPC", "1800000000", "中建某局A"),
    ]
    body = projects._build_project_body(gz_members, "pp_" + "G" * 26)
    assert len(body["lots"]) == 4
    lot_names = sorted(l["name"]["value"] for l in body["lots"])
    assert len(lot_names) == 4
    assert any("南侧厂区EPC" in n for n in lot_names)
    assert any("北侧厂区EPC" in n for n in lot_names)
    assert any("广州大道" in n for n in lot_names)
    assert any("东圃" in n for n in lot_names)

    # Single-lot guard: tender/award with generic stems after '-' must NOT over-split
    s1 = mk_award("A", "某市政管网工程一期-公开招标公告", "5000000", "甲公司")
    s1["notice_type"] = "tender"
    s1["lots"][0]["name"] = {"value": "某市政管网工程一期", "prov": prov}
    s2 = mk_award("B", "某市政管网工程一期-工程总承包中标结果公告", "4900000", "乙公司")
    s2["lots"][0]["name"] = {"value": "某市政管网工程一期", "prov": prov}
    assert projects._extract_subproject_stems([s1, s2]) == {}
    body_single = projects._build_project_body([s1, s2], "pp_" + "H" * 26)
    assert len(body_single["lots"]) == 1


def test_wave14b_2a_safe_v2_title_key_and_late_code_upgrade(plane):
    """Wave 14B: 2A-Safe-v2 pairwise-mints scope-isolated title:<scope>:<hash> pp_* for 2+ code-less notices,
    keeps singletons unmaterialized, and adopts late formal project_code via append-only dom_project_key_aliases.
    """
    from miaoqia.kernel import ids

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    # 1. Code-less Sichuan tender #1 arrives alone -> Wave 15A mints clean singleton title:main:<sha16> pp_*.
    t_f = copy.deepcopy(list(tender.facts))
    t_f[0].pop("project_code", None)
    t_f[0].pop("notice_code", None)
    t_f[0]["title"]["value"] = "四川省茂县城区排水管网更新改造项目公开招标公告"
    t_f[0]["buyer"]["name_raw"] = "茂县住房和城乡建设局"
    t_f[0]["buyer"]["prov"] = prov
    rev_t = dataclasses.replace(
        tender,
        id=ids.new("exr"),
        source_id="sichuan-ggzy-construction",
        source_key="sc-codeless-t1",
        rights_tags=("public:sichuan-ggzy-construction",),
        facts=tuple(t_f),
    )
    f_t = _materialize(plane, rev_t)[0]
    projs_0 = _projects(plane)
    assert len(projs_0) == 1
    pp_id = projs_0[0]["id"]
    assert "project_code" not in projs_0[0]
    assert projs_0[0]["stage"] == "announced"
    assert projs_0[0]["notice_ids"] == [f_t["id"]]

    # 2. Code-less Sichuan candidate #2 arrives -> joins the same title:main:<sha16> pp_AAA linking both!
    k_f = copy.deepcopy(list(tender.facts))
    k_f[0].pop("project_code", None)
    k_f[0].pop("notice_code", None)
    k_f[0]["notice_type"] = "candidate"
    k_f[0]["title"]["value"] = "四川省茂县城区排水管网更新改造项目中标候选人公示"
    k_f[0]["buyer"]["name_raw"] = "茂县住房和城乡建设局"
    k_f[0]["buyer"]["prov"] = prov
    rev_k = dataclasses.replace(
        tender,
        id=ids.new("exr"),
        source_id="sichuan-ggzy-construction",
        source_key="sc-codeless-k1",
        rights_tags=("public:sichuan-ggzy-construction",),
        facts=tuple(k_f),
    )
    f_k = _materialize(plane, rev_k)[0]
    projs_1 = _projects(plane)
    assert len(projs_1) == 1
    assert projs_1[0]["id"] == pp_id
    assert "project_code" not in projs_1[0]
    assert projs_1[0]["stage"] == "candidate_published"
    assert set(projs_1[0]["notice_ids"]) == {f_t["id"], f_k["id"]}

    # 3. Ancillary supervision code-less notices on the same project stay isolated in their own scope!
    for idx, (nt, sk, ttl) in enumerate((
        ("tender", "sc-codeless-sup-t", "四川省茂县城区排水管网更新改造项目监理招标公告"),
        ("candidate", "sc-codeless-sup-k", "四川省茂县城区排水管网更新改造项目监理中标候选人公示"),
    )):
        s_f = copy.deepcopy(list(tender.facts))
        s_f[0].pop("project_code", None)
        s_f[0]["notice_type"] = nt
        s_f[0]["title"]["value"] = ttl
        s_f[0]["buyer"]["name_raw"] = "茂县住房和城乡建设局"
        s_f[0]["buyer"]["prov"] = prov
        rev_s = dataclasses.replace(
            tender,
            id=ids.new("exr"),
            source_id="sichuan-ggzy-construction",
            source_key=sk,
            rights_tags=("public:sichuan-ggzy-construction",),
            facts=tuple(s_f),
        )
        _materialize(plane, rev_s)
    assert len(_projects(plane)) == 2

    # 4. Later coded award arrives -> adopts pp_id via dom_project_key_aliases instead of minting a split pp_*!
    a_f = copy.deepcopy(list(award.facts))
    a_f[0]["title"]["value"] = "四川省茂县城区排水管网更新改造项目中标结果公告"
    a_f[0]["buyer"]["name_raw"] = "茂县住房和城乡建设局"
    a_f[0]["buyer"]["prov"] = prov
    a_f[0]["project_code"] = {"value": "SC-MX-2026-088", "prov": prov}
    rev_a = dataclasses.replace(
        award,
        id=ids.new("exr"),
        source_id="sichuan-ggzy-construction",
        source_key="sc-coded-a1",
        rights_tags=("public:sichuan-ggzy-construction",),
        facts=tuple(a_f),
    )
    f_a = _materialize(plane, rev_a)[0]

    # 5. Subsequent contract with SC-MX-2026-088 resolves directly via dom_project_key_aliases!
    c_f = copy.deepcopy(list(award.facts))
    c_f[0]["notice_type"] = "contract"
    c_f[0]["title"]["value"] = "四川省茂县城区排水管网更新改造项目合同公告"
    c_f[0]["buyer"]["name_raw"] = "茂县住房和城乡建设局"
    c_f[0]["buyer"]["prov"] = prov
    c_f[0]["project_code"] = {"value": "SC-MX-2026-088", "prov": prov}
    rev_c = dataclasses.replace(
        award,
        id=ids.new("exr"),
        source_id="sichuan-ggzy-construction",
        source_key="sc-coded-c1",
        rights_tags=("public:sichuan-ggzy-construction",),
        facts=tuple(c_f),
    )
    f_c = _materialize(plane, rev_c)[0]

    projs_after = {p["id"]: p for p in _projects(plane)}
    assert len(projs_after) == 2
    main_pp = projs_after[pp_id]
    assert set(main_pp["notice_ids"]) == {f_t["id"], f_k["id"], f_a["id"], f_c["id"]}
    assert main_pp["project_code"]["value"] == "SC-MX-2026-088"
    assert main_pp["stage"] == "contracted"

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        alias_pid = conn.execute(
            text("SELECT project_id FROM dom_project_key_aliases WHERE project_code = 'SC-MX-2026-088'")
        ).scalar_one()
        assert alias_pid == pp_id
        # Append-only immutability trigger rejects UPDATE and DELETE
        for stmt in (
            "UPDATE dom_project_key_aliases SET project_id = 'pp_other' WHERE project_code = 'SC-MX-2026-088'",
            "DELETE FROM dom_project_key_aliases WHERE project_code = 'SC-MX-2026-088'",
        ):
            with pytest.raises(Exception):
                with conn.begin_nested():
                    conn.execute(text(stmt))


def test_wave14b_migration_0008_upgrade_downgrade_roundtrip(pg_factory):
    """Wave 14B: dom_project_key_aliases migration 0008 upgrades and downgrades cleanly."""
    from pathlib import Path
    from alembic import command
    from alembic.config import Config
    import psycopg
    from miaoqia.kernel import db
    from miaoqia.domain_intelligence import migrations as dom_migrations

    dsns = pg_factory()
    mig_dir = str(Path(next(iter(dom_migrations.__path__))).resolve())
    db.migrate(dsns["owner"], mig_dir)
    cfg = Config()
    cfg.set_main_option("script_location", mig_dir)
    cfg.set_main_option(
        "sqlalchemy.url",
        dsns["owner"].replace("postgresql://", "postgresql+psycopg://").replace("postgres://", "postgresql+psycopg://"),
    )

    with psycopg.connect(dsns["owner"]) as conn:
        assert conn.execute("SELECT to_regclass('public.dom_project_key_aliases')").fetchone()[0] == "dom_project_key_aliases"
    command.downgrade(cfg, "0007")
    with psycopg.connect(dsns["owner"]) as conn:
        assert conn.execute("SELECT to_regclass('public.dom_project_key_aliases')").fetchone()[0] is None
    command.upgrade(cfg, "0008")
    with psycopg.connect(dsns["owner"]) as conn:
        assert conn.execute("SELECT to_regclass('public.dom_project_key_aliases')").fetchone()[0] == "dom_project_key_aliases"


def test_wave14b_terminated_subproject_stem_no_double_max_price_and_7lot_award_dedup(plane):
    """Wave 14B: 攸县清水池 rebid+invite suffix normalizes cleanly (no 2-lot doubling) and repeated multi-winner lot tables count 1x."""
    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    m_tender = {
        "id": "ntc_" + "T" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "攸县第二水厂提质扩容项目—清水池建设工程项目竞争性磋商邀请公告（第二次）", "prov": prov},
        "buyer": {"name_raw": "湖南攸州水务有限公司", "prov": prov},
        "project_code": {"value": "JSJL-YX-2026-GC-026", "prov": prov},
        "budget": {"value": "1500000", "currency": "CNY", "prov": prov},
        "max_price": {"value": "1484465.55", "currency": "CNY", "prov": prov},
        "published_at": {"value": "2026-12-06T16:00:00Z", "precision": "second", "prov": prov},
        "observed_at": "2026-12-07T08:04:49Z",
        "lots": [{
            "lot_key": "1",
            "name": {"value": "攸县第二水厂提质扩容项目—清水池建设工程项目", "prov": prov},
            "max_price": {"value": "1484465.55", "currency": "CNY", "prov": prov},
        }],
    }
    m_term = {
        "id": "ntc_" + "E" * 26,
        "version": 1,
        "notice_type": "termination",
        "title": {"value": "攸县第二水厂提质扩容项目—清水池建设工程项目", "prov": prov},
        "buyer": {"name_raw": "湖南攸州水务有限公司", "prov": prov},
        "project_code": {"value": "JSJL-YX-2026-GC-026", "prov": prov},
        "budget": {"value": "1500000", "currency": "CNY", "prov": prov},
        "max_price": {"value": "1484465.55", "currency": "CNY", "prov": prov},
        "published_at": {"value": "2026-12-06T16:00:00Z", "precision": "second", "prov": prov},
        "observed_at": "2026-12-07T08:19:27Z",
        "lots": [{
            "lot_key": "1",
            "name": {"value": "清水池建设工程", "prov": prov},
            "ending": {"ending_type": "terminated", "reason": {"value": "不足3家", "prov": prov}},
        }],
    }
    assert projects._extract_subproject_stems([m_tender, m_term]) == {}
    body = projects._build_project_body([m_tender, m_term], "pp_" + "Y" * 26)
    assert body["budget"]["value"] == "1500000"
    assert body["stage"] == "terminated"

    # 7 package lots carrying the same multi-winner table must aggregate award_amount 1x (26784000, not 187488000)
    shared_lots = [
        {
            "id": f"lot_01AAAAAAAAAAAAAAAAAAAAAA{idx}",
            "lot_key": str(idx),
            "award_amount": {"value": "26784000", "currency": "CNY", "prov": prov},
            "winners": [
                {"stage": "award", "is_winner": True, "price_kind": "total", "price": {"value": "5780000", "currency": "CNY", "prov": prov}, "bidder": {"name_raw": "神州交通工程集团有限公司", "prov": prov}},
                {"stage": "award", "is_winner": True, "price_kind": "total", "price": {"value": "3700000", "currency": "CNY", "prov": prov}, "bidder": {"name_raw": "扬州远通交通工程有限公司", "prov": prov}},
            ],
        }
        for idx in range(1, 8)
    ]
    dedup_amt = projects._pick_project_award_amount([], shared_lots)
    assert dedup_amt is not None and dedup_amt["value"] == "26784000"


def test_wave15a_singleton_title_minting_and_cluster_first_amendment_continuity(plane):
    """Wave 15A: singleton clean code-less tender mints pp_*, cluster-first links coded amendment, missing buyer stays pending_buyer."""
    from miaoqia.kernel import ids

    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    # 1. Singleton code-less tender with valid buyer -> mints clean pp_* (no project_code stored).
    t_f = copy.deepcopy(list(tender.facts))
    t_f[0].pop("project_code", None)
    t_f[0].pop("notice_code", None)
    t_f[0]["title"]["value"] = "雅安市雨城区人民医院影像设备更新采购项目公开招标公告"
    t_f[0]["buyer"]["name_raw"] = "雅安市雨城区人民医院"
    t_f[0]["buyer"]["prov"] = prov
    t_f[0]["published_at"] = {"value": "2026-11-01T08:00:00Z", "precision": "second", "prov": prov}
    f_t = _materialize(
        plane,
        dataclasses.replace(
            tender, id=ids.new("exr"), source_id="sichuan-ggzy-construction",
            source_key="w15a-sgl-t", rights_tags=("public:sichuan-ggzy-construction",), facts=tuple(t_f),
        ),
    )[0]
    (proj0,) = _projects(plane)
    assert proj0["stage"] == "announced"
    assert proj0["notice_ids"] == [f_t["id"]]
    assert "project_code" not in proj0

    # 2. Same-cluster amendment arrives with a formal project_code -> adopts proj0 instead of splitting.
    amd_f = copy.deepcopy(list(tender.facts))
    amd_f[0]["notice_type"] = "amendment"
    amd_f[0]["title"]["value"] = "雅安市雨城区人民医院影像设备更新采购项目澄清变更公告"
    amd_f[0]["project_code"] = {"value": "YA-YCQ-2026-019", "prov": prov}
    amd_f[0]["buyer"]["name_raw"] = "雅安市雨城区人民医院"
    amd_f[0]["buyer"]["prov"] = prov
    amd_f[0]["published_at"] = {"value": "2026-11-05T08:00:00Z", "precision": "second", "prov": prov}
    f_a = _materialize(
        plane,
        dataclasses.replace(
            tender, id=ids.new("exr"), source_id="sichuan-ggzy-construction",
            source_key="w15a-sgl-amd", rights_tags=("public:sichuan-ggzy-construction",), facts=tuple(amd_f),
        ),
    )[0]
    (proj1,) = _projects(plane)
    assert proj1["id"] == proj0["id"]
    assert proj1["stage"] == "amended"
    assert set(proj1["notice_ids"]) == {f_t["id"], f_a["id"]}
    assert proj1["project_code"]["value"] == "YA-YCQ-2026-019"

    # 3a. Informative code-less notice missing buyer mints optional-buyer pp_* in real time (M4.1 zero-NULL project_id).
    nb_f = copy.deepcopy(list(tender.facts))
    nb_f[0].pop("project_code", None)
    nb_f[0].pop("notice_code", None)
    nb_f[0].pop("buyer", None)
    nb_f[0]["title"]["value"] = "独立项目无采购人名称招标公告"
    _materialize(
        plane,
        dataclasses.replace(
            tender, id=ids.new("exr"), source_id="sichuan-ggzy-construction",
            source_key="w15a-no-buyer", rights_tags=("public:sichuan-ggzy-construction",), facts=tuple(nb_f),
        ),
    )
    projs_after_nb = _projects(plane)
    assert len(projs_after_nb) == 2
    p_nb = next(p for p in projs_after_nb if p["id"] != proj0["id"])
    assert "buyer" not in p_nb

    # 3b. Generic short-title notice missing buyer still stays pending_buyer without minting an extra pp_*.
    nb_short_f = copy.deepcopy(nb_f)
    nb_short_f[0]["title"]["value"] = "招标公告"
    _materialize(
        plane,
        dataclasses.replace(
            tender, id=ids.new("exr"), source_id="sichuan-ggzy-construction",
            source_key="w15a-no-buyer-short", rights_tags=("public:sichuan-ggzy-construction",), facts=tuple(nb_short_f),
        ),
    )
    assert len(_projects(plane)) == 2


def test_wave15c_yi_er_bao_isolation_and_cst_midnight_amended_deadline(plane):
    from datetime import datetime, timezone
    from sqlalchemy import text
    from miaoqia.domain_intelligence.domain.notice_projection import derive_project_effective_deadlines
    from miaoqia.kernel import ids, reqctx

    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    # 1. Derive project effective deadlines: same-day CST midnight amendment (2026-12-10T00:00:00+08:00 == 2026-12-09T16:00:00Z)
    #    must beat same-day timestamped tender (2026-12-10T09:00:00+08:00 == 2026-12-10T01:00:00Z),
    #    and within amendment pick the latest postponed deadline.
    eff = derive_project_effective_deadlines("amended", [
        {
            "id": "ntc_" + "T" * 26,
            "notice_type": "tender",
            "published_at": {"value": "2026-12-10T01:00:00Z"},
            "observed_at": "2026-12-10T01:05:00Z",
            "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-10T09:00:00Z"}}]}],
        },
        {
            "id": "ntc_" + "A" * 26,
            "notice_type": "amendment",
            "published_at": {"value": "2026-12-09T16:00:00Z"},
            "observed_at": "2026-12-10T02:00:00Z",
            "lots": [{"lot_key": "1", "deadlines": [
                {"type": "bid_submission", "at": {"value": "2026-12-10T09:00:00Z"}},
                {"type": "bid_submission", "at": {"value": "2026-12-15T06:00:00Z"}},
            ]}],
        },
    ])
    assert eff["bid_submission_at"] == "2026-12-15T06:00:00Z"

    # 2. Real-PG linking: 二包 amendment must NOT absorb 一包 tender, and amended bid_deadline overwrites
    #    dom_proc_notices_current.bid_submission_at from 2026-12-10 to 2026-12-15.
    t1 = copy.deepcopy(list(tender.facts))
    t1[0]["project_code"] = {"value": "W15C-LOT-001", "prov": prov}
    t1[0]["title"]["value"] = "某医院检验设备采购项目一包招标公告"
    t1[0]["published_at"] = {"value": "2026-12-01T08:00:00Z", "precision": "second", "prov": prov}
    t1[0]["lots"] = [{"lot_key": "1", "deadlines": [{"id": "ddl_" + "1" * 26, "type": "bid_submission", "at": {"value": "2026-12-10T09:00:00Z", "precision": "second", "prov": prov}}]}]

    a2 = copy.deepcopy(list(tender.facts))
    a2[0]["notice_type"] = "amendment"
    a2[0]["project_code"] = {"value": "W15C-LOT-001", "prov": prov}
    a2[0]["title"]["value"] = "某医院检验设备采购项目二包更正公告"
    a2[0]["published_at"] = {"value": "2026-12-03T08:00:00Z", "precision": "second", "prov": prov}
    a2[0]["lots"] = [{"lot_key": "1", "deadlines": [{"id": "ddl_" + "2" * 26, "type": "bid_submission", "at": {"value": "2026-12-20T09:00:00Z", "precision": "second", "prov": prov}}]}]

    a1 = copy.deepcopy(list(tender.facts))
    a1[0]["notice_type"] = "amendment"
    a1[0]["project_code"] = {"value": "W15C-LOT-001", "prov": prov}
    a1[0]["title"]["value"] = "某医院检验设备采购项目一包更正公告"
    a1[0]["published_at"] = {"value": "2026-12-04T08:00:00Z", "precision": "second", "prov": prov}
    a1[0]["lots"] = [{"lot_key": "1", "deadlines": [{"id": "ddl_" + "3" * 26, "type": "bid_submission", "at": {"value": "2026-12-15T09:00:00Z", "precision": "second", "prov": prov}}]}]

    ft1 = _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w15c-t1", facts=tuple(t1)))[0]
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w15c-a2", facts=tuple(a2)))[0]
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w15c-a1", facts=tuple(a1)))[0]

    (proj,) = _projects(plane)
    assert proj["stage"] == "amended"
    assert [l["lot_key"] for l in proj["lots"]] == ["seg:1", "seg:2"]
    seg1, seg2 = proj["lots"]
    seg1_ddls = {d["at"]["value"] for d in seg1.get("deadlines") or []}
    seg2_ddls = {d["at"]["value"] for d in seg2.get("deadlines") or []}
    assert "2026-12-15T09:00:00Z" in seg1_ddls and "2026-12-20T09:00:00Z" not in seg1_ddls
    assert "2026-12-20T09:00:00Z" in seg2_ddls

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        row = conn.execute(
            text("SELECT bid_submission_at FROM dom_proc_notices_current WHERE fact_id = :id"),
            {"id": ft1["id"]},
        ).mappings().one()
    assert row["bid_submission_at"] == datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)


def test_wave16b_framework_shortlist_stage_and_consortium_and_lot_match(plane):
    from miaoqia.kernel import ids

    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    # 1. framework_shortlist-only award resolves project stage -> 'shortlisted' (not 'awarded'),
    #    and result-notice consortium_terms roster does NOT pollute conditions.consortium_terms.
    fw_facts = copy.deepcopy(list(tender.facts))
    fw_facts[0]["notice_type"] = "award"
    fw_facts[0]["project_code"] = {"value": "W16B-FW-001", "prov": prov}
    fw_facts[0]["title"]["value"] = "某电网公司2026年入围框架招标结果公告"
    fw_facts[0]["lots"] = [{
        "lot_key": "1",
        "name": {"value": "配电网设备入围包", "prov": prov},
        "conditions": {"consortium_terms": {"value": "牵头人：甲公司 成员：乙公司", "prov": prov}},
        "bid_results": [
            {"id": ids.new("bdr"), "stage": "award", "is_winner": True, "result_kind": "framework_shortlist",
             "bidder": {"name_raw": "甲电力设备有限公司", "prov": prov}},
        ],
    }]
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w16b-fw", facts=tuple(fw_facts)))
    projs = _projects(plane)
    fw_proj = [p for p in projs if "入围框架" in p["title"]["value"]][0]
    assert fw_proj["stage"] == "shortlisted"
    assert fw_proj["lots"][0]["status"] == "shortlisted"
    assert "conditions" not in fw_proj["lots"][0]

    # 2. Candidate blank-price consortium folding + Pass 2b unique winner-to-lot match across 2 lots.
    c_facts = copy.deepcopy(list(tender.facts))
    c_facts[0]["notice_type"] = "candidate"
    c_facts[0]["project_code"] = {"value": "W16B-PASS2B-001", "prov": prov}
    c_facts[0]["title"]["value"] = "某大桥两标段中标候选人公示"
    c_facts[0]["lots"] = [
        {
            "lot_key": "标段一",
            "bid_results": [
                {"id": ids.new("bdr"), "stage": "candidate", "rank": 1, "bidder": {"name_raw": "安徽省交通控股集团有限公司", "prov": prov}},
                {"id": ids.new("bdr"), "stage": "candidate", "rank": 1, "bidder": {"name_raw": "安徽交控建设工程集团有限公司", "prov": prov}},
            ],
        },
        {
            "lot_key": "标段二",
            "bid_results": [
                {"id": ids.new("bdr"), "stage": "candidate", "rank": 1, "bidder": {"name_raw": "中铁四局集团有限公司", "prov": prov}},
            ],
        },
    ]
    a_facts = copy.deepcopy(list(tender.facts))
    a_facts[0]["notice_type"] = "award"
    a_facts[0]["project_code"] = {"value": "W16B-PASS2B-001", "prov": prov}
    a_facts[0]["title"]["value"] = "某大桥两标段中标结果公告"
    a_facts[0]["lots"] = [{
        "lot_key": "1",
        "bid_results": [
            {"id": ids.new("bdr"), "stage": "award", "is_winner": True, "result_kind": "contract_award",
             "bidder": {"name_raw": "中铁四局集团有限公司", "prov": prov}},
        ],
    }]
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w16b-c2", facts=tuple(c_facts)))
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w16b-a2", facts=tuple(a_facts)))
    p2_proj = [p for p in _projects(plane) if "某大桥两标段" in p["title"]["value"]][0]
    lots_by_k = {l["lot_key"]: l for l in p2_proj["lots"]}
    assert [m["name_raw"] for m in lots_by_k["标段一"]["candidates"][0]["consortium_members"]] == ["安徽交控建设工程集团有限公司"]
    assert lots_by_k["标段二"]["status"] == "awarded"
    assert any(w["bidder"]["name_raw"] == "中铁四局集团有限公司" for w in lots_by_k["标段二"]["winners"])


def test_tier4_orig_ref_title_fallback_queries_real_pg(plane, monkeypatch):
    """Regression: Tier 4 orig_ref_title canonical-key queries must run in PostgreSQL (no SELECT DISTINCT ORDER BY 42P10)."""
    from miaoqia.domain_intelligence.application import clusters
    from miaoqia.domain_intelligence.application.backfill import relink_pending_notices
    from miaoqia.kernel import ids
    from test_facts import CORPUS
    from miaoqia.evidence.replay import corpus_artifact

    src = "anhui-ggzy-construction"
    pub_tags = (f"public:{src}",)
    art = dataclasses.replace(
        corpus_artifact(CORPUS / "official-building-tender-20261026"),
        source_id=src,
        source_key="tier4-tender-1",
        rights_tags=list(pub_tags),
    )
    with reqctx.use(reqctx.service("evidence-worker")), plane[0].tx() as conn:
        res = plane[2].ingest(conn, art)
    tender = plane[3].extractions.revision(res.revisions[0])
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    # First ingest an amendment BEFORE the tender exists so it stays pending_buyer in dom_notice_links
    # and exercises relink_pending_notices end-to-end once dom_notice_canonical_keys is populated.
    orig_ref = "安徽省某示范大学附属医院综合医疗大楼智能化工程项目A"
    amd_rev_facts = copy.deepcopy(list(tender.facts))
    amd_rev_facts[0]["notice_type"] = "amendment"
    amd_rev_facts[0].pop("project_code", None)
    amd_rev_facts[0].pop("notice_code", None)
    amd_rev_facts[0].pop("buyer", None)
    amd_rev_facts[0]["title"] = {"value": "关于某工程项目的更正澄清公告", "prov": prov}
    amd_rev_facts[0]["amendment"] = {
        "original_reference": {"value": orig_ref, "prov": prov},
        "amends_notice_ids": [],
        "changes": [],
    }
    amd_rev = dataclasses.replace(tender, id=ids.new("exr"), source_key="t4-amd-pending", facts=tuple(amd_rev_facts))
    orig_get_rev = plane[3].extractions.revision
    monkeypatch.setattr(plane[3].extractions, "revision", lambda rid: amd_rev if rid == amd_rev.id else orig_get_rev(rid))
    _materialize(plane, amd_rev)

    t_facts = copy.deepcopy(list(tender.facts))
    t_facts[0]["notice_type"] = "tender"
    t_facts[0]["project_code"] = {"value": "T4-PG-2026-001", "prov": prov}
    t_facts[0]["buyer"] = {"name_raw": "安徽省某示范大学附属医院", "prov": prov}
    t_facts[0]["title"] = {"value": "安徽省某示范大学附属医院综合医疗大楼智能化工程项目", "prov": prov}
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="t4-tender", facts=tuple(t_facts)))

    (proj,) = _projects(plane)
    # Populate dom_notice_canonical_keys so use_ck=True is active.
    with reqctx.use(reqctx.service("domain-intelligence")):
        clusters.backfill_clusters(plane[1])

    # Amendment without code whose original_reference slightly differs from tender title so Dice fallback runs.
    # Branch A: pending_project_code + buyer present -> buyer_bqs non-empty (t4_queries[1])
    amd_with_buyer = copy.deepcopy(list(tender.facts))
    amd_with_buyer[0]["id"] = ids.new("ntc")
    amd_with_buyer[0]["notice_type"] = "amendment"
    amd_with_buyer[0]["classification"] = "public"
    amd_with_buyer[0]["rights_tags"] = list(pub_tags)
    amd_with_buyer[0].pop("project_code", None)
    amd_with_buyer[0].pop("notice_code", None)
    amd_with_buyer[0]["buyer"] = {"name_raw": "安徽省某示范大学附属医院", "prov": prov}
    amd_with_buyer[0]["title"] = {"value": "关于智能化工程项目的更正公告", "prov": prov}
    amd_with_buyer[0]["amendment"] = {"original_reference": {"value": orig_ref, "prov": prov}}

    # Branch B: pending_buyer + no buyer -> buyer_bqs empty (t4_queries else branch)
    amd_no_buyer = copy.deepcopy(amd_with_buyer)
    amd_no_buyer[0]["id"] = ids.new("ntc")
    amd_no_buyer[0].pop("buyer", None)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        hit_a = projects._resolve_fallback_project_id(conn, src, amd_with_buyer[0], "pending_project_code")
        hit_b = projects._resolve_fallback_project_id(conn, src, amd_no_buyer[0], "pending_buyer")
    assert hit_a == (proj["id"], "explicit_reference", 0.90, "tier4_amendment_orig_title")
    assert hit_b == (proj["id"], "explicit_reference", 0.90, "tier4_amendment_orig_title")

    # End-to-end relink_pending_notices must resolve the pending amendment via Tier 4 without 42P10.
    with reqctx.use(reqctx.service("domain-intelligence")):
        summary = relink_pending_notices(plane[1], plane[3].extractions, batch_size=10)
    assert summary["confirmed"] >= 1
    (proj_after,) = _projects(plane)
    assert len(proj_after["notice_ids"]) == 2


def test_wave17b2_linking_lot_codes_candidate_merge_and_rebid_deadlines_real_pg(plane):
    """Wave 17B-2: project_owner fallback, sub-lot suffix codes, forward+reverse pending_buyer linking, drifted-buyer adoption, DCS-TJ-SG01/02 lot split, candidate Pass 2/2b merge, and consultation rebid deadlines."""
    from miaoqia.domain_intelligence.domain.notice_projection import derive_project_effective_deadlines
    from miaoqia.kernel import ids

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    src = "anhui-ggzy-construction"
    rights = (f"public:{src}",)

    def _mk(rev_tpl, key, *, ntype=None, code=None, buyer=None, project_owner=None, title="", lots=None, pub_at="2026-10-10T08:00:00Z", drop_buyer=False, drop_code=False):
        f = copy.deepcopy(list(rev_tpl.facts))
        if ntype is not None:
            f[0]["notice_type"] = ntype
        if drop_code:
            f[0].pop("project_code", None)
        elif code is not None:
            f[0]["project_code"] = {"value": code, "prov": prov}
        if drop_buyer:
            f[0].pop("buyer", None)
        elif buyer is not None:
            f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        if project_owner is not None:
            f[0]["project_owner"] = {"name_raw": project_owner, "prov": prov}
        if title:
            f[0]["title"] = {"value": title, "prov": prov}
        if lots is not None:
            f[0]["lots"] = lots
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(rev_tpl, id=ids.new("exr"), source_id=src, source_key=key, rights_tags=rights, facts=tuple(f))
        return _materialize(plane, rev)[0]

    # 1. project_owner fallback + lot sub-code ("2026ABC-01" under "2026ABC")
    n_po = _mk(
        tender, "w17b2-po-1", code="2026ABC", drop_buyer=True, project_owner="某市城市更新建设中心",
        title="某市城市更新配套路网建设工程招标公告",
        lots=[{"lot_key": "1", "project_code": {"value": "2026ABC-01", "prov": prov}}],
    )
    assert any(p["project_code"]["value"] == "2026ABC" and p["buyer"]["name_raw"] == "某市城市更新建设中心" for p in _projects(plane))

    # 2. Reverse-linking: pending_buyer candidate BEFORE tender, AND pending_buyer award AFTER tender
    n_cand_pre = _mk(
        award, "w17b2-rev-cand", ntype="candidate", drop_buyer=True, code="W17B2-REV-2026-1001-01",
        title="某园区智慧管网二期工程评标结果候选人公示",
        pub_at="2026-10-08T08:00:00Z",
        lots=[{
            "lot_key": "1",
            "bid_results": [{"id": ids.new("bdr"), "stage": "candidate", "rank": 1, "bidder": {"name_raw": "中建某局集团有限公司", "prov": prov}}],
        }],
    )
    n_tender_rev = _mk(
        tender, "w17b2-rev-t", code="W17B2-REV-2026-1001", buyer="某高新区管委会",
        title="某园区智慧管网二期工程施工招标公告",
        pub_at="2026-10-01T08:00:00Z",
        lots=[{"lot_key": "seg:1", "name": {"value": "管网施工第一标段", "prov": prov}}],
    )
    n_award_post = _mk(
        award, "w17b2-rev-aw", ntype="award", drop_buyer=True, drop_code=True,
        title="某园区智慧管网二期工程施工中标结果公告",
        pub_at="2026-10-15T08:00:00Z",
        lots=[{"lot_key": "1", "bid_results": [{"id": ids.new("bdr"), "stage": "award", "is_winner": True, "bidder": {"name_raw": "中建某局集团有限公司", "prov": prov}}]}],
    )
    # 3. Drifted buyer / whole-vs-lot same-source adoption (different buyer string but substring/high-dice + same code_base_norm)
    n_award_drift = _mk(
        award, "w17b2-rev-drift", ntype="award", code="W17B2-REV-2026-1001-01", buyer="某高新区管委会(基建办)",
        title="某园区智慧管网二期工程施工合同结果补充公告",
        pub_at="2026-10-18T08:00:00Z",
        lots=[{"lot_key": "1"}],
    )
    p_rev = next(p for p in _projects(plane) if p["project_code"]["value"] == "W17B2-REV-2026-1001")
    assert set(p_rev["notice_ids"]) == {n_tender_rev["id"], n_cand_pre["id"], n_award_post["id"], n_award_drift["id"]}
    assert len(p_rev["lots"]) == 1
    assert p_rev["lots"][0]["candidates"][0]["bidder"]["name_raw"] == "中建某局集团有限公司"

    # 4. Alphanumeric lot codes (DCS-TJ-SG01 & DCS-TJ-SG02) must NOT fold under lot_key="1"
    _mk(
        tender, "w17b2-sg01", code="SG-SPLIT-2026", buyer="某高铁建设公司",
        title="某铁路工程（DCS-TJ-SG01）施工招标公告", pub_at="2026-10-01T08:00:00Z",
        lots=[{"lot_key": "1"}],
    )
    _mk(
        tender, "w17b2-sg02", code="SG-SPLIT-2026", buyer="某高铁建设公司",
        title="某铁路工程（DCS-TJ-SG02）施工招标公告", pub_at="2026-10-02T08:00:00Z",
        lots=[{"lot_key": "1"}],
    )
    p_sg = next(p for p in _projects(plane) if p["project_code"]["value"] == "SG-SPLIT-2026")
    assert {l["lot_key"] for l in p_sg["lots"]} == {"DCS-TJ-SG01", "DCS-TJ-SG02"}

    # 5. Implicit consultation rebid ("第二次") isolates Round 2 in both stage and derive_project_effective_deadlines
    m1 = {
        "id": ids.new("ntc"), "notice_type": "consultation", "title": {"value": "某系统升级改造项目竞争性磋商公告"},
        "published_at": {"value": "2026-11-01T08:00:00Z"},
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2026-11-10T01:00:00Z"}}]}],
    }
    m2 = {
        "id": ids.new("ntc"), "notice_type": "consultation", "title": {"value": "某系统升级改造项目（第二次）竞争性磋商公告"},
        "published_at": {"value": "2026-11-15T08:00:00Z"},
        "lots": [{"lot_key": "1", "deadlines": [{"type": "bid_submission", "at": {"value": "2026-11-28T01:00:00Z"}}]}],
    }
    r_idx, active_m = projects._active_round_members([m1, m2])
    assert r_idx == 1 and [m["id"] for m in active_m] == [m2["id"]]
    assert derive_project_effective_deadlines("announced", [m1, m2])["bid_submission_at"] == "2026-11-28T01:00:00Z"

    # 6. Classification / rights_tags provenance boundary: restricted notice sharing HE base code must NOT taint public pp_*
    _mk(
        tender, "w17b2-isol-pub", code="W17B2-ISOL-2026-1001", buyer="某公立医院",
        title="某公立医院CT设备采购招标公告", pub_at="2026-10-01T08:00:00Z",
    )
    f_rest = copy.deepcopy(list(award.facts))
    f_rest[0]["notice_type"] = "award"
    f_rest[0]["classification"] = "restricted"
    f_rest[0]["rights_tags"] = ["internal:secret"]
    f_rest[0]["project_code"] = {"value": "W17B2-ISOL-2026-1001-01", "prov": prov}
    f_rest[0]["buyer"] = {"name_raw": "某公立医院(内控)", "prov": prov}
    f_rest[0]["title"] = {"value": "某公立医院CT设备采购结果公告", "prov": prov}
    rev_rest = dataclasses.replace(
        award, id=ids.new("exr"), source_id=src, source_key="w17b2-isol-rest",
        rights_tags=("internal:secret",), facts=tuple(f_rest),
    )
    _materialize(plane, rev_rest)
    p_isol_pub = next(p for p in _projects(plane) if p["project_code"]["value"] == "W17B2-ISOL-2026-1001")
    assert len(p_isol_pub["notice_ids"]) == 1
    assert p_isol_pub["classification"] == "public"
    assert p_isol_pub["rights_tags"] == [f"public:{src}"]


def test_wave17e_cross_portal_linking_and_multilot_candidate_retention_real_pg(plane):
    """Wave 17E: cross-source HE linking (fallback & adopt), public-only guard, and Pass 2c multi-lot consolidated candidates."""
    from miaoqia.domain_intelligence.application.clusters import backfill_clusters
    from miaoqia.evidence.replay import corpus_artifact
    from miaoqia.kernel import ids, reqctx

    src_origin = "anhui-ggzy-construction"
    src_agg = "national-public-resources"
    sample_revs = {}
    def _mk(rev_kind, src_id, key, *, ntype, code, buyer, title, lots=None, drop_buyer=False, pub_at="2026-11-10T08:00:00Z", loc=("340100", "合肥市")):
        art = dataclasses.replace(
            corpus_artifact(CORPUS / f"official-building-{rev_kind}-20261026"),
            source_id=src_id,
            source_key=key,
            rights_tags=(f"public:{src_id}",),
        )
        with reqctx.use(reqctx.service("evidence-worker")), plane[0].tx() as conn:
            res = plane[2].ingest(conn, art)
        rev_tpl = plane[3].extractions.revision(res.revisions[0])
        prov = copy.deepcopy(rev_tpl.facts[0]["title"]["prov"])
        f = copy.deepcopy(list(rev_tpl.facts))
        f[0]["notice_type"] = ntype
        f[0]["classification"] = "public"
        f[0]["rights_tags"] = [f"public:{src_id}"]
        if code:
            f[0]["project_code"] = {"value": code, "prov": prov}
        else:
            f[0].pop("project_code", None)
        if drop_buyer:
            f[0].pop("buyer", None)
        else:
            f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["location"] = {"code": loc[0], "name_raw": loc[1], "prov": prov}
        if lots is not None:
            f[0]["lots"] = lots
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(rev_tpl, facts=tuple(f))
        sample_revs["prov"] = prov
        return _materialize(plane, rev)[0]

    # 1. Origin tender creates pp_*; build canonical keys; both buyerless aggregator and drifted-buyer
    #    cross-source HE mirrors adopt immediately on ingest (and stay unified across consolidate_split_projects).
    n_t = _mk("tender", src_origin, "w17e-orig-t", ntype="tender", code="2026BFFAZ51573", buyer="合肥城建投资控股有限公司", title="某公园绿地提升工程招标公告")
    prov = sample_revs["prov"]
    with reqctx.use(reqctx.service("domain-intelligence")):
        backfill_clusters(plane[1], batch_size=50)
    n_agg_no_buyer = _mk(
        "award", src_agg, "w17e-agg-nb", ntype="award", code="2026BFFAZ51573", buyer="",
        drop_buyer=True, title="某公园绿地提升工程中标结果公告", pub_at="2026-11-20T08:00:00Z",
    )
    n_agg_drift = _mk(
        "award", "hefei-ggzy-engineer", "w17e-hefei-aw", ntype="award", code="2026BFFAZ51573",
        buyer="合肥城建投资控股有限公司(项目办)", title="某公园绿地提升工程补充中标公告", pub_at="2026-11-22T08:00:00Z",
    )
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pid_orig = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :id"), {"id": n_t["id"]}).scalar_one()
        pid_agg = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :id"), {"id": n_agg_no_buyer["id"]}).scalar_one()
        pid_hf = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :id"), {"id": n_agg_drift["id"]}).scalar_one()
    assert pid_orig is not None and pid_agg == pid_orig and pid_hf == pid_orig
    from miaoqia.domain_intelligence.application import backfill
    with reqctx.use(reqctx.service("domain-intelligence")):
        backfill_clusters(plane[1], batch_size=50)
        backfill.consolidate_split_projects(plane[1], plane[3].extractions, batch_size=50, dry_run=False)
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pid_hf_after = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :id"), {"id": n_agg_drift["id"]}).scalar_one()
    assert pid_hf_after == pid_orig

    # 2. Multi-lot tender (12 lots) + single consolidated candidate notice (10 candidates, 1 lot) -> Pass 2c retains lot "all" with 10 candidates
    multi_lots = [{"lot_key": str(i), "name": {"value": f"标段{i}", "prov": prov}} for i in range(1, 13)]
    cand_results = [
        {"id": ids.new("bdr"), "stage": "candidate", "rank": i, "bidder": {"name_raw": f"候选供应商{i}有限公司", "prov": prov}}
        for i in range(1, 11)
    ]
    _mk(
        "tender", src_origin, "w17e-ml-t", ntype="tender", code="GZDW-2026-ML01", buyer="某省电网有限公司",
        title="某电网2026年第三批技术服务公开招标公告", lots=multi_lots,
    )
    _mk(
        "award", src_origin, "w17e-ml-c", ntype="candidate", code="GZDW-2026-ML01", buyer="某省电网有限公司",
        title="某电网2026年第三批技术服务公开招标中标候选人公示",
        lots=[{"lot_key": "1", "bid_results": cand_results}],
        pub_at="2026-11-25T08:00:00Z",
    )
    p_ml = next(p for p in _projects(plane) if p.get("project_code", {}).get("value") == "GZDW-2026-ML01")
    assert len(p_ml["lots"]) == 13
    all_lot = next(l for l in p_ml["lots"] if l["lot_key"] == "all")
    assert len(all_lot["candidates"]) == 10

    # 3. Buyerless codeless cross-portal cluster sibling adopts public-only pp_ cleanly on relink
    src_zj = "zhejiang-ggzy"
    n_cl_orig = _mk("tender", src_zj, "w17e-cl-t", ntype="tender", code="ZJGGZY-2026-CL09", buyer="平阳县人民医院医共体", title="平阳县人民医院医共体服务能力提升工程招标公告", loc=("330326", "平阳县"))
    n_cl_agg = _mk("award", src_agg, "w17e-cl-c", ntype="candidate", code="", buyer="", drop_buyer=True, title="平阳县人民医院医共体服务能力提升工程中标候选人公示", pub_at="2026-11-26T08:00:00Z", loc=("330326", "平阳县"))
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        cl_pid = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :id"), {"id": n_cl_orig["id"]}).scalar_one()
        cid_shared = conn.execute(text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = :id"), {"id": n_cl_orig["id"]}).scalar_one_or_none()
        if cid_shared is None:
            cid_shared = ids.new("pcl")
            conn.execute(text("INSERT INTO dom_project_clusters(cluster_id, scope, province_prefix, title_norm, member_count) VALUES (:c, 'main', '33', '平阳县人民医院医共体服务能力提升工程', 2) ON CONFLICT DO NOTHING"), {"c": cid_shared})
            conn.execute(text("INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_rule, confidence) VALUES (:c, :f1, :s1, 'manual', 1.0), (:c, :f2, :s2, 'title', 0.95) ON CONFLICT DO NOTHING"), {"c": cid_shared, "f1": n_cl_orig["id"], "s1": src_zj, "f2": n_cl_agg["id"], "s2": src_agg})
    with reqctx.use(reqctx.service("domain-intelligence")):
        backfill_clusters(plane[1], batch_size=50)
        n_cl_agg_no_loc = copy.deepcopy(n_cl_agg)
        n_cl_agg_no_loc.pop("project_code", None)
        n_cl_agg_no_loc.pop("location", None)
        with plane[1].tx() as conn:
            fb_cl = projects._resolve_fallback_project_id(conn, src_agg, n_cl_agg_no_loc, "pending_buyer")
    assert fb_cl is not None and fb_cl[0] == cl_pid and fb_cl[3] == "tier2_cross_source_cluster_sibling"


def test_wave18b_lot_dedup_contract_winner_and_non_elig_requirements(plane):
    """Wave 18B: canonical lot key unification, contract winner price/items backfill, disqualification scrub, and no phantom k:all."""
    from miaoqia.domain_intelligence.application import projects
    from miaoqia.kernel import ids, reqctx

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    src = "anhui-ggzy-construction"

    def _mat(tpl, key, *, ntype, code, buyer, title, lots=None, contract=None, pub_at="2026-10-01T08:00:00Z"):
        f = copy.deepcopy(list(tpl.facts))
        f[0]["notice_type"] = ntype
        f[0]["classification"] = "public"
        f[0]["rights_tags"] = [f"public:{src}"]
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        if lots is not None:
            f[0]["lots"] = lots
        else:
            f[0].pop("lots", None)
        if contract is not None:
            f[0]["contract"] = contract
        else:
            f[0].pop("contract", None)
        rev = dataclasses.replace(tpl, id=ids.new("exr"), source_id=src, source_key=key, rights_tags=(f"public:{src}",), facts=tuple(f))
        return _materialize(plane, rev)[0]

    # 1. Canonical lot keys ("01" + "标段一") + contract winner price/awarded_items backfill + award requirement block
    _mat(
        tender, "w18b-lot-t", ntype="tender", code="W18B-LOT-01", buyer="某大学", title="某大学科研仪器采购招标公告",
        lots=[{"lot_key": "01", "name": {"value": "质谱仪包", "prov": prov}, "requirements": [{"id": ids.new("req"), "kind": "qualification", "text": {"value": "具备仪器销售资质", "prov": prov}}]}],
    )
    _mat(
        award, "w18b-lot-a", ntype="award", code="W18B-LOT-01", buyer="某大学", title="某大学科研仪器采购中标公告",
        pub_at="2026-10-15T08:00:00Z",
        lots=[{
            "lot_key": "标段一",
            "name": {"value": "质谱仪包", "prov": prov},
            "requirements": [{"id": ids.new("req"), "kind": "qualification", "text": {"value": "投标人不满足招标文件要求被否决", "prov": prov}}],
            "bid_results": [{"id": ids.new("bdr"), "stage": "award", "is_winner": True, "bidder": {"name_raw": "甲科学仪器有限公司", "prov": prov}}],
        }],
    )
    _mat(
        award, "w18b-lot-c", ntype="contract", code="W18B-LOT-01", buyer="某大学", title="某大学科研仪器采购合同公告",
        pub_at="2026-10-25T08:00:00Z",
        contract={
            "id": ids.new("ctr"),
            "supplier": {"name_raw": "甲科学仪器有限公司", "prov": prov},
            "amount": {"value": "1980000", "currency": "CNY", "prov": prov},
            "amount_kind": "total",
            "amount_kind_prov": prov,
            "items": [{"name": {"value": "高分辨质谱仪", "prov": prov}, "brand": {"value": "赛默飞", "prov": prov}}],
        },
        lots=[{"lot_key": "1"}],
    )
    p = next(x for x in _projects(plane) if (x.get("project_code") or {}).get("value") == "W18B-LOT-01")
    assert len(p["lots"]) == 1
    lot = p["lots"][0]
    assert len(lot["winners"]) == 1
    assert lot["winners"][0]["price"]["value"] == "1980000"
    assert lot["winners"][0]["awarded_items"][0]["brand"]["value"] == "赛默飞"
    assert [r["text"]["value"] for r in lot["requirements"]] == ["具备仪器销售资质"]

    # 2. All lots won + unconfirmed candidate notice must NOT spawn phantom k:all
    m_t = {"id": "ntc_1", "notice_type": "tender", "title": {"value": "两包项目"}, "lots": [
        {"lot_key": "1", "name": {"value": "包一"}},
        {"lot_key": "2", "name": {"value": "包二"}},
    ]}
    m_a = {"id": "ntc_2", "notice_type": "award", "title": {"value": "两包中标"}, "lots": [
        {"lot_key": "1", "name": {"value": "包一"}, "bid_results": [{"id": ids.new("bdr"), "stage": "award", "is_winner": True, "bidder": {"name_raw": "A公司"}}]},
        {"lot_key": "2", "name": {"value": "包二"}, "bid_results": [{"id": ids.new("bdr"), "stage": "award", "is_winner": True, "bidder": {"name_raw": "B公司"}}]},
    ]}
    m_c = {"id": "ntc_3", "notice_type": "candidate", "title": {"value": "候选公示"}, "lots": [
        {"lot_key": "1", "bid_results": [{"id": ids.new("bdr"), "stage": "candidate", "rank": 1, "bidder": {"name_raw": "C公司"}}]},
    ]}
    grouped, _, _ = projects._collect_group_project_lots([m_t, m_a, m_c], "pp_01M89W00000000000000000001", 1)
    assert [l["lot_key"] for l in grouped] == ["1", "2"]


def test_w19_online_same_source_cluster_adoption_and_rights_guard(plane):
    """Wave 19 WS-4: online aggregate_notice adopts unique same-source cluster sibling pp_ while isolating cross-source & non-public."""
    from miaoqia.kernel import ids, reqctx

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    src_a, src_b = "zhejiang-zfcg", "anhui-ggzy-construction"

    def _mat(tpl, src_id, key, *, ntype, code, buyer, title, classification="public", rtags=None):
        f = copy.deepcopy(list(tpl.facts))
        f[0]["notice_type"] = ntype
        f[0]["classification"] = classification
        f[0]["rights_tags"] = list(rtags or [f"public:{src_id}"])
        f[0]["project_code"] = {"value": code, "prov": prov}
        f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        f[0]["published_at"] = {"value": "2026-11-01T08:00:00Z", "precision": "second", "prov": prov}
        rev = dataclasses.replace(
            tpl,
            id=ids.new("exr"),
            source_id=src_id,
            source_key=key,
            rights_tags=tuple(rtags or [f"public:{src_id}"]),
            facts=tuple(f),
        )
        return _materialize(plane, rev)[0]

    # Case A: same-source cluster sibling adopts online during ingest even when project_code drifted
    t_pub = _mat(tender, src_a, "w19-cl-pub-t", ntype="tender", code="W19-CL-888", buyer="浙江某医院", title="浙江某医院检验流水线采购项目招标公告")
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pub_pid = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :id"), {"id": t_pub["id"]}).scalar_one()
    a_same = _mat(award, src_a, "w19-cl-pub-a", ntype="award", code="W19-CL-888-AW", buyer="浙江某医院", title="浙江某医院检验流水线采购项目中标公告")
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        adopted_pid = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :id"), {"id": a_same["id"]}).scalar_one()
    assert adopted_pid == pub_pid

    # Case B: restricted/licensed or cross-source notice MUST NOT cross-adopt online
    a_priv = _mat(award, src_b, "w19-cl-priv-a", ntype="award", code="W19-CL-888", buyer="浙江某医院", title="浙江某医院检验流水线采购项目合同公告", classification="restricted", rtags=["tenant:t1"])
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        priv_pid = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :id"), {"id": a_priv["id"]}).scalar_one()
    assert priv_pid != pub_pid


def test_r22_r5_prepare_facts_batch_bundle_cluster_and_link_rights_isolation(plane):
    """Real PG: prepare_facts_batch_bundle + resolve_facts_batch_extras never leak denied cluster/project sources."""
    import json
    from miaoqia import evidence
    from miaoqia.domain_intelligence.application import read_transport
    from miaoqia.kernel import ids

    replay(plane[0], plane[2], [CORPUS / "official-building-tender-20261026", CORPUS / "official-award-20261014"])
    revs = [
        plane[3].extractions.revision(e["data"]["revision_ref"])
        for e in _events(plane[0], "evidence.extraction.revised.v1")
    ]
    tender, award = revs[0], revs[1]
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    src_a, src_b = tender.source_id, award.source_id
    assert src_a != src_b

    t_fact = copy.deepcopy(tender.facts[0])
    t_fact["classification"] = "public"
    t_fact["rights_tags"] = [f"public:{src_a}"]
    t_fact["project_code"] = {"value": "R22-ISO-2026-001", "prov": prov}
    t_fact["buyer"] = {"name_raw": "杭州市财政局", "prov": prov}
    t_fact["title"] = {"value": "杭州市政务云平台采购项目招标公告", "prov": prov}
    t_fact["published_at"] = {"value": "2026-11-01T08:00:00Z", "precision": "second", "prov": prov}
    t_rev = dataclasses.replace(
        tender, id=ids.new("exr"), source_key="r22-iso-a",
        rights_tags=(f"public:{src_a}",), facts=(t_fact,),
    )
    (ntc_a,) = _materialize(plane, t_rev)

    a_prov = copy.deepcopy(award.facts[0]["title"]["prov"])
    a_fact = copy.deepcopy(award.facts[0])
    a_fact["classification"] = "public"
    a_fact["rights_tags"] = [f"public:{src_b}"]
    a_fact["project_code"] = {"value": "R22-ISO-2026-001", "prov": a_prov}
    a_fact["buyer"] = {"name_raw": "杭州市财政局", "prov": a_prov}
    a_fact["title"] = {"value": "杭州市政务云平台采购项目中标公告", "prov": a_prov}
    a_fact["published_at"] = {"value": "2026-11-10T08:00:00Z", "precision": "second", "prov": a_prov}
    a_fact["lots"] = [{
        "lot_key": "1",
        "name": {"value": "标段一", "prov": a_prov},
        "bid_results": [{
            "id": ids.new("bdr"),
            "stage": "award",
            "is_winner": True,
            "price_kind": "total",
            "price": {"value": "888888", "currency": "CNY", "prov": a_prov},
            "bidder": {"name_raw": "测试中标泄漏公司", "prov": a_prov},
        }],
    }]
    a_rev = dataclasses.replace(
        award, id=ids.new("exr"), source_key="r22-iso-b",
        rights_tags=(f"public:{src_b}",), facts=(a_fact,),
    )
    (ntc_b,) = _materialize(plane, a_rev)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        existing_cid = conn.execute(
            text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = :fid"),
            {"fid": ntc_a["id"]},
        ).scalar_one_or_none()
        cid = existing_cid or f"pcl_{ids.new('prj')[4:]}"
        if existing_cid is None:
            conn.execute(
                text("""
                    INSERT INTO dom_project_clusters (cluster_id, scope, member_count, rep_fact_id, cluster_stage)
                    VALUES (:cid, 'main', 2, :rep, 'award')
                    ON CONFLICT (cluster_id) DO NOTHING
                """),
                {"cid": cid, "rep": ntc_b["id"]},
            )
        for member_ntc, sid in ((ntc_a, src_a), (ntc_b, src_b)):
            conn.execute(
                text("""
                    INSERT INTO dom_project_cluster_members (
                        cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup
                    ) VALUES (:cid, :fid, :sid, 1, 'code_buyer', 1.0, false)
                    ON CONFLICT (fact_id) DO UPDATE SET cluster_id = EXCLUDED.cluster_id
                """),
                {"cid": cid, "fid": member_ntc["id"], "sid": sid},
            )

    query = domain_intelligence.queries(plane[1], provenance=evidence.source_requirements(plane[0]))

    def _admit(denied: set[str]):
        def admit(operation, inputs, deadline):
            for g in inputs:
                sid = g["source_id"] if isinstance(g, dict) else g.source_id
                if sid in denied:
                    raise PermissionError(f"denied {sid}")
            return lambda remaining: None
        return admit

    ctx = reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")
    req_body = {"basis": {"view": "current", "recorded_cutoff": None}, "items": [{"fact_id": ntc_a["id"], "version": 1}]}

    # 1. src_b denied -> neither project_links nor notice_clusters may leak src_b stage/ids/amounts
    _, fn_deny = read_transport.routes(
        query, plane[3], admit=_admit({src_b}), evidence_groups=lambda ref, deadline: (),
    )["/internal/v1/data/get-facts-batch"]
    with reqctx.use(ctx):
        res_deny = fn_deny(req_body, time.monotonic() + 10.0)
    serialized = json.dumps(res_deny.payload, ensure_ascii=False)
    assert [it["id"] for it in res_deny.payload["items"]] == [ntc_a["id"]]
    assert ntc_b["id"] not in serialized
    assert "awarded" not in serialized
    assert "888888" not in serialized
    assert "测试中标泄漏公司" not in serialized
    assert res_deny.payload["project_links"][ntc_a["id"]]["stage"] == "announced"
    assert res_deny.payload["project_links"][ntc_a["id"]]["notice_count"] == 1
    assert res_deny.payload["notice_clusters"][ntc_a["id"]]["cluster_stage"] == "announced"
    assert res_deny.payload["notice_clusters"][ntc_a["id"]]["member_count"] == 1

    # 2. Both sources admitted -> cluster summary promotes to awarded with member_count=2
    _, fn_allow = read_transport.routes(
        query, plane[3], admit=_admit(set()), evidence_groups=lambda ref, deadline: (),
    )["/internal/v1/data/get-facts-batch"]
    with reqctx.use(ctx):
        res_allow = fn_allow(req_body, time.monotonic() + 10.0)
    assert res_allow.payload["notice_clusters"][ntc_a["id"]]["cluster_stage"] == "awarded"
    assert res_allow.payload["notice_clusters"][ntc_a["id"]]["member_count"] == 2

    # 3. Direct parity check between prepare_facts_batch_bundle + resolve_facts_batch_extras
    #    and prepare_facts_batch_with_preloaded + resolve_facts_batch_extras(preloaded_extras=...)
    with reqctx.use(ctx):
        b_loaded, b_sibs, b_pls, b_temps = query.prepare_facts_batch_bundle([(ntc_a["id"], 1)])
        b_links_deny, b_cl_deny = query.resolve_facts_batch_extras(
            [f for f, _ in b_loaded], approved_sources=frozenset({src_a})
        )
        b_links_allow, b_cl_allow = query.resolve_facts_batch_extras(
            [f for f, _ in b_loaded], approved_sources=frozenset({src_a, src_b})
        )
        p_loaded, p_sibs, p_pls, p_temps, p_raw = query.prepare_facts_batch_with_preloaded([(ntc_a["id"], 1)])
        p_links_deny, p_cl_deny = query.resolve_facts_batch_extras(
            [f for f, _ in p_loaded], approved_sources=frozenset({src_a}), preloaded_extras=p_raw
        )
        p_links_allow, p_cl_allow = query.resolve_facts_batch_extras(
            [f for f, _ in p_loaded], approved_sources=frozenset({src_a, src_b}), preloaded_extras=p_raw
        )
    assert p_loaded == b_loaded
    assert p_sibs == b_sibs
    assert p_pls == b_pls
    assert p_temps == b_temps
    assert p_links_deny == b_links_deny
    assert p_cl_deny == b_cl_deny
    assert p_links_allow == b_links_allow
    assert p_cl_allow == b_cl_allow


def test_r22_r5_approval_code_row_deleted_when_removed(plane):
    """Real PG (P2 #9): dom_project_approval_codes row is deleted when a new project version drops approval_code."""
    from miaoqia.kernel import ids

    tender, _ = _revisions(plane)
    src_id = tender.source_id
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    f1 = copy.deepcopy(tender.facts[0])
    f1["classification"] = "public"
    f1["rights_tags"] = [f"public:{src_id}"]
    f1["project_code"] = {"value": "R22-AC-001", "prov": prov}
    f1["buyer"] = {"name_raw": "杭州市财政局", "prov": prov}
    f1["title"] = {"value": "杭州审批码清理测试项目", "prov": prov}
    f1["approval_code"] = {"value": "2501-330100-04-01-123456", "prov": prov}
    rev1 = dataclasses.replace(
        tender, id=ids.new("exr"), source_id=src_id, source_key="r22-ac-001",
        rights_tags=(f"public:{src_id}",), facts=(f1,),
    )
    (ntc1,) = _materialize(plane, rev1)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pid = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": ntc1["id"]},
        ).scalar_one()
        proj_content = conn.execute(
            text("""
                SELECT v.content
                FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                WHERE f.id = :pid
            """),
            {"pid": pid},
        ).scalar_one_or_none()
        row_v1 = conn.execute(
            text("SELECT approval_code FROM public.dom_project_approval_codes WHERE project_id = :pid"),
            {"pid": pid},
        ).scalar_one_or_none()
    assert ntc1.get("approval_code", {}).get("value") == "2501-330100-04-01-123456"
    assert (proj_content or {}).get("approval_code", {}).get("value") == "2501-330100-04-01-123456"
    assert row_v1 == "2501-330100-04-01-123456"

    f2 = copy.deepcopy(f1)
    f2.pop("approval_code", None)
    rev2 = dataclasses.replace(
        rev1,
        id=ids.new("exr"),
        extractor="proc.llm-cleaner@0.8.0",
        snapshot_seq=(rev1.snapshot_seq or 0) + 1,
        facts=(f2,),
    )
    _materialize(plane, rev2)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        row_v2 = conn.execute(
            text("SELECT approval_code FROM public.dom_project_approval_codes WHERE project_id = :pid"),
            {"pid": pid},
        ).scalar_one_or_none()
    assert row_v2 is None


def test_wave20_per_lot_cand_fold_footnote_retender_buyerless_t1b_and_compat_real_pg(plane):
    """Wave 20 B1/B4: per-(notice, lot) candidate fold + price guard, footnote filter, retender reopen, T1b-cross buyerless, buyer compat."""
    from datetime import datetime, timezone
    from miaoqia.kernel import ids

    # 1. Per-(notice_id, orig_lot_key) fold + distinct-price guard + strip internal keys
    folded = projects._fold_same_rank_candidate_consortiums([
        {"stage": "candidate", "rank": 1, "_source_notice_id": "ntc_1", "_orig_lot_key": "1", "bidder": {"name_raw": "甲联合体牵头"}},
        {"stage": "candidate", "rank": 1, "_source_notice_id": "ntc_1", "_orig_lot_key": "1", "bidder": {"name_raw": "甲联合体成员"}},
        {"stage": "candidate", "rank": 1, "_source_notice_id": "ntc_1", "_orig_lot_key": "2", "bidder": {"name_raw": "二标段第一名"}},
        {"stage": "candidate", "rank": 1, "_source_notice_id": "ntc_2", "_orig_lot_key": "1", "bidder": {"name_raw": "同价不同包A"}, "price": {"value": "100", "currency": "CNY"}},
        {"stage": "candidate", "rank": 1, "_source_notice_id": "ntc_2", "_orig_lot_key": "1", "bidder": {"name_raw": "同价不同包B"}, "price": {"value": "200", "currency": "CNY"}},
    ])
    assert len(folded) == 4
    assert folded[0]["consortium_members"][0]["name_raw"] == "甲联合体成员"
    assert all("_source_notice_id" not in c and "_orig_lot_key" not in c for c in folded)

    # 2. Footnote lot key filter
    assert projects._is_confirmed_notice_lot({"lot_key": "注1：上述金额仅供参考"}, 2) is False
    assert projects._is_confirmed_notice_lot({"lot_key": "标段二"}, 1) is True

    # 3. Chronological re-tender reopening after earlier award
    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    aw_m = copy.deepcopy(award.facts[0])
    aw_m["published_at"] = {"value": "2026-10-05T08:00:00Z", "precision": "second", "prov": prov}
    aw_m["lots"][0]["bid_results"] = [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "某公司", "prov": prov}}]
    re_m = copy.deepcopy(tender.facts[0])
    re_m["title"] = {"value": "某医院设备采购二次招标公告", "prov": prov}
    re_m["published_at"] = {"value": "2026-11-01T08:00:00Z", "precision": "second", "prov": prov}
    assert projects.compute_project_stage([aw_m, re_m]) == "announced"
    assert projects._active_round_members([aw_m, re_m])[1][0]["title"]["value"].endswith("二次招标公告")

    # 4. Cross-source buyer compatibility allows same-USCC & canon org alias while rejecting unrelated buyers
    prev_p = {
        "classification": "public", "rights_tags": ["public:zhejiang-zfcg"],
        "title": {"value": "浙大一院医疗设备采购招标公告"}, "project_code": {"value": "W20-CMP-1"},
        "buyer": {"name_raw": "浙大一院", "prov": prov}, "location": {"code": "330100", "prov": prov},
        "published_at": {"value": "2026-10-01T08:00:00Z"},
    }
    same_alias_n = {
        "classification": "public", "rights_tags": ["public:national-public-resources"],
        "title": {"value": "浙江大学医学院附属第一医院医疗设备采购中标公告"}, "project_code": {"value": "W20-CMP-1"},
        "buyer": {"name_raw": "浙江大学医学院附属第一医院", "prov": prov}, "location": {"code": "330100", "prov": prov},
        "published_at": {"value": "2026-10-10T08:00:00Z"},
    }
    unrelated_n = {
        "classification": "public", "rights_tags": ["public:national-public-resources"],
        "title": {"value": "杭州完全无关商业贸易有限公司医疗设备采购中标公告"}, "project_code": {"value": "W20-CMP-1"},
        "buyer": {"name_raw": "杭州完全无关商业贸易有限公司", "prov": prov}, "location": {"code": "330100", "prov": prov},
        "published_at": {"value": "2026-10-10T08:00:00Z"},
    }
    assert projects._is_project_compatible_for_stitch(
        prev_p, same_alias_n, notice_scope="main", notice_sub=None, max_days=365.0, allow_cross_source_public=True,
    ) is True
    assert projects._is_project_compatible_for_stitch(
        prev_p, unrelated_n, notice_scope="main", notice_sub=None, max_days=365.0, allow_cross_source_public=True,
    ) is False

    # 5. Real PG: Buyerless Tier 1b-cross links high-entropy code >= 12 without minting buyerless pp_*
    he_code = "E3301002026W20T1B01"
    f1 = copy.deepcopy(tender.facts[0])
    f1["classification"] = "public"
    f1["rights_tags"] = ["public:anhui-ggzy-construction"]
    f1["project_code"] = {"value": he_code, "prov": prov}
    f1["buyer"] = {"name_raw": "安徽省立医院", "prov": prov}
    f1["title"] = {"value": "安徽省立医院直线加速器采购招标公告", "prov": prov}
    f1["location"] = {"code": "340100", "name_raw": "合肥市", "prov": prov}
    rev1 = dataclasses.replace(tender, id=ids.new("exr"), source_id="anhui-ggzy-construction", source_key="w20-t1b-1", rights_tags=("public:anhui-ggzy-construction",), facts=(f1,))
    (n1,) = _materialize(plane, rev1)

    f2 = copy.deepcopy(award.facts[0])
    f2["classification"] = "public"
    f2["rights_tags"] = ["public:national-public-resources"]
    f2["project_code"] = {"value": he_code, "prov": prov}
    f2.pop("buyer", None)
    f2["title"] = {"value": "直线加速器采购中标结果公告", "prov": prov}
    f2["location"] = {"code": "340100", "name_raw": "合肥市", "prov": prov}
    rev2 = dataclasses.replace(award, id=ids.new("exr"), source_id="national-public-resources", source_key="w20-t1b-2", rights_tags=("public:national-public-resources",), facts=(f2,))
    (n2,) = _materialize(plane, rev2)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pids = conn.execute(
            text("SELECT fact_id, project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [n1["id"], n2["id"]]},
        ).all()
    pid_map = dict(pids)
    assert pid_map[n1["id"]] is not None and pid_map[n1["id"]] == pid_map[n2["id"]]


def test_wave20_p0_tier1b_cross_and_cluster_bootstrap_real_pg(plane, monkeypatch):
    """P0 #2: tier1b cross-source fallback stitch, buyerless & multi-member cluster bootstrap, and conflict/subproject guards."""
    import types
    from miaoqia.domain_intelligence.application import backfill, clusters
    from miaoqia.kernel import ids, reqctx

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    revs_map: dict[str, object] = {}

    def _ingest_raw(tpl, src_id, key, *, ntype, code, buyer, title, region="340100", pub_at="2026-10-08T08:00:00Z"):
        f = copy.deepcopy(list(tpl.facts))
        f[0]["notice_type"] = ntype
        if code:
            f[0]["project_code"] = {"value": code, "prov": prov}
        else:
            f[0].pop("project_code", None)
            f[0].pop("notice_code", None)
        if buyer is None:
            f[0].pop("buyer", None)
        elif isinstance(buyer, dict):
            f[0]["buyer"] = {**buyer, "prov": prov}
        else:
            f[0]["buyer"] = {"name_raw": buyer, "prov": prov}
        f[0]["title"] = {"value": title, "prov": prov}
        if region == "000000":
            f[0]["location"] = {"code": "000000", "name_raw": "全国", "prov": prov}
        else:
            f[0]["location"] = {"code": region, "name_raw": "合肥市", "prov": prov}
        f[0]["published_at"] = {"value": pub_at, "precision": "second", "prov": prov}
        rev = dataclasses.replace(tpl, id=ids.new("exr"), source_id=src_id, source_key=key, rights_tags=(f"public:{src_id}",), facts=tuple(f))
        revs_map[rev.id] = rev
        return _materialize(plane, rev)[0]

    ext_reader = types.SimpleNamespace(revision=lambda ref: revs_map.get(ref) or plane[3].extractions.revision(ref))

    # 1. tier1b_cross_source_high_entropy_code for pending_buyer notice referencing existing pure-public pp_* across sources
    t1b_code = "E3401002026T1BCROSS01"
    a1 = _ingest_raw(
        tender, "anhui-ggzy-construction", "p0-t1bc-1",
        ntype="tender", code=t1b_code, buyer="合肥市中心医院", title="合肥市中心医院手术室净化采购招标公告",
    )
    a2 = _ingest_raw(
        award, "national-public-resources", "p0-t1bc-2",
        ntype="award", code=t1b_code, buyer=None, title="手术室净化采购中标公告", pub_at="2026-10-12T08:00:00Z",
    )
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        rows = conn.execute(
            text("SELECT fact_id, project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [a1["id"], a2["id"]]},
        ).all()
    a_pids = dict(rows)
    assert a_pids[a1["id"]] is not None and a_pids[a1["id"]] == a_pids[a2["id"]]
    # Cross-province/wildcard-region buyerless high-entropy code hits tier1b_cross_source_high_entropy_code directly
    t1b_code_wild = "E3401002026T1BCROSS02"
    a3_anchor = _ingest_raw(
        tender, "anhui-ggzy-construction", "p0-t1bc-anchor2",
        ntype="tender", code=t1b_code_wild, buyer="合肥市中心医院", title="合肥市中心医院手术室净化二期采购招标公告",
    )
    a3 = _ingest_raw(
        award, "national-public-resources", "p0-t1bc-3",
        ntype="award", code=t1b_code_wild, buyer=None, title="手术室净化二期采购中标公告",
        region="000000", pub_at="2026-10-13T08:00:00Z",
    )
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        a3_anchor_pid = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": a3_anchor["id"]},
        ).scalar_one()
        a3_pid = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": a3["id"]},
        ).scalar_one()
        a3_reason = conn.execute(
            text("SELECT reason FROM dom_notice_links WHERE notice_id = :nid ORDER BY notice_version DESC LIMIT 1"),
            {"nid": a3["id"]},
        ).scalar_one()
    assert a3_anchor_pid is not None and a3_pid == a3_anchor_pid, f"a3_pid={a3_pid}, a3_reason={a3_reason}"
    assert a3_reason.get("fallback_rule") == "tier1b_cross_source_high_entropy_code", a3_reason
    linked_events = [
        e for e in _events(plane[1], "tendering.project.linked.v1")
        if e["data"]["notice_id"] == a3["id"]
    ]
    assert len(linked_events) == 1
    assert linked_events[0]["data"]["method"] == "project_code"

    # 2. Cluster bootstrap with buyerless siblings sharing high-entropy code in same cluster,
    #    plus subproject isolation (EPC1 pairs vs EPC2 singleton) -> valid 1.5.0 buyerless pp_*
    code_epc = "E4301000001038667"
    with monkeypatch.context() as mp:
        mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: None)
        mp.setattr(projects, "_bootstrap_cluster_project", lambda *a, **k: None)
        b_epc1_a = _ingest_raw(
            tender, "jiangsu-ggzy-construction", "p0-cb-epc1-a",
            ntype="tender", code=code_epc, buyer=None, title="某园区基础设施改造工程-EPC1招标公告", region="320100",
        )
        b_epc1_b = _ingest_raw(
            tender, "national-public-resources", "p0-cb-epc1-b",
            ntype="tender", code=code_epc, buyer=None, title="某园区基础设施改造工程-EPC1招标公告", region="320100",
        )
        b_epc2 = _ingest_raw(
            tender, "national-public-resources", "p0-cb-epc2",
            ntype="tender", code=code_epc, buyer=None, title="某园区基础设施改造工程-EPC2招标公告", region="320100",
        )
        # Separate conflicting-buyer/USCC pair placed directly in one cluster to test _bootstrap_cluster_project guard
        c_u1 = _ingest_raw(
            tender, "anhui-ggzy-construction", "p0-cb-uscc-1",
            ntype="tender", code=None, buyer={"name_raw": "测试冲突医院A", "uscc": "12340000000000001X"}, title="核磁采购招标公告",
        )
        c_u2 = _ingest_raw(
            award, "national-public-resources", "p0-cb-uscc-2",
            ntype="award", code=None, buyer={"name_raw": "测试冲突医院B", "uscc": "12340000000000002Y"}, title="核磁采购中标公告",
        )

    with reqctx.use(reqctx.service("domain-intelligence")):
        clusters.backfill_clusters(plane[1], batch_size=50)
        with plane[1].tx() as conn:
            # Force c_u1 & c_u2 into the same synthetic cluster to exercise _bootstrap_cluster_project conflict rejection
            synth_cid = "pcl_" + ids.new("pcl")[4:]
            conn.execute(
                text("""
                    INSERT INTO dom_project_clusters (
                        cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code,
                        member_count, rep_fact_id, cluster_stage
                    ) VALUES (:cid, 'conflict-test', 'main', '34', false, 2, :rep, 'announced')
                """),
                {"cid": synth_cid, "rep": c_u1["id"]},
            )
            conn.execute(
                text("DELETE FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
                {"fids": [c_u1["id"], c_u2["id"]]},
            )
            for fid_c, sid_c in ((c_u1["id"], "anhui-ggzy-construction"), (c_u2["id"], "national-public-resources")):
                conn.execute(
                    text("""
                        INSERT INTO dom_project_cluster_members (
                            cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup
                        ) VALUES (:cid, :fid, :sid, 0, 'test_synthetic', 0.9, false)
                    """),
                    {"cid": synth_cid, "fid": fid_c, "sid": sid_c},
                )
        res = backfill.relink_pending_notices(plane[1], ext_reader, batch_size=50, force_recheck=True)
    assert res["confirmed"] == 2

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        epc_pids = dict(conn.execute(
            text("SELECT fact_id, project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [b_epc1_a["id"], b_epc1_b["id"], b_epc2["id"]]},
        ).all())
        assert epc_pids[b_epc1_a["id"]] is not None
        assert epc_pids[b_epc1_a["id"]] == epc_pids[b_epc1_b["id"]]
        assert epc_pids[b_epc2["id"]] is None  # EPC2 singleton stays isolated, NOT merged into EPC1

        epc1_proj = projects.fact_version(conn, epc_pids[b_epc1_a["id"]])
        assert epc1_proj is not None and "buyer" not in epc1_proj

        # Conflicting USCCs in same cluster must NOT bootstrap or link a shared project
        conflict_pids = dict(conn.execute(
            text("SELECT fact_id, project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [c_u1["id"], c_u2["id"]]},
        ).all())
        assert conflict_pids[c_u1["id"]] is None and conflict_pids[c_u2["id"]] is None

    # 3. Exercise _bootstrap_cluster_project len(existing_pids)==1 and existing_row!=None attach branches
    with monkeypatch.context() as mp:
        mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: None)
        mp.setattr(projects, "_bootstrap_cluster_project", lambda *a, **k: None)
        b_epc1_c = _ingest_raw(
            award, "national-public-resources", "p0-cb-epc1-c",
            ntype="award", code=code_epc, buyer=None, title="某园区基础设施改造工程-EPC1中标公告", region="320100", pub_at="2026-10-15T08:00:00Z",
        )
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        epc1_cid = conn.execute(
            text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = :fid"),
            {"fid": b_epc1_a["id"]},
        ).scalar_one()
        conn.execute(
            text("""
                INSERT INTO dom_project_cluster_members (
                    cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup
                ) VALUES (:cid, :fid, 'national-public-resources', 0, 'high_entropy_code', 0.9, false)
                ON CONFLICT (fact_id) DO UPDATE SET cluster_id = EXCLUDED.cluster_id
            """),
            {"cid": epc1_cid, "fid": b_epc1_c["id"]},
        )
    with reqctx.use(reqctx.service("domain-intelligence")):
        with monkeypatch.context() as mp:
            mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: None)
            res_attach = backfill.relink_pending_notices(plane[1], ext_reader, batch_size=50, force_recheck=True)
    assert res_attach["confirmed"] >= 1

    # Also exercise existing_row != None branch in _bootstrap_cluster_project (dom_project_keys hits while linked_pid is NULL)
    with monkeypatch.context() as mp:
        mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: None)
        mp.setattr(projects, "_bootstrap_cluster_project", lambda *a, **k: None)
        b_epc1_d = _ingest_raw(
            award, "national-public-resources", "p0-cb-epc1-d",
            ntype="award", code=code_epc, buyer=None, title="某园区基础设施改造工程-EPC1中标补充公告", region="320100", pub_at="2026-10-18T08:00:00Z",
        )
        b_epc1_e = _ingest_raw(
            tender, "jiangsu-ggzy-construction", "p0-cb-epc1-e",
            ntype="tender", code=code_epc, buyer=None, title="某园区基础设施改造工程-EPC1澄清公告", region="320100", pub_at="2026-10-19T08:00:00Z",
        )
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        synth_cid2 = "pcl_" + ids.new("pcl")[4:]
        conn.execute(
            text("""
                INSERT INTO dom_project_clusters (
                    cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code,
                    member_count, rep_fact_id, cluster_stage
                ) VALUES (:cid, 'existing-row-test', 'main', '32', true, 2, :rep, 'awarded')
            """),
            {"cid": synth_cid2, "rep": b_epc1_d["id"]},
        )
        ex_pid = ids.new("pp")
        projects._write_project(
            conn,
            ext_reader.revision(b_epc1_a["revision_ref"]),
            b_epc1_a,
            ex_pid,
            [b_epc1_a],
            None,
            "jiangsu-ggzy-construction:buyer-project-code",
            f"test:ex:{synth_cid2}",
        )
        conn.execute(
            text("""
                INSERT INTO dom_project_keys (namespace, buyer_key, project_code, project_id, rule_version)
                VALUES ('cluster', :bk, :pc, :pid, :rule)
            """),
            {"bk": f"pcl:{synth_cid2}:code:EPC1:", "pc": code_epc, "pid": ex_pid, "rule": projects.RULE},
        )
        for fid_m, sid_m in ((b_epc1_d["id"], "national-public-resources"), (b_epc1_e["id"], "jiangsu-ggzy-construction")):
            conn.execute(
                text("""
                    INSERT INTO dom_project_cluster_members (
                        cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup
                    ) VALUES (:cid, :fid, :sid, 0, 'test_existing_row', 0.9, false)
                    ON CONFLICT (fact_id) DO UPDATE SET cluster_id = EXCLUDED.cluster_id
                """),
                {"cid": synth_cid2, "fid": fid_m, "sid": sid_m},
            )
    with reqctx.use(reqctx.service("domain-intelligence")):
        with monkeypatch.context() as mp:
            mp.setattr(projects, "_resolve_fallback_project_id", lambda *a, **k: None)
            res_ex = backfill.relink_pending_notices(plane[1], ext_reader, batch_size=50, force_recheck=True)
    assert res_ex["confirmed"] >= 2
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pids_cd = dict(conn.execute(
            text("SELECT fact_id, project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [b_epc1_c["id"], b_epc1_d["id"], b_epc1_e["id"]]},
        ).all())
        assert pids_cd[b_epc1_c["id"]] == epc_pids[b_epc1_a["id"]]
        assert pids_cd[b_epc1_d["id"]] == ex_pid
        assert pids_cd[b_epc1_e["id"]] == ex_pid


def test_batch_e4_e5_sole_alnum_lot_merge_and_repeated_broadcast_suppression():
    from decimal import Decimal
    from miaoqia.kernel import ids
    from miaoqia.domain_intelligence.application.projects import _collect_group_project_lots, _pick_project_award_amount

    ev = {"evidence_ref": ids.new("ev")}
    # 1. Sole alphanumeric lot merge: generic "1" + sole "DCS-TJ-SG01" -> single lot "DCS-TJ-SG01"
    m_tender = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA101",
        "notice_type": "tender",
        "title": {"value": "某城市地下管网工程施工招标公告", "prov": ev},
        "lots": [{
            "lot_key": "1",
            "budget": {"value": "5000000", "currency": "CNY", "prov": ev},
            "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-20T01:30:00Z", "precision": "second", "prov": ev}}],
        }],
    }
    m_award = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA102",
        "notice_type": "award",
        "title": {"value": "某城市地下管网工程[DCS-TJ-SG01]中标结果公告", "prov": ev},
        "lots": [{
            "lot_key": "DCS-TJ-SG01",
            "name": {"value": "DCS-TJ-SG01标段", "prov": ev},
            "bid_results": [{
                "stage": "award", "is_winner": True,
                "bidder": {"name_raw": "甲建设工程有限公司", "prov": ev},
                "price": {"value": "4800000", "currency": "CNY", "prov": ev},
                "price_kind": "total",
            }],
        }],
    }
    merged_alnum, _, _ = _collect_group_project_lots([m_tender, m_award], "pp_alnum", 1)
    assert len(merged_alnum) == 1
    assert merged_alnum[0]["lot_key"] == "DCS-TJ-SG01"
    assert merged_alnum[0]["budget"]["value"] == "5000000"
    assert merged_alnum[0]["winners"][0]["bidder"]["name_raw"] == "甲建设工程有限公司"

    # 2. Repeated multi-winner broadcast across separate single-lot award notices collapses once into k:all
    shared_winners = [
        {"stage": "award", "is_winner": True, "bidder": {"name_raw": f"中标单位{i}有限公司", "prov": ev},
         "price": {"value": "1000000", "currency": "CNY", "prov": ev}, "price_kind": "total"}
        for i in range(1, 5)
    ]
    broadcast_members = [
        {
            "id": f"ntc_01JAAAAAAAAAAAAAAAAAAAA20{k}",
            "notice_type": "award",
            "title": {"value": f"某框架采购第{k}标段中标结果公告", "prov": ev},
            "lots": [{"lot_key": str(k), "name": {"value": f"第{k}标段", "prov": ev}, "bid_results": copy.deepcopy(shared_winners)}],
        }
        for k in range(1, 5)
    ]
    merged_bc, _, _ = _collect_group_project_lots(broadcast_members, "pp_broadcast", 1)
    proj_aw = _pick_project_award_amount(broadcast_members, merged_bc)
    assert proj_aw is not None and Decimal(proj_aw["value"]) == Decimal("4000000")
    assert all(l["status"] == "awarded" for l in merged_bc if l["lot_key"] != "all")


def test_e_parity_suzhou_rail_explicit_alnum_lot_merges_into_two_lots():
    """Suzhou North Rail: project_code=='DCS-TJ-SG01' must NOT erase explicit DCS-TJ-SG01标段 lot key."""
    from miaoqia.domain_intelligence.application.projects import _collect_group_project_lots

    ev = {"evidence_ref": "ev_01JAAAAAAAAAAAAAAAAAAAA001"}
    m_tender_sg01 = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA301",
        "notice_type": "tender",
        "project_code": {"value": "DCS-TJ-SG01", "prov": ev},
        "title": {"value": "苏州北站综合交通枢纽工程DCS-TJ-SG01标段施工招标公告", "prov": ev},
        "lots": [{
            "lot_key": "1",
            "name": {"value": "苏州北站综合交通枢纽工程DCS-TJ-SG01标段", "prov": ev},
            "max_price": {"value": "1048000000", "currency": "CNY", "prov": ev},
        }],
    }
    m_cand_sg01 = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA302",
        "notice_type": "candidate",
        "project_code": {"value": "E3205010304000123", "prov": ev},
        "title": {"value": "苏州北站综合交通枢纽工程DCS-TJ-SG01标段中标候选人公示", "prov": ev},
        "lots": [{
            "lot_key": "1",
            "name": {"value": "DCS-TJ-SG01标段", "prov": ev},
            "bid_results": [{
                "stage": "candidate", "rank": 1, "is_winner": True,
                "bidder": {"name_raw": "中铁某局集团有限公司", "prov": ev},
                "price": {"value": "1048000000", "currency": "CNY", "prov": ev},
                "price_kind": "total",
            }],
        }],
    }
    m_cand_sg02 = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA303",
        "notice_type": "candidate",
        "project_code": {"value": "E3205010304000123", "prov": ev},
        "title": {"value": "苏州北站综合交通枢纽工程DCS-TJ-SG02标段中标候选人公示", "prov": ev},
        "lots": [{
            "lot_key": "1",
            "name": {"value": "DCS-TJ-SG02标段", "prov": ev},
            "bid_results": [{
                "stage": "candidate", "rank": 1, "is_winner": True,
                "bidder": {"name_raw": "中交某局集团有限公司", "prov": ev},
                "price": {"value": "984000000", "currency": "CNY", "prov": ev},
                "price_kind": "total",
            }],
        }],
    }
    lots_merged, _, _ = _collect_group_project_lots([m_tender_sg01, m_cand_sg01, m_cand_sg02], "pp_suzhou_rail", 1)
    assert [l["lot_key"] for l in lots_merged] == ["DCS-TJ-SG01", "DCS-TJ-SG02"]
    assert lots_merged[0]["max_price"]["value"] == "1048000000"
    assert lots_merged[0]["status"] == "candidate_published"


def test_batch_f1_paren_hyphen_no_split_zone_sub_lots_and_multilot_title_strip():
    """Batch F1: ignore hyphens inside balanced parens, separate 第一片区/第二片区+sub lots, and strip （采购包2） on multi-lot title."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body, _collect_group_project_lots

    ev = {"method": "rule", "extractor": "test@0.1", "confidence": 0.9, "evidence_ref": "ev_01AAAAAAAAAAAAAAAAAAAAAA"}
    # 1. Parenthetical river-range hyphen must NOT split into sub:中港）...
    m_zxt = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA401",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA401",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA401",
        "notice_type": "tender",
        "title": {"value": "正旭河（人民塘随塘河-中港）河道整治工程电力管线搬迁的招标公告", "prov": ev},
        "lots": [{"lot_key": "1", "name": {"value": "正旭河（人民塘随塘河-中港）河道整治工程电力管线搬迁", "prov": ev}}],
    }
    m_zxa = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA402",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA402",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA402",
        "notice_type": "award",
        "title": {"value": "正旭河（人民塘随塘河-中港）河道整治工程电力管线搬迁的中标（成交）公告", "prov": ev},
        "award_amount": {"value": "14883466.15", "currency": "CNY", "prov": ev},
        "lots": [{
            "lot_key": "1",
            "name": {"value": "正旭河（人民塘随塘河-中港）河道整治工程电力管线搬迁", "prov": ev},
            "bid_results": [{
                "stage": "award", "is_winner": True,
                "bidder": {"name_raw": "上海正旭建设有限公司", "prov": ev},
                "price": {"value": "14883466.15", "currency": "CNY", "prov": ev},
                "price_kind": "total",
            }],
        }],
    }
    lots_zx, _, _ = _collect_group_project_lots([m_zxt, m_zxa], "pp_zhengxu", 1)
    assert [l["lot_key"] for l in lots_zx] == ["1"]
    assert lots_zx[0]["award_amount"]["value"] == "14883466.15"

    # 2. 第一片区/第二片区 combined with -通信/-给排水/-燃气/-中低压电力 yields 7 distinct lots.
    xg_titles = [
        ("ntc_01JAAAAAAAAAAAAAAAAAAAA501", "广州市白云区萧岗村城中村改造项目第一片区第一阶段管线迁改工程设计施工总承包（EPC）-通信招标公告【电子标】"),
        ("ntc_01JAAAAAAAAAAAAAAAAAAAA502", "广州市白云区萧岗村城中村改造项目第一片区第一阶段管线迁改工程设计施工总承包（EPC）-给排水招标公告【电子标】"),
        ("ntc_01JAAAAAAAAAAAAAAAAAAAA503", "广州市白云区萧岗村城中村改造项目第一片区第一阶段管线迁改工程设计施工总承包（EPC）-燃气招标公告【电子标】"),
        ("ntc_01JAAAAAAAAAAAAAAAAAAAA504", "广州市白云区萧岗村城中村改造项目第二片区第一阶段管线迁改工程设计施工总承包（EPC）-通信招标公告【电子标】"),
        ("ntc_01JAAAAAAAAAAAAAAAAAAAA505", "广州市白云区萧岗村城中村改造项目第二片区第一阶段管线迁改工程设计施工总承包（EPC）-燃气招标公告【电子标】"),
        ("ntc_01JAAAAAAAAAAAAAAAAAAAA506", "广州市白云区萧岗村城中村改造项目第二片区第一阶段管线迁改工程设计施工总承包（EPC）-中低压电力招标公告【电子标】"),
        ("ntc_01JAAAAAAAAAAAAAAAAAAAA507", "广州市白云区萧岗村城中村改造项目第二片区第一阶段管线迁改工程设计施工总承包（EPC）-给排水招标公告【电子标】"),
    ]
    xg_members = [{"id": fid, "notice_type": "tender", "title": {"value": t, "prov": ev}, "lots": [{"lot_key": "1"}]} for fid, t in xg_titles]
    lots_xg, _, _ = _collect_group_project_lots(xg_members, "pp_xiaogang", 1)
    assert len(lots_xg) == 7
    assert {l["lot_key"] for l in lots_xg} == {
        "zone:1|sub:通信", "zone:1|sub:给排水", "zone:1|sub:燃气",
        "zone:2|sub:通信", "zone:2|sub:燃气", "zone:2|sub:中低压电力", "zone:2|sub:给排水",
    }

    # 3. Multi-lot title strips single-lot suffix （采购包2） while preserving notice type suffix.
    m_ml1 = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA601",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA601",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA601",
        "notice_type": "tender",
        "title": {"value": "福建省立医院影像设备采购项目（采购包2）公开招标公告", "prov": ev},
        "lots": [{"lot_key": "1", "lot_id": "lot_01JAAAAAAAAAAAAAAAAAAAA601"}, {"lot_key": "3", "lot_id": "lot_01JAAAAAAAAAAAAAAAAAAAA603"}],
        "observed_at": "2026-12-01T08:00:00Z",
    }
    pp_body = _build_project_body([m_ml1], "pp_fujian_ct")
    assert pp_body["title"]["value"] == "福建省立医院影像设备采购项目公开招标公告"


def test_batch_f5_optional_buyer_adoption_and_emall_method_normalization(plane):
    import types
    from sqlalchemy import text
    from miaoqia.domain_intelligence.application import backfill
    from miaoqia.kernel import ids, reqctx

    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    revs_map: dict[str, object] = {}

    # 1. Standalone public buyerless award with informative title/code immediately mints optional-buyer 1.5.0 pp_*
    #    during live ingestion (while short-title buyerless remains pending), and later buyer-bearing tender
    #    adopts that same pp_* cleanly; relink_pending_notices also preserves singleton minting for legacy pending rows.
    aw_f = copy.deepcopy(list(tender.facts))
    aw_f[0]["notice_type"] = "award"
    aw_f[0]["method"] = "comparison"
    aw_f[0].pop("buyer", None)
    aw_f[0]["project_code"] = {"value": "F5-EMALL-2026-001", "prov": prov}
    aw_f[0]["title"]["value"] = "安徽省直单位网上超市电脑耗材采购成交结果公告"
    aw_f[0]["published_at"] = {"value": "2026-12-02T08:00:00Z", "precision": "second", "prov": prov}
    rev_aw = dataclasses.replace(
        tender, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="f5-nb-award", rights_tags=("public:anhui-ggzy-construction",), facts=tuple(aw_f),
    )
    revs_map[rev_aw.id] = rev_aw
    n_aw = _materialize(plane, rev_aw)[0]
    (p1,) = _projects(plane)
    assert p1["notice_ids"] == [n_aw["id"]]
    assert "buyer" not in p1
    assert p1["method"] == "e_mall"

    short_f = copy.deepcopy(list(aw_f))
    short_f[0].pop("project_code", None)
    short_f[0].pop("notice_code", None)
    short_f[0]["title"]["value"] = "招标公告"
    rev_short = dataclasses.replace(
        tender, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="f5-short-nb", rights_tags=("public:anhui-ggzy-construction",), facts=tuple(short_f),
    )
    revs_map[rev_short.id] = rev_short
    _materialize(plane, rev_short)
    assert len(_projects(plane)) == 1

    ext_reader = types.SimpleNamespace(revision=lambda ref: revs_map.get(ref) or plane[3].extractions.revision(ref))
    with reqctx.use(reqctx.service("domain-intelligence")):
        summary = backfill.relink_pending_notices(
            plane[1], ext_reader, batch_size=50, force_recheck=True, mint_singleton_optional_buyer=True,
        )
    assert summary["confirmed"] == 0 and summary["mint_singleton_optional_buyer"] is True
    assert len(_projects(plane)) == 1

    t_f = copy.deepcopy(list(tender.facts))
    t_f[0]["notice_type"] = "tender"
    t_f[0]["method"] = "comparison"
    t_f[0]["project_code"] = {"value": "F5-EMALL-2026-001", "prov": prov}
    t_f[0]["buyer"] = {"name_raw": "安徽省某省直单位", "prov": prov}
    t_f[0]["title"]["value"] = "安徽省直单位网上超市电脑耗材采购招标公告"
    t_f[0]["published_at"] = {"value": "2026-12-01T08:00:00Z", "precision": "second", "prov": prov}
    rev_t = dataclasses.replace(
        tender, id=ids.new("exr"), source_id="anhui-ggzy-construction",
        source_key="f5-nb-tender", rights_tags=("public:anhui-ggzy-construction",), facts=tuple(t_f),
    )
    n_t = _materialize(plane, rev_t)[0]
    (p2,) = _projects(plane)
    assert p2["id"] == p1["id"]
    assert set(p2["notice_ids"]) == {n_aw["id"], n_t["id"]}
    assert p2["buyer"]["name_raw"] == "安徽省某省直单位"
    assert p2["method"] == "e_mall"
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        pids = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
            {"fids": [n_aw["id"], n_t["id"]]},
        ).scalars().all()
    assert pids == [p1["id"], p1["id"]]


def test_m41_pending_conflicting_code_and_qilu_fallback_and_legacy_relink(plane):
    """M4.1: pending_conflicting_code notices bootstrap pp_*, qilu-hospital is in fallback sources, and legacy pending relinks."""
    from miaoqia.domain_intelligence.application import backfill, facts as dom_facts, projects as dom_projects
    from miaoqia.kernel import ids, reqctx

    assert "qilu-hospital" in dom_projects._FALLBACK_PROCUREMENT_SOURCE_IDS

    tender, _ = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])

    # 1. Notice with conflicting lot project_code (pending_conflicting_code) still mints pp_* in real time
    cf_f = copy.deepcopy(list(tender.facts))
    cf_f[0]["project_code"] = {"value": "MAIN-2026-001", "prov": prov}
    cf_f[0]["buyer"] = {"name_raw": "山东大学齐鲁医院", "prov": prov}
    cf_f[0]["title"]["value"] = "齐鲁医院MRI设备维保及配套采购项目招标公告"
    cf_f[0]["lots"] = [
        {"lot_key": "1", "project_code": {"value": "OTHER-999", "prov": prov}, "name": {"value": "标段1", "prov": prov}},
    ]
    cf_rev = dataclasses.replace(
        tender,
        id=ids.new("exr"),
        source_id="anhui-ggzy-construction",
        source_key="m41-conflict-code",
        rights_tags=("public:anhui-ggzy-construction",),
        facts=tuple(cf_f),
    )
    cf_ntc = _materialize(plane, cf_rev)[0]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        cf_pid = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": cf_ntc["id"]},
        ).scalar_one()
    assert isinstance(cf_pid, str) and cf_pid.startswith("pp_")

    # 2. Simulate legacy pending optional-buyer notice inserted with allow_singleton_optional_buyer=False,
    #    then confirm relink_pending_notices(force_recheck=True, mint_singleton_optional_buyer=True) mints its pp_*.
    orig_agg = dom_projects.aggregate_notice
    leg_f = copy.deepcopy(list(tender.facts))
    leg_f[0].pop("buyer", None)
    leg_f[0]["project_code"] = {"value": "LEG-OPT-2026-009", "prov": prov}
    leg_f[0]["title"]["value"] = "历史待归并无采购人医疗设备采购公告"
    leg_rev = dataclasses.replace(
        tender,
        id=ids.new("exr"),
        source_id="anhui-ggzy-construction",
        source_key="m41-legacy-opt-buyer",
        rights_tags=("public:anhui-ggzy-construction",),
        facts=tuple(leg_f),
    )

    def _agg_no_singleton(conn, rev, notice, **kw):
        kw["allow_singleton_optional_buyer"] = False
        return orig_agg(conn, rev, notice, **kw)

    dom_projects.aggregate_notice = _agg_no_singleton
    try:
        leg_ntc = _materialize(plane, leg_rev)[0]
    finally:
        dom_projects.aggregate_notice = orig_agg

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        assert conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": leg_ntc["id"]},
        ).scalar_one() is None

    revs_map = {leg_rev.id: leg_rev}
    import types
    ext_reader = types.SimpleNamespace(revision=lambda ref: revs_map.get(ref) or plane[3].extractions.revision(ref))
    with reqctx.use(reqctx.service("domain-intelligence")):
        rel_res = backfill.relink_pending_notices(
            plane[1], ext_reader, batch_size=50, force_recheck=True, mint_singleton_optional_buyer=True,
        )
    assert rel_res["confirmed"] == 1
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        leg_pid = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": leg_ntc["id"]},
        ).scalar_one()
    assert isinstance(leg_pid, str) and leg_pid.startswith("pp_")
    _ = dom_facts


def test_stage1_batch_pinned_v1_detail_amount_fill_and_short_title_bootstrap_real_pg(plane):
    """Real PG: (1) batch read honors pinned v1 when current_version=2, (2) detail-capture v2 filling blank amount updates pp_*, (3) short-title >=4 named-buyer singleton bootstraps cluster pp_*."""
    from miaoqia import evidence
    from miaoqia.kernel import ids

    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    src = "anhui-ggzy-construction"

    # 1. Batch read pinned v1 even after n1 advances to v2 (pending_revision).
    f1 = copy.deepcopy(list(tender.facts))
    f1[0]["project_code"] = {"value": "BATCH-PIN-2026-01", "prov": prov}
    f1[0]["buyer"] = {"name_raw": "安徽省立医院", "prov": prov}
    f1[0]["title"]["value"] = "安徽省立医院设备采购招标公告"
    f2 = copy.deepcopy(list(award.facts))
    f2[0]["project_code"] = {"value": "BATCH-PIN-2026-01", "prov": prov}
    f2[0]["buyer"] = {"name_raw": "安徽省立医院", "prov": prov}
    f2[0]["title"]["value"] = "安徽省立医院设备采购中标公告"

    r1 = dataclasses.replace(tender, id=ids.new("exr"), source_id=src, source_key="pin-v1-a", rights_tags=(f"public:{src}",), facts=tuple(f1))
    r2 = dataclasses.replace(award, id=ids.new("exr"), source_id=src, source_key="pin-v1-b", rights_tags=(f"public:{src}",), facts=tuple(f2))
    n1_v1 = _materialize(plane, r1)[0]
    n2_v1 = _materialize(plane, r2)[0]

    # Advance n1 to v2 with a conflicting project_code so pp stays pinned to (n1_v1, version=1).
    f1_v2 = copy.deepcopy(f1)
    f1_v2[0]["project_code"] = {"value": "BATCH-PIN-OTHER-99", "prov": prov}
    r1_v2 = dataclasses.replace(r1, id=ids.new("exr"), facts=tuple(f1_v2))
    n1_v2 = _materialize(plane, r1_v2)[0]
    assert n1_v2["version"] == 2

    q = domain_intelligence.queries(
        plane[1],
        provenance=evidence.source_requirements(plane[0]),
        authorize=lambda groups, purpose: True,
    )
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        loaded, _, _, _, _ = q.prepare_facts_batch_with_preloaded([(n1_v1["id"], 1), (n2_v1["id"], 1)])
    assert [(f["id"], f["version"]) for f, _ in loaded] == [(n1_v1["id"], 1), (n2_v1["id"], 1)]

    # 2. Detail-capture v2 (different snapshot_ref) filling budget from None advances pp_* to v2 automatically.
    stub_f = copy.deepcopy(list(tender.facts))
    stub_f[0].pop("budget", None)
    stub_f[0].pop("max_price", None)
    stub_f[0]["lots"] = [{"lot_key": "01", "name": {"value": "核心设备", "prov": prov}}]
    stub_f[0]["project_code"] = {"value": "DETAIL-FILL-2026-01", "prov": prov}
    stub_f[0]["buyer"] = {"name_raw": "宁波市第一医院", "prov": prov}
    stub_f[0]["title"]["value"] = "宁波市第一医院智能化采购招标公告"
    r_stub = dataclasses.replace(tender, id=ids.new("exr"), source_id=src, source_key="detail-fill-1", rights_tags=(f"public:{src}",), facts=tuple(stub_f))
    n_stub = _materialize(plane, r_stub)[0]

    detail_f = copy.deepcopy(stub_f)
    detail_f[0]["budget"] = {"value": "215000000", "currency": "CNY", "raw": "21500万元", "prov": prov}
    r_detail = dataclasses.replace(
        r_stub,
        id=ids.new("exr"),
        snapshot_ref=ids.new("snp"),
        facts=tuple(detail_f),
    )
    n_detail = _materialize(plane, r_detail)[0]
    assert n_detail["version"] == 2
    df_pp = next(p for p in _projects(plane) if (p.get("project_code") or {}).get("value") == "DETAIL-FILL-2026-01")
    assert df_pp["version"] == 2
    assert (df_pp.get("budget") or {}).get("value") == "215000000"
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        dep_ver = conn.execute(
            text("SELECT notice_version FROM dom_project_dependencies WHERE project_id = :p AND project_version = 2 AND notice_id = :n"),
            {"p": df_pp["id"], "n": n_stub["id"]},
        ).scalar_one()
    assert dep_ver == 2

    # 3. Short-title (>=4 core chars) named-buyer singleton candidate notice bootstraps cluster pp_* without polluting dom_project_keys.
    short_f = copy.deepcopy(list(award.facts))
    short_f[0].pop("project_code", None)
    short_f[0]["notice_type"] = "candidate"
    short_f[0]["title"] = {"value": "纵五路南段", "prov": prov}
    short_f[0]["buyer"] = {"name_raw": "徐州市新泉建设发展有限公司", "prov": prov}
    short_f[0]["lots"] = [{"lot_key": "1", "bid_results": short_f[0]["lots"][0]["bid_results"]}]
    r_short = dataclasses.replace(
        award,
        id=ids.new("exr"),
        source_id="jiangsu-ggzy-construction",
        source_key="short-title-singleton-1",
        rights_tags=("public:jiangsu-ggzy-construction",),
        facts=tuple(short_f),
    )
    n_short = _materialize(plane, r_short)[0]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        short_pid = conn.execute(
            text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
            {"fid": n_short["id"]},
        ).scalar_one()
        title_keys = conn.execute(
            text("SELECT count(*) FROM dom_project_keys WHERE project_id = :pid AND project_code LIKE 'title:%'"),
            {"pid": short_pid},
        ).scalar_one()
    assert isinstance(short_pid, str) and short_pid.startswith("pp_")
    assert title_keys == 0

    # 4. Detail-capture v2 (different snapshot_ref) filling buyer/explicit lots/winners without amount change also refreshes pp_*
    win_stub_f = copy.deepcopy(list(award.facts))
    win_stub_f[0]["project_code"] = {"value": "DETAIL-WIN-FILL-2026-01", "prov": prov}
    win_stub_f[0]["buyer"] = {"name_raw": "杭州市第一人民医院", "prov": prov}
    win_stub_f[0]["title"]["value"] = "杭州市第一人民医院超声采购中标公告"
    win_stub_f[0]["lots"] = [{"lot_key": "1"}]
    r_win_stub = dataclasses.replace(award, id=ids.new("exr"), source_id=src, source_key="detail-win-fill-1", rights_tags=(f"public:{src}",), facts=tuple(win_stub_f))
    _materialize(plane, r_win_stub)

    win_detail_f = copy.deepcopy(win_stub_f)
    win_detail_f[0]["lots"] = [{
        "lot_key": "A",
        "name": {"value": "第一包", "prov": prov},
        "bid_results": award.facts[0]["lots"][0]["bid_results"],
    }]
    r_win_detail = dataclasses.replace(
        r_win_stub,
        id=ids.new("exr"),
        snapshot_ref=ids.new("snp"),
        facts=tuple(win_detail_f),
    )
    n_win_detail = _materialize(plane, r_win_detail)[0]
    assert n_win_detail["version"] == 2
    wf_pp = next(p for p in _projects(plane) if (p.get("project_code") or {}).get("value") == "DETAIL-WIN-FILL-2026-01")
    assert wf_pp["version"] == 2
    assert any(l.get("winners") for l in (wf_pp.get("lots") or ()))
    assert any(l.get("lot_key") == "A" for l in (wf_pp.get("lots") or ()))


def test_r30_multilot_lot1_preserved_and_broadcast_winners_collapsed() -> None:
    from miaoqia.domain_intelligence.application.projects import _build_project_body
    from miaoqia.sdk.canon import clean_org_name

    # 1. Org suffix stripping for (无) and lot tags while preserving geographic/branch qualifiers.
    assert clean_org_name("中国建筑第八工程局有限公司(无)") == "中国建筑第八工程局有限公司"
    assert clean_org_name("东华软件股份公司(A包)") == "东华软件股份公司"
    assert clean_org_name("某某科技有限公司(标包1)") == "某某科技有限公司"
    assert clean_org_name("某某科技有限公司(第2标段)") == "某某科技有限公司"
    assert clean_org_name("某某科技有限公司(北京)") == "某某科技有限公司(北京)"

    ev = "ev_" + "A" * 26
    prov = {"method": "rule", "extractor": "test@0.1.0", "confidence": 0.95, "evidence_ref": ev}

    def _aw(idx: int, lk: str, bidder: str, price: str) -> dict:
        return {
            "id": f"ntc_{idx:026d}",
            "version": 1,
            "notice_type": "award",
            "title": {"value": f"甘肃农村商业银行股份有限公司网络安全类服务项目中标公告 标包{lk}", "prov": prov},
            "buyer": {"name_raw": "甘肃农村商业银行股份有限公司", "prov": prov},
            "project_code": {"value": "GS-NSYH-2026-01", "prov": prov},
            "published_at": {"value": "2026-12-10T02:00:00Z", "prov": prov},
            "observed_at": "2026-12-10T03:00:00Z",
            "award_amount": {"value": price, "currency": "CNY", "prov": prov},
            "lots": [
                {
                    "lot_key": lk,
                    "name": {"value": f"标包{lk}", "prov": prov},
                    "bid_results": [
                        {
                            "stage": "award",
                            "is_winner": True,
                            "price_kind": "total",
                            "result_kind": "contract_award",
                            "bidder": {"name_raw": bidder, "prov": prov},
                            "price": {"value": price, "currency": "CNY", "prov": prov},
                        }
                    ],
                }
            ],
        }

    gansu_members = [
        _aw(1, "1", "北京神州绿盟科技有限公司", "776000"),
        _aw(2, "2", "中电鸿信信息科技有限公司", "667000"),
        _aw(3, "3", "南京信同诚信息技术有限公司", "647600"),
        _aw(4, "4", "北京启明星辰信息安全技术有限公司", "823000"),
    ]
    gansu_pp = _build_project_body(gansu_members, "pp_" + "G" * 26)
    gansu_keys = {str(l["lot_key"]) for l in gansu_pp["lots"]}
    assert gansu_keys == {"seg:1", "seg:2", "seg:3", "seg:4"}
    lot_sum = sum(int(float(l["winners"][0]["price"]["value"])) for l in gansu_pp["lots"])
    assert lot_sum == 2913600
    assert int(float(gansu_pp["award_amount"]["value"])) == 2913600

    # 2. Single award notice broadcasting identical 2 winners into both lots collapses once to 'all'.
    bcast_member = {
        "id": f"ntc_{9:026d}",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "钟山实验室高性能计算服务器中标公告", "prov": prov},
        "buyer": {"name_raw": "生物育种钟山实验室", "prov": prov},
        "project_code": {"value": "ZSL-2026-01", "prov": prov},
        "published_at": {"value": "2026-12-10T02:00:00Z", "prov": prov},
        "observed_at": "2026-12-10T03:00:00Z",
        "lots": [
            {
                "lot_key": lk,
                "name": {"value": f"采购包{lk}", "prov": prov},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "中电鸿信信息科技有限公司", "prov": prov},
                        "price": {"value": "5980000", "currency": "CNY", "prov": prov},
                    },
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "南京信同诚信息技术有限公司", "prov": prov},
                        "price": {"value": "3439600", "currency": "CNY", "prov": prov},
                    },
                ],
            }
            for lk in ("1", "2")
        ],
    }
    zsl_pp = _build_project_body([bcast_member], "pp_" + "Z" * 26)
    non_all_with_winners = [
        l for l in zsl_pp["lots"]
        if str(l.get("lot_key")) != "all" and l.get("winners")
    ]
    assert non_all_with_winners == []
    all_lot = [l for l in zsl_pp["lots"] if str(l.get("lot_key")) == "all"]
    assert len(all_lot) == 1
    assert len(all_lot[0]["winners"]) == 2

    # 3. Sparse sibling lots (Lot 1 + Lot 5 without 2/3/4) still preserve Lot 1.
    sparse_members = [
        _aw(11, "1", "企业甲", "100000"),
        _aw(12, "5", "企业乙", "500000"),
    ]
    sparse_pp = _build_project_body(sparse_members, "pp_" + "S" * 26)
    sparse_keys = {str(l["lot_key"]) for l in sparse_pp["lots"]}
    assert sparse_keys == {"seg:1", "seg:5"}
    assert int(float(sparse_pp["award_amount"]["value"])) == 600000


def test_write_project_excludes_staged_members_from_mixed_rights_tags(monkeypatch):
    from types import SimpleNamespace
    from miaoqia.domain_intelligence.application import projects as proj_mod
    from miaoqia.kernel import ids

    captured: dict = {}

    def _fake_write_version(conn, revision, body, **kwargs):
        captured["body"] = body
        captured["rights_tags"] = kwargs.get("rights_tags")
        return {"id": kwargs["fact_id"], "version": 1, "rights_tags": kwargs["rights_tags"], **body}

    dep_fids: list[str] = []
    req_fids: list[str] = []

    class _FakeExec:
        def all(self):
            return []

        def first(self):
            return None

        def mappings(self):
            return self

        def one_or_none(self):
            return None

    class _FakeConn:
        def execute(self, stmt, params=None):
            s = str(stmt)
            if "dom_project_dependencies" in s and isinstance(params, dict) and "n" in params:
                dep_fids.append(params["n"])
            if "dom_version_requirements" in s and isinstance(params, dict) and "i" in params:
                req_fids.append(params["i"])
            return _FakeExec()

    monkeypatch.setattr(proj_mod, "load_default_excluded_sources", lambda: frozenset({"guangxi-government-procurement"}))
    monkeypatch.setattr(proj_mod, "write_version", _fake_write_version)
    monkeypatch.setattr(proj_mod, "_emit", lambda *args, **kwargs: None)
    monkeypatch.setattr("miaoqia.domain_intelligence.application.requirements.put", lambda *args, **kwargs: None)

    ev = ids.new("ev")
    rev = SimpleNamespace(id=ids.new("exr"), snapshot_id=ids.new("snp"), source_id="guangxi-ggzy")
    active_m = {
        "id": ids.new("ntc"),
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "广西某设备采购项目招标公告", "prov": {"evidence_ref": ev}},
        "buyer": {"name_raw": "广西某医院", "prov": {"evidence_ref": ev}},
        "location": {"code": "450100", "prov": {"evidence_ref": ev}},
        "published_at": {"value": "2026-12-07T10:00:00Z", "prov": {"evidence_ref": ev}},
        "observed_at": "2026-12-07T10:05:00Z",
        "rights_tags": ["public:guangxi-ggzy"],
        "classification": "public",
    }
    staged_m = {
        **active_m,
        "id": ids.new("ntc"),
        "rights_tags": ["public:guangxi-government-procurement"],
    }
    proj_mod._write_project(
        _FakeConn(),
        rev,
        active_m,
        "pp_" + "M" * 26,
        [active_m, staged_m],
        None,
        "guangxi-ggzy",
        "k1",
    )
    assert captured["rights_tags"] == ["public:guangxi-ggzy"]
    assert captured["body"]["notice_ids"] == [active_m["id"]]
    assert dep_fids == [active_m["id"]]
    assert req_fids == [active_m["id"]]


def test_contract_broadcast_multi_winner_collapses_into_all_lot():
    from miaoqia.domain_intelligence.application.projects import _build_project_body
    from miaoqia.kernel import ids

    ev = ids.new("ev")
    prov = {"evidence_ref": ev, "method": "rule", "extractor": "test", "confidence": 0.95}
    base = {
        "version": 1,
        "notice_type": "contract",
        "buyer": {"name_raw": "合肥市公安局特巡警支队", "prov": prov},
        "location": {"code": "340100", "prov": prov},
        "rights_tags": ["public:anhui-government-procurement-spa"],
        "classification": "public",
    }
    br1 = {
        "stage": "award",
        "is_winner": True,
        "price_kind": "total",
        "bidder": {"name_raw": "安徽福泽汽车服务有限公司", "prov": prov},
        "price": {"value": "2057.65", "currency": "CNY", "prov": prov},
    }
    br2 = {
        "stage": "award",
        "is_winner": True,
        "price_kind": "total",
        "bidder": {"name_raw": "安徽大联合汽车服务有限公司", "prov": prov},
        "price": {"value": "8437.55", "currency": "CNY", "prov": prov},
    }
    m1 = {
        **base,
        "id": ids.new("ntc"),
        "title": {"value": "车辆维保项目合同1", "prov": prov},
        "published_at": {"value": "2026-11-21T00:00:00+08:00", "prov": prov},
        "observed_at": "2026-11-21T01:00:00Z",
        "lots": [
            {"lot_key": "标项一", "name": {"value": "第1包", "prov": prov}, "bid_results": [br1]},
            {"lot_key": "标项二", "name": {"value": "工时费率", "prov": prov}, "bid_results": [br1]},
            {"lot_key": "标项三", "name": {"value": "材料费率", "prov": prov}, "bid_results": [br1]},
        ],
        "contract": {
            "supplier": {"name_raw": "安徽福泽汽车服务有限公司", "prov": prov},
            "amount": {"value": "2057.65", "currency": "CNY", "prov": prov},
        },
    }
    m2 = {
        **base,
        "id": ids.new("ntc"),
        "title": {"value": "车辆维保项目合同2", "prov": prov},
        "published_at": {"value": "2026-11-22T00:00:00+08:00", "prov": prov},
        "observed_at": "2026-11-22T01:00:00Z",
        "lots": [
            {"lot_key": "1", "name": {"value": "第1包", "prov": prov}, "bid_results": [br2]},
            {"lot_key": "2", "name": {"value": "材料费率", "prov": prov}, "bid_results": [br2]},
            {"lot_key": "3", "name": {"value": "工时费率", "prov": prov}, "bid_results": [br2]},
        ],
        "contract": {
            "supplier": {"name_raw": "安徽大联合汽车服务有限公司", "prov": prov},
            "amount": {"value": "8437.55", "currency": "CNY", "prov": prov},
        },
    }
    pp = _build_project_body([m1, m2], "pp_" + "C" * 26)
    non_all_winners = [l for l in pp["lots"] if str(l.get("lot_key")) != "all" and l.get("winners")]
    assert non_all_winners == []
    all_lot = [l for l in pp["lots"] if str(l.get("lot_key")) == "all"]
    assert len(all_lot) == 1
    assert len(all_lot[0]["winners"]) == 2
    assert float(pp["award_amount"]["value"]) == 10495.2


def test_project_needs_refresh_detects_mixed_staged_rights_tags(monkeypatch):
    from miaoqia.domain_intelligence.application import backfill as bf_mod, projects as proj_mod
    from miaoqia.kernel import ids

    monkeypatch.setattr(proj_mod, "load_default_excluded_sources", lambda: frozenset({"guangxi-government-procurement"}))
    ev = ids.new("ev")
    prov = {"evidence_ref": ev, "method": "rule", "extractor": "test", "confidence": 0.95}
    active_m = {
        "id": ids.new("ntc"),
        "version": 1,
        "revision_ref": ids.new("exr"),
        "notice_type": "tender",
        "title": {"value": "广西某设备采购项目招标公告", "prov": prov},
        "buyer": {"name_raw": "广西某医院", "prov": prov},
        "location": {"code": "450100", "prov": prov},
        "published_at": {"value": "2026-12-07T10:00:00Z", "prov": prov},
        "observed_at": "2026-12-07T10:05:00Z",
        "rights_tags": ["public:guangxi-ggzy"],
        "classification": "public",
    }
    staged_m = {
        **active_m,
        "id": ids.new("ntc"),
        "revision_ref": ids.new("exr"),
        "rights_tags": ["public:guangxi-government-procurement"],
    }
    prev_body = proj_mod._build_project_body([active_m], "pp_" + "R" * 26)
    prev = {
        **prev_body,
        "id": "pp_" + "R" * 26,
        "version": 1,
        "rights_tags": ["public:guangxi-ggzy", "public:guangxi-government-procurement"],
    }
    changed, selected = bf_mod._project_needs_refresh(prev, [active_m, staged_m], "pp_" + "R" * 26)
    assert changed is True
    assert selected is not None and selected["id"] == active_m["id"]


def test_multilot_contract_notices_rollup_lot_and_project_award_amount():
    """Single-lot contract notices on a multi-lot project roll up lot & top-level award_amount without k:all double-count."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body

    ev = {"method": "rule", "extractor": "test@0.1", "confidence": 0.95, "evidence_ref": "ev_01AAAAAAAAAAAAAAAAAAAAAA"}
    m_tender = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA501",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA501",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA501",
        "notice_type": "tender",
        "title": {"value": "某省高标准农田建设项目相关服务项目招标公告", "prov": ev},
        "budget": {"value": "668000", "currency": "CNY", "prov": ev},
        "published_at": {"value": "2026-12-01T00:00:00Z", "prov": ev},
        "observed_at": "2026-12-01T01:00:00Z",
        "rights_tags": ["public:hunan-ggzy"],
        "classification": "public",
        "lots": [{"lot_key": "1", "budget": {"value": "668000", "currency": "CNY", "prov": ev}}],
    }
    m_ctr2 = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA502",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA502",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA502",
        "notice_type": "contract",
        "title": {"value": "某省高标准农田建设项目相关服务项目(包2)合同公告", "prov": ev},
        "published_at": {"value": "2026-12-18T00:00:00Z", "prov": ev},
        "observed_at": "2026-12-18T01:00:00Z",
        "rights_tags": ["public:hunan-ggzy"],
        "classification": "public",
        "contract": {
            "amount": {"value": "417600", "currency": "CNY", "prov": ev},
            "supplier": {"name_raw": "甲勘测监测所有限公司", "prov": ev},
        },
        "lots": [{"lot_key": "1"}],
    }
    m_ctr3 = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA503",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA503",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA503",
        "notice_type": "contract",
        "title": {"value": "某省高标准农田建设项目相关服务项目(包3)合同公告", "prov": ev},
        "published_at": {"value": "2026-12-18T02:00:00Z", "prov": ev},
        "observed_at": "2026-12-18T03:00:00Z",
        "rights_tags": ["public:hunan-ggzy"],
        "classification": "public",
        "contract": {
            "amount": {"value": "449800", "currency": "CNY", "prov": ev},
            "supplier": {"name_raw": "乙勘察设计研究院有限公司", "prov": ev},
        },
        "lots": [{"lot_key": "1"}],
    }
    body = _build_project_body([m_tender, m_ctr2, m_ctr3], "pp_" + "C" * 26)
    assert body["stage"] == "contracted"
    by_lk = {l["lot_key"]: l for l in body["lots"]}
    assert by_lk["seg:2"]["award_amount"]["value"] == "417600"
    assert by_lk["seg:3"]["award_amount"]["value"] == "449800"
    assert "all" not in by_lk or by_lk["all"].get("award_amount") is None
    assert body["award_amount"]["value"] == "867400"


def test_ws1_reopened_announced_strips_round1_winners_and_undated_no_reopen():
    """WS1: reopened announced tender must never retain Round-1 winners in lots[0], and undated tender must not reopen."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body
    from miaoqia.domain_intelligence.domain.lifecycle import active_retender_after_award_stage, derive_lot_status

    ev = {"evidence_ref": "ev_01JAAAAAAAAAAAAAAAAAAAAA01"}
    m_aw1 = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA601",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA601",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA601",
        "notice_type": "award",
        "title": {"value": "某保洁服务采购项目中标公告", "prov": ev},
        "published_at": {"value": "2026-11-10T00:00:00Z", "prov": ev},
        "observed_at": "2026-11-10T01:00:00Z",
        "rights_tags": ["public:zhejiang-ggzy"],
        "classification": "public",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "total",
                "bidder": {"name_raw": "舟山市蓝森保洁服务有限公司", "prov": ev},
                "price": {"value": "527655", "currency": "CNY", "prov": ev},
            }],
        }],
    }
    m_reopen_dated = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA602",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA602",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA602",
        "notice_type": "tender",
        "title": {"value": "某保洁服务采购项目重新招标公告", "prov": ev},
        "published_at": {"value": "2026-11-25T00:00:00Z", "prov": ev},
        "observed_at": "2026-11-25T01:00:00Z",
        "rights_tags": ["public:zhejiang-ggzy"],
        "classification": "public",
        "lots": [{"lot_key": "1"}],
    }
    body = _build_project_body([m_aw1, m_reopen_dated], "pp_" + "R" * 26)
    assert body["stage"] == "announced"
    assert "award_amount" not in body
    for lot in body["lots"]:
        assert not lot.get("winners")
        assert lot.get("award_amount") is None

    # Undated late-crawled tender must NOT reopen an awarded project.
    m_reopen_undated = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA603",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA603",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA603",
        "notice_type": "tender",
        "title": {"value": "某保洁服务采购项目二次招标公告", "prov": ev},
        "observed_at": "2026-12-10T01:00:00Z",
        "rights_tags": ["public:zhejiang-ggzy"],
        "classification": "public",
        "lots": [{"lot_key": "1"}],
    }
    assert active_retender_after_award_stage([m_aw1, m_reopen_undated]) is None

    # Post-contract termination must mark lot status terminated and strip winners/award_amount.
    m_ctr = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA604",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA604",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA604",
        "notice_type": "contract",
        "title": {"value": "某设备采购合同公告", "prov": ev},
        "published_at": {"value": "2026-11-12T00:00:00Z", "prov": ev},
        "observed_at": "2026-11-12T01:00:00Z",
        "contract": {"amount": {"value": "300000", "currency": "CNY", "prov": ev}, "supplier": {"name_raw": "甲公司", "prov": ev}},
        "lots": [{"lot_key": "3", "name": {"value": "标段3", "prov": ev}}],
    }
    m_term = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA605",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA605",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA605",
        "notice_type": "termination",
        "title": {"value": "某设备采购标段3终止公告", "prov": ev},
        "published_at": {"value": "2026-11-20T00:00:00Z", "prov": ev},
        "observed_at": "2026-11-20T01:00:00Z",
        "lots": [{"lot_key": "3", "name": {"value": "标段3", "prov": ev}, "ending": {"ending_type": "terminated"}}],
    }
    assert derive_lot_status([m_ctr, m_term], {"ending_type": "terminated"}) == "terminated"
    m_t_lot = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA606",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA606",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA606",
        "notice_type": "tender",
        "title": {"value": "某设备采购招标公告", "prov": ev},
        "published_at": {"value": "2026-11-01T00:00:00Z", "prov": ev},
        "observed_at": "2026-11-01T01:00:00Z",
        "lots": [
            {"lot_key": "1", "name": {"value": "标段1", "prov": ev}},
            {"lot_key": "3", "name": {"value": "标段3", "prov": ev}},
        ],
    }
    m_aw_l1 = {
        "id": "ntc_01JAAAAAAAAAAAAAAAAAAAA607",
        "version": 1,
        "revision_ref": "exr_01JAAAAAAAAAAAAAAAAAAAA607",
        "snapshot_ref": "snp_01JAAAAAAAAAAAAAAAAAAAA607",
        "notice_type": "award",
        "title": {"value": "某设备采购标段1中标公告", "prov": ev},
        "published_at": {"value": "2026-11-12T00:00:00Z", "prov": ev},
        "observed_at": "2026-11-12T01:00:00Z",
        "lots": [{"lot_key": "1", "name": {"value": "标段1", "prov": ev}, "bid_results": [{"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "乙公司", "prov": ev}, "price": {"value": "200000", "currency": "CNY", "prov": ev}}]}],
    }
    body_ml = _build_project_body([m_t_lot, m_aw_l1, m_ctr, m_term], "pp_" + "T" * 26)
    by_lk_ml = {l["lot_key"]: l for l in body_ml["lots"]}
    assert by_lk_ml["3"]["status"] == "terminated"
    assert not by_lk_ml["3"].get("winners")
    assert by_lk_ml["3"].get("award_amount") is None


def test_batch6_same_notice_same_winner_distinct_amounts_and_guards():
    from miaoqia.domain_intelligence.application.projects import _build_project_body
    from miaoqia.kernel import ids

    ev = ids.new("ev")
    prov = {"evidence_ref": ev, "method": "rule", "extractor": "test", "confidence": 0.95}
    base = {
        "version": 1,
        "buyer": {"name_raw": "南京市浦口人民医院", "prov": prov},
        "location": {"code": "320111", "prov": prov},
        "rights_tags": ["public:nanjing-ggzy"],
        "classification": "public",
    }
    common_brs = [
        {
            "stage": "award",
            "is_winner": True,
            "price_kind": "total",
            "bidder": {"name_raw": "南京博森科技有限公司", "prov": prov},
            "price": {"value": "694965", "currency": "CNY", "prov": prov},
        },
        {
            "stage": "award",
            "is_winner": True,
            "price_kind": "total",
            "bidder": {"name_raw": "南京博森科技有限公司", "prov": prov},
            "price": {"value": "394530", "currency": "CNY", "prov": prov},
        },
    ]
    # 1) Exact pp_01M99NW 2-notice broadcast mirror -> k:all, award_amount == 1089495 (NOT 1389930)
    m_p1 = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "award",
        "title": {"value": "南京市浦口人民医院空调维保采购项目中标公告采购包1", "prov": prov},
        "published_at": {"value": "2026-12-08T00:00:00+08:00", "prov": prov},
        "observed_at": "2026-12-08T01:00:00Z",
        "lots": [{"lot_key": "1", "bid_results": common_brs}],
    }
    m_p2 = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "award",
        "title": {"value": "南京市浦口人民医院空调维保采购项目中标公告采购包2", "prov": prov},
        "published_at": {"value": "2026-12-08T00:05:00+08:00", "prov": prov},
        "observed_at": "2026-12-08T01:05:00Z",
        "lots": [{"lot_key": "1", "name": {"value": "南京市浦口人民医院空调维保采购项目", "prov": prov}, "bid_results": common_brs}],
    }
    pp = _build_project_body([m_p1, m_p2], "pp_" + "B" * 26)
    assert pp["award_amount"]["value"] == "1089495"
    all_lot = [l for l in pp["lots"] if l.get("lot_key") == "all"]
    assert len(all_lot) == 1
    assert len(all_lot[0]["winners"]) == 2
    assert all("_source_notice_id" not in w and "_source_stage" not in w for w in all_lot[0]["winners"])

    # 2) Guard: cross-stage award (694965) + contract (690000) supersedes to 690000 (never sums)
    m_aw = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "award",
        "title": {"value": "某空调维保采购项目中标公告", "prov": prov},
        "published_at": {"value": "2026-12-01T00:00:00+08:00", "prov": prov},
        "observed_at": "2026-12-01T01:00:00Z",
        "lots": [{"lot_key": "1", "name": {"value": "第1包", "prov": prov}, "bid_results": [common_brs[0]]}],
    }
    m_ct = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "contract",
        "title": {"value": "某空调维保采购项目合同公告", "prov": prov},
        "published_at": {"value": "2026-12-10T00:00:00+08:00", "prov": prov},
        "observed_at": "2026-12-10T01:00:00Z",
        "lots": [{"lot_key": "1", "name": {"value": "第1包", "prov": prov}}],
        "contract": {
            "supplier": {"name_raw": "南京博森科技有限公司", "prov": prov},
            "amount": {"value": "690000", "currency": "CNY", "prov": prov},
            "amount_kind": "total",
            "amount_kind_prov": prov,
        },
    }
    pp_ct = _build_project_body([m_aw, m_ct], "pp_" + "D" * 26)
    assert pp_ct["award_amount"]["value"] == "690000"

    # 3) Guard: cross-notice award A (694965) + award B (690000) same winner same lot does NOT double-count
    m_aw2 = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "award",
        "title": {"value": "某空调维保采购项目中标公告更正", "prov": prov},
        "published_at": {"value": "2026-12-02T00:00:00+08:00", "prov": prov},
        "observed_at": "2026-12-02T01:00:00Z",
        "lots": [{"lot_key": "1", "name": {"value": "第1包", "prov": prov}, "bid_results": [{
            "stage": "award", "is_winner": True, "price_kind": "total",
            "bidder": {"name_raw": "南京博森科技有限公司", "prov": prov},
            "price": {"value": "690000", "currency": "CNY", "prov": prov},
        }]}],
    }
    pp_x = _build_project_body([m_aw, m_aw2], "pp_" + "E" * 26)
    assert pp_x["award_amount"]["value"] == "694965"

    # 4) Flattened summary k:1 (pp_01M9P44X pattern) clears _notice_award when all winners stripped -> 663000
    m_sum = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "award",
        "title": {"value": "某家具及教学设备采购项目中标公告", "prov": prov},
        "published_at": {"value": "2026-12-10T00:00:00+08:00", "prov": prov},
        "observed_at": "2026-12-10T01:00:00Z",
        "award_amount": {"value": "663000", "currency": "CNY", "prov": prov},
        "lots": [{"lot_key": "1", "bid_results": [
            {"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "河北若凡电子科技有限公司", "prov": prov}, "price": {"value": "274500", "currency": "CNY", "prov": prov}},
            {"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "河北德为智联科技集团有限公司", "prov": prov}, "price": {"value": "190500", "currency": "CNY", "prov": prov}},
            {"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "石家庄福城商贸有限公司", "prov": prov}, "price": {"value": "198000", "currency": "CNY", "prov": prov}},
        ]}],
    }
    m_exp = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "award",
        "title": {"value": "某家具及教学设备采购项目分包中标公告", "prov": prov},
        "published_at": {"value": "2026-12-09T00:00:00+08:00", "prov": prov},
        "observed_at": "2026-12-09T01:00:00Z",
        "lots": [
            {"lot_key": "某家具-1包", "name": {"value": "某家具-1包", "prov": prov}, "bid_results": [{"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "河北若凡电子科技有限公司", "prov": prov}, "price": {"value": "274500", "currency": "CNY", "prov": prov}}]},
            {"lot_key": "某家具-2包", "name": {"value": "某家具-2包", "prov": prov}, "bid_results": [{"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "河北德为智联科技集团有限公司", "prov": prov}, "price": {"value": "190500", "currency": "CNY", "prov": prov}}]},
            {"lot_key": "某家具-3包", "name": {"value": "某家具-3包", "prov": prov}, "bid_results": [{"stage": "award", "is_winner": True, "price_kind": "total", "bidder": {"name_raw": "石家庄福城商贸有限公司", "prov": prov}, "price": {"value": "198000", "currency": "CNY", "prov": prov}}]},
        ],
    }
    pp_flat = _build_project_body([m_exp, m_sum], "pp_" + "F" * 26)
    assert pp_flat["award_amount"]["value"] == "663000"


def test_b5_same_stage_duplicate_and_single_lot_over_ledger_reconcile():
    """Duplicate-winner same-price lots and single-lot over-ledger reconcile to ProjectLedgerReducer."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body
    from miaoqia.kernel import ids

    prov = {"evidence_ref": "ev_" + "B" * 26, "method": "rule", "confidence": 0.95, "extractor": "test@1"}
    base = {
        "version": 1,
        "source_id": "test-src",
        "buyer": {"name_raw": "某测试采购单位", "prov": prov},
        "project_code": {"value": "B5-DUP-001", "prov": prov},
    }
    # 1) pcl_01MABVYA shape: 3 lots with same winner & same price 907824 -> reconciled to 907824 (NOT 2723472)
    m_dup = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "award",
        "title": {"value": "某航材服务项目中标公告", "prov": prov},
        "published_at": {"value": "2026-12-10T01:00:00Z", "prov": prov},
        "observed_at": "2026-12-10T01:00:00Z",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "bidder": {"name_raw": "北京合力飞安航空技术服务有限公司", "prov": prov},
                    "price": {"value": "907824", "currency": "CNY", "prov": prov},
                }],
            },
            {
                "lot_key": "2",
                "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "bidder": {"name_raw": "北京合力飞安航空技术服务有限公司", "prov": prov},
                    "price": {"value": "907824", "currency": "CNY", "prov": prov},
                }],
            },
            {
                "lot_key": "3",
                "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "bidder": {"name_raw": "北京合力飞安航空技术服务有限公司", "prov": prov},
                    "price": {"value": "907824", "currency": "CNY", "prov": prov},
                }],
            },
        ],
    }
    pp_dup = _build_project_body([m_dup], "pp_" + "1" * 26)
    assert pp_dup["award_amount"]["value"] == "907824"

    # 2) pcl_01M9CQWC shape: two contracts same winner (28608 vs 14304), single priced lot inflated above ledger (14304)
    m_c1 = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "contract",
        "project_code": {"value": "B5-SL-001", "prov": prov},
        "title": {"value": "某智慧服务合同公告一", "prov": prov},
        "published_at": {"value": "2026-12-01T01:00:00Z", "prov": prov},
        "observed_at": "2026-12-01T01:00:00Z",
        "lots": [{"lot_key": "1"}],
        "contract": {
            "code": {"value": "C2", "prov": prov},
            "supplier": {"name_raw": "金华依云智慧科技有限公司", "prov": prov},
            "amount": {"value": "28608", "currency": "CNY", "prov": prov},
            "amount_kind": "total",
            "amount_kind_prov": prov,
        },
    }
    m_c2 = {
        **base,
        "id": ids.new("ntc"),
        "notice_type": "contract",
        "project_code": {"value": "B5-SL-001", "prov": prov},
        "title": {"value": "某智慧服务合同公告二", "prov": prov},
        "published_at": {"value": "2026-12-05T01:00:00Z", "prov": prov},
        "observed_at": "2026-12-05T01:00:00Z",
        "lots": [{"lot_key": "1"}, {"lot_key": "2"}],
        "contract": {
            "supplier": {"name_raw": "金华依云智慧科技有限公司", "prov": prov},
            "amount": {"value": "14304", "currency": "CNY", "prov": prov},
            "amount_kind": "total",
            "amount_kind_prov": prov,
        },
    }
    pp_sl = _build_project_body([m_c1, m_c2], "pp_" + "2" * 26)
    assert pp_sl["award_amount"]["value"] == "14304"
    priced_lots = [l for l in pp_sl["lots"] if isinstance(l.get("award_amount"), dict)]
    assert len(priced_lots) == 1
    assert priced_lots[0]["award_amount"]["value"] == "14304"










