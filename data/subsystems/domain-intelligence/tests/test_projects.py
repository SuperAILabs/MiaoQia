"""冻结配对采购聚合：复用现有真实PostgreSQL plane，不另建测试基础设施。"""
import copy
import dataclasses
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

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


@pytest.mark.parametrize("kind,expected", [("buyer", "confirmed"), ("missing_code", "pending_project_code"),
    ("missing_buyer", "pending_buyer"), ("conflict", "pending_conflicting_code"), ("namespace", "pending_namespace")])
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
    assert all(len(p["notice_ids"]) == 1 and p["lots"] == [] for p in projects_)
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
    assert _projects(plane) == ()

    [n1] = _facts(plane[1])
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        current_notices.upsert_proc_notice_current(conn, n1, source_id="anhui-ggzy-construction")

    facts2 = copy.deepcopy(list(tender.facts))
    rev2 = dataclasses.replace(tender, id=ids.new("exr"), source_id="anhui-ggzy-construction", facts=tuple(facts2), rights_tags=("public:anhui-ggzy-construction",))
    _materialize(plane, rev2)
    (project,) = _projects(plane)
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
            n_award["id"]: {"project_id": p_pair["id"], "stage": "awarded", "notice_count": 2},
            n_tender_v1["id"]: {"project_id": p_pair["id"], "stage": "awarded", "notice_count": 2},
        }
        # Check v2 fallback via dom_proc_notices_current when dom_proc_notices_current is synced
        links_v2 = query.project_links_batch([n_tender_v2])
        assert links_v2 == {
            n_tender_v2["id"]: {"project_id": p_pair["id"], "stage": "awarded", "notice_count": 2},
        }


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

    # 1) Junk project_code ("/") is rejected -> stays pending_project_code, no project created.
    junk_facts = copy.deepcopy(list(tender.facts))
    junk_facts[0]["project_code"]["value"] = "/"
    _materialize(plane, dataclasses.replace(
        tender, id=ids.new("exr"), source_key="junk-slash", facts=tuple(junk_facts),
    ))
    assert _projects(plane) == ()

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
    (proj_norm,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W1-NORM-001"]
    assert proj_norm["stage"] == "awarded"
    assert len(proj_norm["notice_ids"]) == 2

    # 3) Single-notice v2 updating notice_type from tender -> award refreshes the project stage.
    v1_facts = copy.deepcopy(list(tender.facts))
    v1_facts[0]["project_code"]["value"] = "W1-V2-STAGE"
    _materialize(plane, dataclasses.replace(
        tender, id=ids.new("exr"), source_key="v2-stage-key", facts=tuple(v1_facts),
    ))
    (proj_v1,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W1-V2-STAGE"]
    assert proj_v1["stage"] == "announced"

    v2_facts = copy.deepcopy(list(award.facts))
    v2_facts[0]["project_code"]["value"] = "W1-V2-STAGE"
    _materialize(plane, dataclasses.replace(
        award, id=ids.new("exr"), source_id=tender.source_id, source_key="v2-stage-key", facts=tuple(v2_facts),
    ))
    (proj_v2,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W1-V2-STAGE"]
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

    # 2. Ancillary 监理 notice arriving earlier with smaller ULID loses project title to main 施工 tender
    tender, _ = _revisions(plane)
    sup_facts = copy.deepcopy(list(tender.facts))
    sup_facts[0]["project_code"]["value"] = "W4A-MAIN-TITLE"
    sup_facts[0]["title"]["value"] = "合肥市市政管网工程施工监理招标公告"
    main_facts = copy.deepcopy(list(tender.facts))
    main_facts[0]["project_code"]["value"] = "W4A-MAIN-TITLE"
    main_facts[0]["title"]["value"] = "合肥市市政管网工程施工招标公告"
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w4a-sup", facts=tuple(sup_facts)))
    _materialize(plane, dataclasses.replace(tender, id=ids.new("exr"), source_key="w4a-main", facts=tuple(main_facts)))
    (proj_title,) = [p for p in _projects(plane) if p["project_code"]["value"] == "W4A-MAIN-TITLE"]
    assert proj_title["title"]["value"] == "合肥市市政管网工程施工招标公告"
