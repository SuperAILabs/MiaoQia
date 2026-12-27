"""领域事实物化与 A02 结果视图投影：真实 PostgreSQL；含越权与反例。"""
from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import text

from miaoqia import evidence
from miaoqia.domain_intelligence import MIGRATIONS as DOM_MIGRATIONS
from miaoqia.domain_intelligence.application.facts import OBJECT_TYPES, Materializer, fact_version
from miaoqia.domain_intelligence.domain.views import bid_result_units
from miaoqia.evidence import MIGRATIONS as EVD_MIGRATIONS
from miaoqia.evidence.application.pipeline import Pipeline
from miaoqia.evidence.extensions import packs
from miaoqia.kernel.objectstore import FilesystemObjectStore
from miaoqia.evidence.replay import replay
from miaoqia.kernel import db, payloads, reqctx

REPO = Path(__file__).resolve().parents[4]
CORPUS = REPO / "packs/information_domains/procurement/corpus"


@pytest.fixture
def plane(pg_factory, tmp_path):
    evd, dom = pg_factory(), pg_factory()
    db.migrate(evd["owner"], EVD_MIGRATIONS)
    db.migrate(dom["owner"], DOM_MIGRATIONS)
    evd_db = db.Database(evd["app"], pool_timeout=1)
    dom_db = db.Database(dom["app"], pool_timeout=1)
    pipeline = Pipeline(FilesystemObjectStore(tmp_path / "objects"), packs.load(REPO / "packs"))
    reader = evidence.extractions(evd["app"])
    yield evd_db, dom_db, pipeline, Materializer(reader), dom
    reader.close()
    evd_db.close()
    dom_db.close()


def _events(database, type_):
    with reqctx.use(reqctx.service("test")), database.tx() as conn:
        rows = conn.execute(text("SELECT envelope FROM kernel_outbox ORDER BY seq")).scalars().all()
    return [e for e in rows if e["type"] == type_]


def _deliver(plane, samples):
    """投放语料，并把 evidence 发件箱中的解析修订事件逐条交给物化处理（等同消费框架在事务内调用处理器）。"""
    evd_db, dom_db, pipeline, materializer, _ = plane
    replay(evd_db, pipeline, samples)
    for env in _events(evd_db, "evidence.extraction.revised.v1"):
        with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
            materializer.on_extraction_revised(conn, env)


def _facts(dom_db):
    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        ids = conn.execute(text("SELECT id FROM dom_facts WHERE object_type = 'tendering.notice' ORDER BY created_at, id")).scalars().all()
        return [fact_version(conn, i) for i in ids]


def test_schema_versions_match_the_contracts():
    schemas = {"INF-PROC": "procurement/notice", "INF-ORG": "organization/registration"}
    for domain, (_, _, _, version) in OBJECT_TYPES.items():
        schema = json.loads((REPO / f"contracts/schemas/domains/{schemas[domain]}.schema.json").read_text())
        assert schema["x-version"] == version


def test_replayed_award_becomes_a_fact_version_with_a_valid_event(plane):
    _deliver(plane, [CORPUS / "official-award-20261014"])
    dom_db = plane[1]
    (fact,) = _facts(dom_db)
    assert fact["id"].startswith("ntc_") and fact["version"] == 1 and fact["classification"] == "public"
    assert fact["rights_tags"] == ["public-official-review", "corpus:official-award-20261014"]
    (event,) = _events(dom_db, "domain.fact.upserted.v1")
    assert event["miaoqiazone"] == "public" and "miaoqiatenant" not in event
    assert not list(payloads.validator(event["type"], {}).iter_errors(event["data"]))
    assert event["data"]["fact_id"] == fact["id"] and event["data"]["object_type"] == "tendering.notice"
    assert "/lots" in event["data"]["changed_fields"]


def test_redelivery_and_replay_do_not_create_new_versions(plane):
    sample = CORPUS / "official-candidate-20261014"
    _deliver(plane, [sample])
    _deliver(plane, [sample])                    # 同一事件再次投递，同一文档再次投放
    dom_db = plane[1]
    assert [f["version"] for f in _facts(dom_db)] == [1]
    assert len(_events(dom_db, "domain.fact.upserted.v1")) == 1


def test_new_snapshot_with_changed_values_is_a_new_version_with_stable_result_ids(plane):
    evd_db, dom_db, pipeline, materializer, _ = plane
    _deliver(plane, [CORPUS / "official-award-20261014"])
    v1 = _facts(dom_db)[0]
    reader = materializer.extractions
    first = _events(evd_db, "evidence.extraction.revised.v1")[0]["data"]["revision_ref"]
    revision = reader.revision(first)
    changed = copy.deepcopy(list(revision.facts))
    changed[0]["lots"][0]["bid_results"][0]["price"]["value"] = "695891"
    for r in changed[0]["lots"][1]["bid_results"]:
        r["id"] = "bdr_" + "Z" * 26              # 新快照的解析器分配了新标识
    later = dataclasses.replace(revision, id="exr_" + "1" * 26, facts=tuple(changed))
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        (v2,) = materializer.materialize(conn, later)
    assert v2["id"] == v1["id"] and v2["version"] == 2
    assert v2["lots"][1]["bid_results"][0]["id"] == v1["lots"][1]["bid_results"][0]["id"]
    event = _events(dom_db, "domain.fact.upserted.v1")[-1]["data"]
    assert event["fact_version"] == 2 and event["changed_fields"] == ["/lots"]
    keys = lambda f: [u["key"] for u in bid_result_units(f)]  # noqa: E731
    assert keys(v1) == keys(v2)                  # 信号去重键跨版本不变
    # 取值相同、只有溯源不同的修订不产生新版本
    same = dataclasses.replace(revision, id="exr_" + "2" * 26, facts=tuple(changed))
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        assert materializer.materialize(conn, same) == []


def test_suspect_and_inconsistent_events_are_not_materialized(plane):
    evd_db, dom_db, pipeline, materializer, _ = plane
    replay(evd_db, pipeline, [CORPUS / "official-award-20261014"])
    env = _events(evd_db, "evidence.extraction.revised.v1")[0]
    suspect = copy.deepcopy(env)
    suspect["data"]["quality_status"] = "suspect"
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        materializer.on_extraction_revised(conn, suspect)
    assert _facts(dom_db) == []
    widened = copy.deepcopy(env)
    widened["data"]["rights_tags"] = ["public-official-review"]          # 事件丢掉了样本的权利标签
    forged = copy.deepcopy(env)
    forged["source"] = "miaoqia/acquisition"
    tenant = copy.deepcopy(env)
    tenant.update(miaoqiazone="tenant", miaoqiatenant="tnt_01J0000000000000000000000A", miaoqiacell="cell-01")
    missing = copy.deepcopy(env)
    missing["data"]["revision_ref"] = "exr_" + "9" * 26
    for bad, error in ((widened, ValueError), (forged, ValueError), (tenant, ValueError), (missing, LookupError)):
        with pytest.raises(error), reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
            materializer.on_extraction_revised(conn, bad)
    assert _facts(dom_db) == [] and _events(dom_db, "domain.fact.upserted.v1") == []


def test_contract_violation_rolls_back(plane):
    evd_db, dom_db, pipeline, materializer, _ = plane
    replay(evd_db, pipeline, [CORPUS / "official-award-20261014"])
    ref = _events(evd_db, "evidence.extraction.revised.v1")[0]["data"]["revision_ref"]
    revision = materializer.extractions.revision(ref)
    bad = copy.deepcopy(list(revision.facts))
    bad[0]["lots"][0]["bid_results"][0]["stage"] = "winner"            # 契约枚举外的取值
    with pytest.raises(Exception), reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        materializer.materialize(conn, dataclasses.replace(revision, facts=tuple(bad)))
    assert _facts(dom_db) == [] and _events(dom_db, "domain.fact.upserted.v1") == []


def test_versions_are_immutable_and_current_version_only_moves_forward(plane):
    _deliver(plane, [CORPUS / "official-award-20261014"])
    dsn = plane[4]["app"]
    for statement in ("UPDATE dom_fact_versions SET content = '{}'::jsonb", "DELETE FROM dom_fact_versions",
                      "UPDATE dom_facts SET current_version = 1", "DELETE FROM dom_facts",
                      "UPDATE dom_facts SET current_version = 2, source_key = 'x'"):
        with psycopg.connect(dsn) as c, pytest.raises(psycopg.errors.IntegrityConstraintViolation):
            c.execute(statement)


def test_bid_result_view_follows_the_a02_rules(plane):
    _deliver(plane, [CORPUS / f"official-{n}-20261014" for n in
                     ("award", "candidate", "multiwinner", "ordinary-multiwinner", "award-amended-original", "consortium")])
    facts = {f["rights_tags"][1].removeprefix("corpus:official-").removesuffix("-20261014"): f for f in _facts(plane[1])}
    award = bid_result_units(facts["award"])
    assert len(award) == 4 and {u["fields"]["result_type"] for u in award} == {"awarded"}
    assert award[0]["fields"]["amount"] == {"value": "695890", "currency": "CNY"} and award[0]["display"]["amount_cny"] == 695890
    assert award[0]["subject"] == {"id": facts["award"]["id"], "version": 1, "part_id": facts["award"]["lots"][0]["bid_results"][0]["id"]}
    candidates = bid_result_units(facts["candidate"])
    assert [u["fields"]["result_type"] for u in candidates] == ["candidate_published"] * 3
    assert candidates[0]["fields"]["amount"] == {"value": "3480000", "currency": "CNY"}  # Phase 1 候选人总价表明确标注投标报价为总价
    assert bid_result_units(facts["multiwinner"]) == []                  # 框架入围不是第二阶段成交
    unit_sum = bid_result_units(facts["ordinary-multiwinner"])
    assert len(unit_sum) == 5 and not any("amount" in u["fields"] for u in unit_sum)   # 年单价合计不当总额
    assert bid_result_units(facts["award-amended-original"]) == []       # 中标人只在附件中，不伪造
    (consortium,) = bid_result_units(facts["consortium"])
    assert consortium["fields"]["winner"]["uscc"] == "91321283MADWT8A11R"
    # 未经组织解析与项目聚合的字段不出现（读取为未知），location 仅允许经过 GB/T 2260 编码的值
    for unit in award + candidates + unit_sum + [consortium]:
        assert not {"project_id", "categories", "org_ids"} & set(unit["fields"])
        if "location" in unit["fields"]:
            loc = unit["fields"]["location"]
            assert isinstance(loc, str) and len(loc) == 6 and loc.isdigit()
        assert "org_id" not in unit["fields"]["winner"]


def test_materializer_runs_only_in_the_consumer_role_and_requires_its_binding():
    from miaoqia.domain_intelligence import module
    from miaoqia.kernel import runtime

    def env(role):
        return runtime.Env(role=role, brokers="unused", db=None, subsystem="domain-intelligence")

    assert module().consumers(env("data-api")) == []
    with pytest.raises(SystemExit):
        module().consumers(env("data-consumer"))      # 未装配解析修订读取时拒绝启动，不以空数据运行


def test_source_reverting_to_earlier_content_restores_the_current_value(plane):
    """A→A 无新版本；A→B→A 产生新快照与新版本，当前值回到 A，并发布事实事件（评审 P1 回归）。"""
    from miaoqia.evidence.replay import corpus_artifact
    evd_db, dom_db, pipeline, materializer, _ = plane
    a = corpus_artifact(CORPUS / "official-consortium-20261014")
    b = dataclasses.replace(a, raw=a.raw.replace("4186666元".encode(), "4186667元".encode()))
    seen: set[str] = set()

    def ingest(art):
        with reqctx.use(reqctx.service("evidence")), evd_db.tx() as conn:
            result = pipeline.ingest(conn, art)
        for env in _events(evd_db, "evidence.extraction.revised.v1"):
            if env["id"] not in seen:
                seen.add(env["id"])
                with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
                    materializer.on_extraction_revised(conn, env)
        (fact,) = _facts(dom_db)
        return result.snapshot_created, fact["version"], fact["lots"][0]["bid_results"][0]["price"]["value"]

    assert ingest(a) == (True, 1, "4186666")
    assert ingest(a) == (False, 1, "4186666")
    assert ingest(b) == (True, 2, "4186667")
    assert ingest(a) == (True, 3, "4186666")
    assert [e["data"]["fact_version"] for e in _events(dom_db, "domain.fact.upserted.v1")] == [1, 2, 3]


def test_fact_marked_suspect_by_the_extractor_is_not_materialized(plane):
    """证据与契约都合法、但解析器主动标为 suspect 的事实：修订为 suspect，不物化（评审 P2 回归）；warning 照常物化。"""
    from miaoqia.sdk import ExtractionResult
    evd_db, dom_db, pipeline, materializer, _ = plane
    real = pipeline.extractors[[p.ref for p in pipeline.extractors].index("proc.result-notice@0.2.36")]

    def marking(status):
        class Marking:
            id, version, fact_types = "proc.marking-" + status, "0.0.1", ("tendering.notice",)

            def applies(self, doc, source):
                return True

            def extract(self, doc, ctx):
                fact = real.extractor.extract(doc, ctx).facts[0]
                fact["quality"] = {"status": status, "warnings": [{"code": "REVIEW_REQUIRED"}]}
                return ExtractionResult(facts=[fact])
        return Marking()

    pipeline.extractors = [dataclasses.replace(real, extractor=marking("suspect"))]
    _deliver(plane, [CORPUS / "official-award-20261014"])
    assert _events(evd_db, "evidence.extraction.revised.v1")[-1]["data"]["quality_status"] == "suspect"
    assert _facts(dom_db) == []
    pipeline.extractors = [dataclasses.replace(real, extractor=marking("warning"))]
    _deliver(plane, [CORPUS / "official-award-20261014"])
    assert _events(evd_db, "evidence.extraction.revised.v1")[-1]["data"]["quality_status"] == "warning"
    assert [f["quality"]["status"] for f in _facts(dom_db)] == ["warning"]


def test_read_binding_selects_recorded_versions_and_pins_without_future_leakage(plane):
    from datetime import datetime, timezone
    from miaoqia import domain_intelligence
    from miaoqia.domain_intelligence.api import Basis

    _deliver(plane, [CORPUS / "official-award-20261014"])
    v1 = _facts(plane[1])[0]
    cutoff = datetime.now(timezone.utc)
    ref = _events(plane[0], "evidence.extraction.revised.v1")[0]["data"]["revision_ref"]
    revision = plane[3].extractions.revision(ref)
    changed = copy.deepcopy(list(revision.facts))
    changed[0]["lots"][0]["bid_results"][0]["price"]["value"] = "695891"
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        plane[3].materialize(conn, dataclasses.replace(revision, id="exr_" + "1" * 26, facts=tuple(changed)))
    reader = domain_intelligence.queries(plane[1], allowed=lambda tags, purpose: purpose == "object_page")
    ctx = dataclasses.replace(reqctx.service("test"), purpose="object_page")
    basis = Basis("known_at", cutoff)
    with reqctx.use(ctx):
        old = reader.get_fact(v1["id"], basis)
        assert old.basis == basis and old.fact == v1
        assert reader.get_fact(v1["id"], Basis("current")).fact["version"] == 2
        assert reader.get_fact(v1["id"], basis, version=2) is None
        assert reader.get_fact(v1["id"], Basis("current"), version=1).fact == v1
        page = reader.query_facts("INF-PROC", "tendering.notice", basis)
        assert page.basis == basis and page.items == (v1,)
        assert [r["fact"]["version"] for r in reader.get_fact_history(v1["id"], basis).items] == [1]
        first = reader.get_fact_history(v1["id"], Basis("current"), limit=1)
        assert first.next_cursor == "1"
        assert [r["fact"]["version"] for r in reader.get_fact_history(v1["id"], Basis("current"), after=int(first.next_cursor)).items] == [2]
        assert reader.bid_result_units(v1["id"], basis).items[0]["subject"]["version"] == 1
    for invalid in (lambda: Basis("business_at", cutoff), lambda: Basis("known_at"),
                    lambda: Basis("known_at", datetime(2026, 1, 1)), lambda: Basis("current", cutoff)):
        with pytest.raises(ValueError):
            invalid()


def test_read_binding_checks_caller_and_current_rights_for_every_shape(plane):
    from miaoqia import domain_intelligence
    from miaoqia.domain_intelligence.api import Basis

    _deliver(plane, [CORPUS / "official-award-20261014", CORPUS / "official-consortium-20261014"])
    fact = _facts(plane[1])[0]
    permitted = "tnt_01J0000000000000000000000A"
    denied = "tnt_01J0000000000000000000B"
    seen = []

    def policy(tags, purpose):
        ctx = reqctx.current()
        seen.append((tags, ctx.tenant, purpose))
        return ctx.tenant == permitted and purpose == "object_page"

    reader = domain_intelligence.queries(plane[1], allowed=policy)
    basis = Basis("current")
    for tenant, yes in ((permitted, True), (denied, False)):
        ctx = reqctx.Context(reqctx.Principal("usr_test", "user"), tenant=tenant, cell="cell-01", purpose="object_page")
        with reqctx.use(ctx):
            assert (reader.get_fact(fact["id"], basis) is not None) == yes
            assert bool(reader.get_fact_history(fact["id"], basis).items) == yes
            assert bool(reader.query_facts("INF-PROC", "tendering.notice", basis).items) == yes
            assert bool(reader.bid_result_units(fact["id"], basis).items) == yes
            assert reader.query_facts("INF-PROC' OR true --", "tendering.notice", basis).items == ()
            for limit in (0, -1, 101, True):
                with pytest.raises(ValueError):
                    reader.query_facts("INF-PROC", "tendering.notice", basis, limit=limit)
    assert seen and all("public-official-review" in tags for tags, _, _ in seen)
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")), pytest.raises(PermissionError):
        domain_intelligence.queries(plane[1]).get_fact(fact["id"], basis)
    with reqctx.use(reqctx.service("test")), pytest.raises(PermissionError):
        reader.get_fact(fact["id"], basis)
    with pytest.raises(reqctx.MissingContext):
        reader.get_fact(fact["id"], basis)


@pytest.mark.parametrize("populated", [False, True])
@pytest.mark.parametrize("missing", ["policy", "purpose", "context"])
def test_read_preconditions_do_not_depend_on_matching_rows(plane, populated, missing):
    from contextlib import nullcontext
    from miaoqia import domain_intelligence
    from miaoqia.domain_intelligence.api import Basis

    if populated:
        _deliver(plane, [CORPUS / "official-award-20261014"])
    fact_id = _facts(plane[1])[0]["id"] if populated else "ntc_" + "Z" * 26
    reader = domain_intelligence.queries(plane[1], allowed=None if missing == "policy" else lambda tags, purpose: True)
    ctx = dataclasses.replace(reqctx.service("test"), purpose="" if missing == "purpose" else "object_page")
    basis = Basis("current")
    calls = (
        lambda: reader.get_fact(fact_id, basis),
        lambda: reader.get_fact_history(fact_id, basis),
        lambda: reader.query_facts("INF-PROC", "tendering.notice", basis),
        lambda: reader.bid_result_units(fact_id, basis),
    )
    with nullcontext() if missing == "context" else reqctx.use(ctx):
        for call in calls:
            with pytest.raises(reqctx.MissingContext if missing == "context" else PermissionError):
                call()


def test_fact_query_pagination_does_not_duplicate_or_omit_permitted_facts(plane):
    from miaoqia import domain_intelligence
    from miaoqia.domain_intelligence.api import Basis
    _deliver(plane, [CORPUS / f"official-{n}-20261014" for n in ("award", "candidate", "consortium")])
    reader = domain_intelligence.queries(plane[1], allowed=lambda tags, purpose: True)
    found, after = [], ""
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        while True:
            page = reader.query_facts("INF-PROC", "tendering.notice", Basis("current"), after=after, limit=1)
            found.extend(f["id"] for f in page.items)
            if page.next_cursor is None:
                break
            after = page.next_cursor
    assert found == sorted(f["id"] for f in _facts(plane[1]))


def test_building_pair_replays_to_readable_facts_and_no_invented_total(plane):
    from miaoqia import domain_intelligence
    from miaoqia.domain_intelligence.api import Basis
    _deliver(plane, [CORPUS / f"official-building-{kind}-20261026" for kind in ("tender", "award")])
    reader = domain_intelligence.queries(plane[1], allowed=lambda tags, purpose: True)
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        facts = reader.query_facts("INF-PROC", "tendering.notice", Basis("current")).items
        assert len(facts) == 2
        assert {f["project_code"]["value"] for f in facts} == {"XCXCG-2025-008"}
        award = next(f for f in facts if f["notice_type"] == "award")
        (unit,) = reader.bid_result_units(award["id"], Basis("current")).items
        assert unit["fields"]["winner"]["name_raw"] == "新兴铸管股份有限公司"
        assert "amount" not in unit["fields"] and "amount_cny" not in unit["display"]
        denied = domain_intelligence.queries(plane[1], allowed=lambda tags, purpose: False)
        page = denied.query_facts("INF-PROC", "tendering.notice", Basis("current"), limit=1)
        assert page.items == () and page.next_cursor is None
    assert len(_events(plane[1], "domain.fact.upserted.v1")) == 4


def test_bid_result_units_enrich_display_without_mutating_fields():
    import jsonschema
    import yaml

    award_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXX1",
        "version": 2,
        "notice_type": "award",
        "title": {"value": "某医院彩超中标结果公告"},
        "buyer": {"name_raw": "某市人民医院"},
        "location": {"code": "330100"},
        "subject_categories": [{"category": {"code": "medical_equipment"}, "prov": {"confidence": 0.9, "method": "rule"}}],
        "search_keywords": [{"keyword": "彩超"}, {"keyword": "迈瑞医疗"}],
        "semantic_tags": [{"tag": "三甲医院"}],
        "decision_brief": {"summary": "某市人民医院采购迈瑞彩超，需厂家授权。"},
        "lots": [{
            "lot_key": "1",
            "authorization_required": True,
            "bid_results": [{
                "id": "bdr_01JA8ZXXXXXXXXXXXXXXXXXXX1",
                "stage": "award",
                "is_winner": True,
                "result_kind": "contract_award",
                "bidder": {"name_raw": "杭州示例医疗科技有限公司"},
                "price_kind": "total",
                "price": {"value": "1800000", "currency": "CNY"},
                "awarded_items": [{
                    "name": {"value": "彩色多普勒超声诊断仪"},
                    "brand": {"value": "迈瑞"},
                    "categories": [{"category": {"code": "15-01-03"}}],
                }],
            }],
        }],
    }
    (unit,) = bid_result_units(award_fact)
    assert not {"project_id", "categories", "org_ids"} & set(unit["fields"])
    disp = unit["display"]
    assert disp["notice_type"] == "award"
    assert disp["subject_categories"] == ["medical_equipment"]
    assert "categories" not in disp
    assert "迈瑞" in disp["brands"]
    assert disp["search_keywords"] == ["彩超", "迈瑞医疗"]
    assert disp["semantic_tags"] == ["三甲医院"]
    assert disp["decision_brief"] == "某市人民医院采购迈瑞彩超，需厂家授权。"
    assert disp["authorization_required"] is True

    candidate_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXX2",
        "version": 1,
        "notice_type": "candidate",
        "title": {"value": "监护仪中标候选人公示"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"id": "bdr_1", "stage": "candidate", "rank": 1, "bidder": {"name_raw": "候选甲公司"}},
                {"id": "bdr_2", "stage": "candidate", "rank": 2, "bidder": {"name_raw": "候选乙公司"}},
            ],
        }],
    }
    cand_units = bid_result_units(candidate_fact)
    assert len(cand_units) == 2
    assert cand_units[0]["display"]["notice_type"] == "candidate"
    assert cand_units[0]["display"]["candidates"] == ["候选甲公司", "候选乙公司"]
    for u in cand_units:
        for absent in ("brands", "search_keywords", "semantic_tags", "decision_brief", "categories", "subject_categories", "authorization_required"):
            assert absent not in u["display"]

    openapi_doc = yaml.safe_load((REPO / "contracts/apis/data-api/openapi.yaml").read_text())
    display_schema = copy.deepcopy(openapi_doc["components"]["schemas"]["BidResultPage"]["properties"]["items"]["items"]["properties"]["display"])
    display_schema["$defs"] = openapi_doc["components"]["schemas"]
    validator = jsonschema.Draft202012Validator(display_schema)
    for u in [unit, *cand_units]:
        assert not list(validator.iter_errors(u["display"]))


def test_bid_result_cny_rounds_decimals_and_guards_anomalies():
    from miaoqia.domain_intelligence.domain.views import _cny

    assert _cny({"value": "512000.80", "currency": "CNY"}) == 512001
    assert _cny({"value": "512000.50", "currency": "CNY"}) == 512001
    assert _cny({"value": "512000.40", "currency": "CNY"}) == 512000
    assert _cny({"value": "0.00", "currency": "CNY"}) == 0
    assert _cny({"value": "18000000", "currency": "CNY"}) == 18000000
    assert _cny({"value": "50000000000", "currency": "CNY"}) == 50000000000
    assert _cny({"value": "50000000001", "currency": "CNY"}) is None
    assert _cny({"value": "152445376900", "currency": "CNY", "raw": "15244537.69万元"}) is None
    assert _cny({"value": "50000", "currency": "USD"}) is None

    fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXX3",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "小数金额测试"},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": "bdr_01JA8ZXXXXXXXXXXXXXXXXXXX9",
                "stage": "award",
                "is_winner": True,
                "result_kind": "contract_award",
                "bidder": {"name_raw": "杭州示例公司"},
                "price_kind": "total",
                "price": {"value": "512000.80", "currency": "CNY"},
            }],
        }],
    }
    (u,) = bid_result_units(fact)
    assert u["display"]["amount_value"] == "512000.80"
    assert u["display"]["amount_cny"] == 512001


def test_lot_opportunity_units_and_fact_units_dispatcher():
    import jsonschema
    import yaml

    from miaoqia.domain_intelligence.domain.views import _OPPORTUNITY_NOTICE_MAP, fact_units, lot_opportunity_units

    base_notice = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXO1",
        "version": 1,
        "notice_type": "tender",
        "published_at": {"value": "2026-12-01T08:00:00+08:00"},
        "title": {"value": "超声诊断仪采购招标公告"},
        "location": {"code": "330106"},
        "buyer": {"name_raw": "杭州市第一人民医院", "org_id": "org_01JA8ZXXXXXXXXXXXXXXXXXXX1"},
        "method": "open_tender",
        "subject_categories": [{"category": {"code": "medical_equipment"}, "prov": {"confidence": 0.9, "method": "rule"}}],
        "search_keywords": [{"keyword": "彩超"}],
        "semantic_tags": [{"tag": "三甲医院"}],
        "decision_brief": {"summary": "西湖区三甲医院招标彩超。"},
        "lots": [
            {
                "lot_key": "01",
                "lot_id": "lot_01JA8ZXXXXXXXXXXXXXXXXXXX1",
                "lot_name": {"value": "第一标包"},
                "budget": {"value": "1800000", "currency": "CNY", "prov": {"confidence": 0.96, "method": "rule"}},
                "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-20T09:30:00+08:00", "prov": {"confidence": 0.97, "method": "rule"}}}],
                "items": [{
                    "name": {"value": "彩色多普勒超声系统"},
                    "brand_required": {"value": "迈瑞"},
                    "categories": [{"category": {"scheme": "industry:med", "code": "CAT-MED-US"}, "prov": {"confidence": 0.92, "method": "rule"}}],
                }],
                "requirements": [
                    {"kind": "qualification", "code": "Q-MED-2", "text": {"value": "二类医疗器械备案"}},
                    {"kind": "qualification", "code": "Q-X", "grade_required": "一级", "text": {"value": "未换算分级要求"}},
                ],
            },
            {
                "lot_key": "02",
                "lot_name": {"value": "第二标包"},
                "deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-22T09:30:00+08:00"}}],
            },
        ],
    }

    # Even if linked pp_ is "failed", notice stage MUST remain notice-derived ("announced").
    units = lot_opportunity_units(base_notice, {"id": "pp_01JA8ZXXXXXXXXXXXXXXXXXXX1", "stage": "failed", "project_name": {"value": "项目甲"}})
    assert len(units) == 2
    u1, u2 = units
    assert u1["fact_type"] == "tendering.lot_opportunity"
    assert u1["subject"] == {"id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXO1", "version": 1, "part_id": "lot_01JA8ZXXXXXXXXXXXXXXXXXXX1"}
    assert "part_id" not in u2["subject"] and u2["display"]["lot_key"] == "02"
    assert u1["fields"]["stage"] == "announced" and u1["display"]["stage"] == "announced"
    assert u1["fields"]["method"] == "open_tender" and u1["display"]["method"] == "open_tender"
    assert u1["display"]["deadline_at"] == "2026-12-20T09:30:00+08:00"
    assert u1["fields"]["categories"] == [{"scheme": "industry:med", "code": "CAT-MED-US"}]
    assert u1["display"]["categories"] == ["CAT-MED-US"]
    assert u1["display"]["subject_categories"] == ["medical_equipment"]
    # Unmapped grade_required must omit code on u1.fields.requirements[1]; single-lot leakage absent on u2.
    assert u1["fields"]["requirements"][0]["code"] == "Q-MED-2" and "code" not in u1["fields"]["requirements"][1]
    assert "categories" not in u2["fields"] and "budget" not in u2["fields"]

    # Every one of the 13 opportunity notice types produces units with its _OPPORTUNITY_NOTICE_MAP stage; 'ending' yields [].
    single_lot = {**base_notice, "lots": [base_notice["lots"][0]]}
    for ntype, (expected_stage, _evt) in _OPPORTUNITY_NOTICE_MAP.items():
        u = lot_opportunity_units({**single_lot, "notice_type": ntype})
        assert len(u) == 1 and u[0]["fields"]["stage"] == expected_stage and u[0]["display"]["notice_type"] == ntype
    assert lot_opportunity_units({**single_lot, "notice_type": "ending"}) == []

    # Dispatcher covers both opportunity notices and bid_result notices cleanly.
    assert len(fact_units(base_notice, topic_context={}, project_context={"id": "pp_01JA8ZXXXXXXXXXXXXXXXXXXX1"})) == 2
    assert fact_units({"id": "ntc_x", "version": 1, "notice_type": "award", "lots": []}) == []

    # Full FactUnitsPage schema validation against openapi.yaml.
    openapi_doc = yaml.safe_load((REPO / "contracts/apis/data-api/openapi.yaml").read_text())
    page_schema = copy.deepcopy(openapi_doc["components"]["schemas"]["FactUnitsPage"])
    page_schema["components"] = copy.deepcopy(openapi_doc["components"])
    page_payload = {"basis": {"view": "current", "recorded_cutoff": None}, "next_cursor": None, "items": units}
    assert not list(jsonschema.Draft202012Validator(page_schema).iter_errors(page_payload))

    # Schema-compliant notice.schema.json shape ($defs/lot_section.name & $defs/category without prov):
    schema_compliant = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXO2",
        "version": 1,
        "notice_type": "tender",
        "published_at": {"value": "2026-12-01T08:00:00+08:00"},
        "title": {"value": "规范结构多包招标公告"},
        "location": {"code": "330106"},
        "lots": [
            {
                "lot_key": "01",
                "name": {"value": "检验设备标段"},
                "items": [{
                    "name": {"value": "全自动生化分析仪", "prov": {"confidence": 0.95, "method": "model", "suspect": True}},
                    "categories": [{"scheme": "industry:med", "scheme_version": "1.0", "code": "CAT-MED-LAB", "confidence": 0.88}],
                }],
            },
            {"lot_key": "02", "name": {"value": "影像设备标段"}},
        ],
    }
    schema_units = lot_opportunity_units(schema_compliant)
    assert len(schema_units) == 2
    assert schema_units[0]["display"]["title"] == "规范结构多包招标公告（检验设备标段）"
    assert schema_units[0]["evidence"]["fact.categories"] == {"confidence": 0.88, "method": "model", "suspect": True}
    assert not list(jsonschema.Draft202012Validator(page_schema).iter_errors(
        {"basis": {"view": "current", "recorded_cutoff": None}, "next_cursor": None, "items": schema_units}
    ))


def test_notice_watch_units_and_fact_units_lifecycle():
    import jsonschema
    import yaml

    from miaoqia.domain_intelligence.domain.views import fact_units, notice_watch_units

    contract_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXC1",
        "version": 2,
        "notice_type": "contract",
        "title": {"value": "医院彩超采购合同公告"},
        "location": {"code": "330106"},
        "buyer": {"name_raw": "杭州市第一人民医院", "org_id": "org_01JA8ZXXXXXXXXXXXXXXXXXXX1"},
        "subject_categories": [{"category": {"code": "medical_equipment"}, "prov": {"confidence": 0.9, "method": "rule"}}],
        "contract": {
            "supplier": {"name_raw": "杭州迈瑞代理商", "org_id": "org_01JA8ZXXXXXXXXXXXXXXXXXXX2"},
            "amount_kind": "contract",
            "amount": {"value": "1650000", "currency": "CNY"},
            "items": [{"name": {"value": "便携式彩超"}, "brand_required": {"value": "迈瑞"}}],
        },
    }
    termination_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXT1",
        "version": 1,
        "notice_type": "termination",
        "title": {"value": "医院检验设备采购终止公告"},
        "ending": {"reason": {"value": "因有效投标人不足三家，本项目终止采购。"}},
    }
    failure_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXF1",
        "version": 1,
        "notice_type": "failure",
        "title": {"value": "监护仪废标公告"},
        "ending": {"reason": {"value": "通过实质性审查的供应商不足三家，予以废标。"}},
    }
    acceptance_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXA9",
        "version": 1,
        "notice_type": "acceptance",
        "title": {"value": "心电监护验收公告"},
        "acceptance": {"result": "partial", "scope": {"value": "第一标段已完成部分验收"}},
    }

    c_units = fact_units(contract_fact, project_context={"id": "pp_01JA8ZXXXXXXXXXXXXXXXXXXX1", "version": 1})
    t_units = fact_units(termination_fact)
    f_units = fact_units(failure_fact)
    a_units = fact_units(acceptance_fact)
    assert len(c_units) == 1 and len(t_units) == 1 and len(f_units) == 1 and len(a_units) == 1
    assert c_units[0]["fact_type"] == "tendering.notice"
    assert c_units[0]["fields"]["stage"] == "contracted"
    assert c_units[0]["fields"]["winner"]["name_raw"] == "杭州迈瑞代理商"
    assert c_units[0]["display"]["amount_cny"] == 1650000
    assert c_units[0]["display"]["subject_categories"] == ["medical_equipment"]
    assert t_units[0]["fields"]["stage"] == "terminated" and "不足三家" in t_units[0]["fields"]["summary"]
    assert f_units[0]["fields"]["stage"] == "failed" and "废标" in f_units[0]["fields"]["summary"]
    assert a_units[0]["fields"]["stage"] == "partially_accepted" and a_units[0]["fields"]["acceptance_result"] == "partial"
    assert notice_watch_units({"id": "ntc_x", "version": 1, "notice_type": "tender"}) == []

    openapi_doc = yaml.safe_load((REPO / "contracts/apis/data-api/openapi.yaml").read_text())
    page_schema = copy.deepcopy(openapi_doc["components"]["schemas"]["FactUnitsPage"])
    page_schema["components"] = copy.deepcopy(openapi_doc["components"])
    for unit_list in (c_units, t_units, f_units, a_units):
        assert not list(jsonschema.Draft202012Validator(page_schema).iter_errors(
            {"basis": {"view": "current", "recorded_cutoff": None}, "next_cursor": None, "items": unit_list}
        ))


def test_wave4b_watch_filter_display_fields_projected():
    import jsonschema
    import yaml

    from miaoqia.domain_intelligence.domain.views import (
        bid_result_units,
        lot_opportunity_units,
        notice_watch_units,
    )

    tender_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXW1",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某市政道路工程EPC总承包招标公告"},
        "location": {"code": "340100"},
        "procurement_category": "works",
        "lots": [{
            "lot_key": "01",
            "consortium_allowed": True,
            "budget": {"value": "12000000", "currency": "CNY"},
        }],
    }
    opp_units = lot_opportunity_units(tender_fact, project_context={"id": "pp_01JA8ZXXXXXXXXXXXXXXXXXXX1", "stage": "amended"})
    assert len(opp_units) == 1
    opp_disp = opp_units[0]["display"]
    assert opp_disp["procurement_category"] == "works"
    assert opp_disp["project_stage"] == "amended"
    assert opp_disp["consortium_allowed"] is True

    award_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXW2",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某医疗设备采购中标结果公告"},
        "procurement_category": "goods",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "id": "res_01JA8ZXXXXXXXXXXXXXXXXXXX1",
                "stage": "award",
                "is_winner": True,
                "result_kind": "contract_award",
                "bidder": {"name_raw": "合肥医疗器械有限公司"},
            }],
        }],
    }
    res_units = bid_result_units(award_fact)
    assert len(res_units) == 1
    res_disp = res_units[0]["display"]
    assert res_disp["procurement_category"] == "goods"
    assert res_disp["project_stage"] == "awarded"

    contract_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXW3",
        "version": 1,
        "notice_type": "contract",
        "title": {"value": "某信息化运维服务合同公告"},
        "procurement_category": "services",
    }
    watch_units = notice_watch_units(contract_fact)
    assert len(watch_units) == 1
    assert watch_units[0]["display"]["procurement_category"] == "services"
    assert watch_units[0]["display"]["project_stage"] == "contracted"

    openapi_doc = yaml.safe_load((REPO / "contracts/apis/data-api/openapi.yaml").read_text())
    for schema_name, items in (
        ("FactUnitsPage", opp_units + watch_units),
        ("BidResultPage", res_units),
    ):
        schema = copy.deepcopy(openapi_doc["components"]["schemas"][schema_name])
        schema["components"] = copy.deepcopy(openapi_doc["components"])
        assert not list(jsonschema.Draft202012Validator(schema).iter_errors(
            {"basis": {"view": "current", "recorded_cutoff": None}, "next_cursor": None, "items": items}
        ))


def test_wave7b_views_prefer_max_price_display_and_suppress_tiny_budget():
    """Wave 7B: lot_opportunity_units suppresses <1000 budgets and prefers max_price on single-lot total-investment display."""
    from miaoqia.domain_intelligence.domain.views import lot_opportunity_units

    tiny_budget_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXW7",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "测试低错预算剔除招标公告"},
        "lots": [{"lot_key": "1", "budget": {"value": "84.867", "currency": "CNY", "raw": "￥84.867"}}],
    }
    u_tiny = lot_opportunity_units(tiny_budget_fact)[0]
    assert "budget" not in u_tiny["fields"]
    assert "amount_cny" not in u_tiny["display"]

    invest_fact = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXW8",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某园区项目总投资与控制价对比招标公告"},
        "budget": {"value": "5000000", "currency": "CNY", "raw": "总投资500万元"},
        "max_price": {"value": "4500000", "currency": "CNY", "raw": "450万元"},
        "lots": [{"lot_key": "1"}],
    }
    u_inv = lot_opportunity_units(invest_fact)[0]
    # Strict separation of fields.budget & fields.max_price preserved, while display shows control price 4500000
    assert u_inv["fields"]["budget"]["value"] == "5000000"
    assert u_inv["fields"]["max_price"]["value"] == "4500000"
    assert u_inv["display"]["amount_cny"] == 4500000

    works_ctrl = {
        "id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXW9",
        "version": 1,
        "notice_type": "tender",
        "procurement_category": "works",
        "title": {"value": "某特大桥主体工程施工招标公告"},
        "budget": {"value": "1081227800", "currency": "CNY", "raw": "108122.78万元"},
        "max_price": {"value": "728087300", "currency": "CNY", "raw": "最高限价72808.73万元"},
        "lots": [{"lot_key": "1"}],
    }
    u_wk = lot_opportunity_units(works_ctrl)[0]
    assert u_wk["fields"]["budget"]["value"] == "1081227800"
    assert u_wk["display"]["amount_cny"] == 728087300


def test_queries_org_mention_facts_batch_real_pg(plane):
    """Real-PG verification of Queries.org_mention_facts_batch filtering, classification, cutoff, and cluster linking."""
    from datetime import datetime, timezone
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.kernel import ids

    _, dom_db, _, _, _ = plane
    q = Queries(dom_db)
    t_early = datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc)
    t_late = datetime(2026, 11, 20, 1, 0, tzinfo=timezone.utc)

    f_pub = ids.new("ntc")
    f_nonpub = ids.new("ntc")
    f_wrongsrc = ids.new("ntc")
    pp_id = ids.new("pp")
    snp_id = ids.new("snp")
    exr_id = ids.new("exr")

    pub_doc = {
        "id": f_pub,
        "version": 1,
        "info_domain": "INF-PROC",
        "object_type": "tendering.notice",
        "classification": "public",
        "notice_type": "award",
        "title": {"value": "螺旋CT采购中标公告"},
        "published_at": {"value": "2026-11-09T08:00:00Z"},
        "location": {"code": "330106"},
        "award_amount": {"value": "3200000", "currency": "CNY"},
        "lots": [{"lot_key": "1", "items": [{"categories": [{"code": "medical_equipment"}], "brand_required": {"value": "UIH"}}]}],
    }
    nonpub_doc = {**pub_doc, "id": f_nonpub, "classification": "restricted"}
    wrongsrc_doc = {**pub_doc, "id": f_wrongsrc}

    with reqctx.use(reqctx.service("org-mention-test")), dom_db.tx() as conn:
        for fid, src, doc, tags, rec_at in (
            (f_pub, "zhejiang-zfcg", pub_doc, ["public:zhejiang-zfcg"], t_early),
            (f_nonpub, "zhejiang-zfcg", nonpub_doc, ["public:zhejiang-zfcg"], t_early),
            (f_wrongsrc, "other-source", wrongsrc_doc, ["public:other-source"], t_late),
        ):
            conn.execute(
                text("""
                    INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                    VALUES (:fid, 'INF-PROC', 'tendering.notice', :src, :sk, 0, 1)
                """),
                {"fid": fid, "src": src, "sk": f"notice:{fid}"},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_versions(
                        fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref,
                        changed_fields, rights_tags, observed_at, recorded_at
                    ) VALUES (
                        :fid, 1, CAST(:content AS jsonb), :vh, '1.3.0', :snp, :exr,
                        '["/title"]'::jsonb, CAST(:tags AS jsonb), :obs, :rec
                    )
                """),
                {
                    "fid": fid,
                    "content": json.dumps(doc, ensure_ascii=False),
                    "vh": "sha256:" + "a" * 64,
                    "snp": snp_id,
                    "exr": exr_id,
                    "tags": json.dumps(tags),
                    "obs": rec_at,
                    "rec": rec_at,
                },
            )
        conn.execute(
            text("""
                INSERT INTO dom_proc_notices_current(
                    fact_id, current_version, source_id, notice_type, project_id, title,
                    published_at, published_at_source, published_at_estimated, first_observed_at, observed_at, recorded_at
                ) VALUES (
                    :fid, 1, 'zhejiang-zfcg', 'award', :pp_id, '螺旋CT采购中标公告',
                    :ts, 'notice_body', false, :ts, :ts, :ts
                )
            """),
            {"fid": f_pub, "pp_id": pp_id, "ts": t_early},
        )

    with reqctx.use(reqctx.Context(reqctx.Principal("u1", "user"), "tnt_1", "cell-01", "interactive")):
        # Empty allowed_sources fails closed.
        assert q.org_mention_facts_batch([(f_pub, 1)], allowed_sources=frozenset()) == {}

        # Current read: filters out non-public and wrong-source notices and hydrates procurement_project_id.
        out = q.org_mention_facts_batch(
            [(f_pub, 1), (f_nonpub, 1), (f_wrongsrc, 1)],
            allowed_sources=frozenset({"zhejiang-zfcg"}),
            recorded_cutoff=None,
        )
        assert list(out.keys()) == [f_pub]
        meta = out[f_pub]
        assert meta["title"] == "螺旋CT采购中标公告"
        assert meta["procurement_project_id"] == pp_id
        assert meta["award_amount_cny"] == 3200000.0
        assert meta["categories"] == ["medical_equipment"]
        assert meta["brands"] == ["联影"]

        # Known-at cutoff read omits mutable current project_id and excludes records after cutoff.
        out_cut = q.org_mention_facts_batch(
            [(f_pub, 1), (f_nonpub, 1), (f_wrongsrc, 1)],
            allowed_sources=frozenset({"zhejiang-zfcg"}),
            recorded_cutoff=t_late,
        )
        assert list(out_cut.keys()) == [f_pub]
        assert "procurement_project_id" not in out_cut[f_pub]

        # Earlier cutoff hides f_pub recorded at t_early > t_before.
        t_before = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        assert q.org_mention_facts_batch([(f_pub, 1)], allowed_sources=frozenset({"zhejiang-zfcg"}), recorded_cutoff=t_before) == {}


def test_b2_two_grain_org_queries_award_history_stats_and_brands(plane):
    """Milestone B2.1: direct Two-Grain SQL Queries (counts, won/procured history, statistics, brand isolation/inheritance/OEM)."""
    from datetime import datetime, timezone
    from miaoqia.domain_intelligence.application.award_lines import recompute_cluster_award_lines, sync_award_lines_for_notice
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.kernel import ids
    from miaoqia.sdk.canon import org_profile_key, owner_brands_for_org, public_org_id_for

    _, dom_db, _, _, dom_cfg = plane
    q = Queries(dom_db)
    ts_early = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    ts_mid = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)
    ts_late = datetime(2026, 12, 12, 2, 0, tzinfo=timezone.utc)

    hw_name = "华为技术有限公司"
    hw_uscc = "914403001922038216"
    hw_uscc_oid = public_org_id_for(org_profile_key(hw_name, hw_uscc))
    hw_name_oid = public_org_id_for(org_profile_key(hw_name, None))
    partner_name = "神州数码系统集成服务有限公司"
    partner_oid = public_org_id_for(org_profile_key(partner_name, None))
    buyer_a = "杭州市第一人民医院"
    buyer_b = "浙江大学医学院附属医院"
    buyer_b_oid = public_org_id_for(org_profile_key(buyer_b, None))
    mr_name = "深圳迈瑞生物医疗电子股份有限公司"
    mr_oid = public_org_id_for(org_profile_key(mr_name, "914403007084678371"))

    ev = "ev_01W18C10000000000000000001"
    f_multi = ids.new("ntc")
    f_cons = ids.new("ntc")
    f_sup = ids.new("ntc")
    f_tend_inh = ids.new("ntc")
    f_aw_inh = ids.new("ntc")
    f_mr_ch = ids.new("ntc")
    f_revoked = ids.new("ntc")

    pcl_multi = ids.new("pcl")
    pcl_cons = ids.new("pcl")
    pcl_sup = ids.new("pcl")
    pcl_inh = ids.new("pcl")
    pcl_mr = ids.new("pcl")
    pcl_rev = ids.new("pcl")
    pp = ids.new("pp")

    docs = [
        (
            f_multi, "zhejiang-zfcg", "award", pcl_multi, ts_late, "杭州市政务云两标段采购中标公告", buyer_a, 10000000, 8000000,
            {
                "id": f_multi, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
                "classification": "public", "notice_type": "award", "project_stage": "awarded",
                "procurement_category": "goods",
                "title": {"value": "杭州市政务云两标段采购中标公告", "prov": {"evidence_ref": ev}},
                "buyer": {"name_raw": buyer_a, "prov": {"evidence_ref": ev}},
                "location": {"region_code": "330100", "prov": {"evidence_ref": ev}},
                "budget": {"value": "10000000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                "published_at": {"value": "2026-12-12T01:00:00Z", "prov": {"evidence_ref": ev}},
                "observed_at": "2026-12-12T02:00:00Z", "recorded_at": "2026-12-12T02:01:00Z",
                "lots": [
                    {
                        "lot_key": "1", "name": {"value": "一标段硬件", "prov": {"evidence_ref": ev}},
                        "bid_results": [{
                            "stage": "award", "is_winner": True, "price_kind": "total",
                            "bidder": {"name_raw": hw_name, "uscc": hw_uscc, "prov": {"evidence_ref": ev}},
                            "price": {"value": "5000000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                            "awarded_items": [{"name": {"value": "服务器", "prov": {"evidence_ref": ev}}, "brand": {"value": "华为", "prov": {"evidence_ref": ev}}}],
                        }],
                    },
                    {
                        "lot_key": "2", "name": {"value": "二标段网络", "prov": {"evidence_ref": ev}},
                        "bid_results": [{
                            "stage": "award", "is_winner": True, "price_kind": "total",
                            "bidder": {"name_raw": hw_name},  # Intentional no-USCC & no-ev_ref on lot 2 to test sibling IDs & fallback
                            "price": {"value": "3000000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                        }],
                    },
                ],
            },
        ),
        (
            f_cons, "zhejiang-zfcg", "award", pcl_cons, ts_mid, "省级数字平台联合体中标公告", f"{buyer_a}、{buyer_b}", None, 6000000,
            {
                "id": f_cons, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
                "classification": "public", "notice_type": "award",
                "procurement_category": "services",
                "title": {"value": "省级数字平台联合体中标公告", "prov": {"evidence_ref": ev}},
                "buyer": {"name_raw": f"{buyer_a}、{buyer_b}", "prov": {"evidence_ref": ev}},
                "location": {"region_code": "330100", "prov": {"evidence_ref": ev}},
                "published_at": {"value": "2026-12-10T01:00:00Z", "prov": {"evidence_ref": ev}},
                "observed_at": "2026-12-10T02:00:00Z", "recorded_at": "2026-12-10T02:01:00Z",
                "lots": [{
                    "lot_key": "1",
                    "bid_results": [{
                        "stage": "award", "is_winner": True, "price_kind": "total",
                        "bidder": {"name_raw": f"{partner_name}（联合体牵头人）", "prov": {"evidence_ref": ev}},
                        "consortium_members": [
                            {"name_raw": partner_name, "prov": {"evidence_ref": ev}},
                            {"name_raw": hw_name, "uscc": hw_uscc, "prov": {"evidence_ref": ev}},
                        ],
                        "price": {"value": "6000000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                    }],
                }],
            },
        ),
        (
            f_sup, "zhejiang-zfcg", "contract", pcl_sup, ts_early, "独立运维合同公告", buyer_b, 2000000, 1200000,
            {
                "id": f_sup, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
                "classification": "public", "notice_type": "contract",
                "procurement_category": "services",
                "title": {"value": "独立运维合同公告", "prov": {"evidence_ref": ev}},
                "buyer": {"name_raw": buyer_b, "prov": {"evidence_ref": ev}},
                "location": {"region_code": "330200", "prov": {"evidence_ref": ev}},
                "budget": {"value": "2000000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                "published_at": {"value": "2026-12-01T01:00:00Z", "prov": {"evidence_ref": ev}},
                "observed_at": "2026-12-01T02:00:00Z", "recorded_at": "2026-12-01T02:01:00Z",
                "contract": {
                    "supplier": {"name_raw": hw_name, "prov": {"evidence_ref": ev}},
                    "amount": {"value": "1200000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                },
            },
        ),
        (
            f_tend_inh, "zhejiang-zfcg", "tender", pcl_inh, ts_early, "医疗迈瑞超声招标公告", buyer_a, 1500000, None,
            {
                "id": f_tend_inh, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
                "classification": "public", "notice_type": "tender", "procurement_category": "goods",
                "title": {"value": "医疗迈瑞超声招标公告", "prov": {"evidence_ref": ev}},
                "buyer": {"name_raw": buyer_a, "prov": {"evidence_ref": ev}},
                "location": {"region_code": "330100", "prov": {"evidence_ref": ev}},
                "budget": {"value": "1500000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                "published_at": {"value": "2026-12-01T01:00:00Z", "prov": {"evidence_ref": ev}},
                "observed_at": "2026-12-01T02:00:00Z", "recorded_at": "2026-12-01T02:01:00Z",
                "lots": [{"lot_key": "1", "items": [
                    {"name": {"value": "彩超", "prov": {"evidence_ref": ev}}, "brand_required": {"value": "迈瑞", "prov": {"evidence_ref": ev}},
                     "categories": [{"category": {"code": "medical_equipment"}}]},
                ]}],
            },
        ),
        (
            f_aw_inh, "zhejiang-zfcg", "award", pcl_inh, ts_mid, "医疗超声中标公告", buyer_a, None, 1400000,
            {
                "id": f_aw_inh, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
                "classification": "public", "notice_type": "award", "procurement_category": "goods",
                "title": {"value": "医疗超声中标公告", "prov": {"evidence_ref": ev}},
                "buyer": {"name_raw": buyer_a, "prov": {"evidence_ref": ev}},
                "location": {"region_code": "330100", "prov": {"evidence_ref": ev}},
                "published_at": {"value": "2026-12-10T01:00:00Z", "prov": {"evidence_ref": ev}},
                "observed_at": "2026-12-10T02:00:00Z", "recorded_at": "2026-12-10T02:01:00Z",
                "lots": [{"lot_key": "1", "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "bidder": {"name_raw": partner_name, "prov": {"evidence_ref": ev}},
                    "price": {"value": "1400000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                }]}],
            },
        ),
        (
            f_mr_ch, "zhejiang-zfcg", "award", pcl_mr, ts_late, "医院迈瑞监护仪采购结果", buyer_b, None, 900000,
            {
                "id": f_mr_ch, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
                "classification": "public", "notice_type": "award", "procurement_category": "goods",
                "title": {"value": "医院迈瑞监护仪采购结果", "prov": {"evidence_ref": ev}},
                "buyer": {"name_raw": buyer_b, "prov": {"evidence_ref": ev}},
                "location": {"region_code": "330200", "prov": {"evidence_ref": ev}},
                "published_at": {"value": "2026-12-12T01:00:00Z", "prov": {"evidence_ref": ev}},
                "observed_at": "2026-12-12T02:00:00Z", "recorded_at": "2026-12-12T02:01:00Z",
                "lots": [{"lot_key": "1", "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "bidder": {"name_raw": "杭州经销公司", "prov": {"evidence_ref": ev}},
                    "price": {"value": "900000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                    "awarded_items": [{
                        "name": {"value": "监护仪", "prov": {"evidence_ref": ev}},
                        "brand": {"value": "迈瑞", "prov": {"evidence_ref": ev}},
                        "categories": [{"category": {"code": "medical_equipment"}}],
                    }],
                }]}],
            },
        ),
        (
            f_revoked, "revoked-src", "award", pcl_rev, ts_late, "未授权来源中标公告", buyer_b, None, 9999999,
            {
                "id": f_revoked, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
                "classification": "public", "notice_type": "award",
                "title": {"value": "未授权来源中标公告", "prov": {"evidence_ref": ev}},
                "buyer": {"name_raw": buyer_b, "prov": {"evidence_ref": ev}},
                "published_at": {"value": "2026-12-12T01:00:00Z", "prov": {"evidence_ref": ev}},
                "observed_at": "2026-12-12T02:00:00Z", "recorded_at": "2026-12-12T02:01:00Z",
                "lots": [{"lot_key": "1", "bid_results": [{
                    "stage": "award", "is_winner": True, "price_kind": "total",
                    "bidder": {"name_raw": hw_name, "uscc": hw_uscc, "prov": {"evidence_ref": ev}},
                    "price": {"value": "9999999", "currency": "CNY", "prov": {"evidence_ref": ev}},
                }]}],
            },
        ),
    ]

    with psycopg.connect(dom_cfg["owner"]) as c:
        created_cl: set[str] = set()
        for idx, (fid, sid, ntype, pcl, ts, title, b_raw, b_amt, aw_amt, doc) in enumerate(docs):
            c.execute(
                "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                "VALUES (%s, 'INF-PROC', 'tendering.notice', %s, %s, 0, 1)",
                (fid, sid, f"b2f-{idx}"),
            )
            c.execute(
                "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, %s::jsonb, %s, %s)",
                (fid, json.dumps(doc, ensure_ascii=False), "sha256:" + f"{idx:064x}", ids.new("snp"), ids.new("exr"), json.dumps([f"public:{sid}"]), ts, ts),
            )
            c.execute(
                "INSERT INTO dom_proc_notices_current(fact_id, current_version, source_id, notice_type, procurement_category, title, project_id, buyer_name, region_code, budget_cny, award_amount_cny, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated) "
                "VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'notice_body', false)",
                (fid, sid, ntype, doc.get("procurement_category", "goods"), title, pp, b_raw, (doc.get("location") or {}).get("region_code"), b_amt, aw_amt, ts, ts, ts, ts),
            )
            if pcl not in created_cl:
                created_cl.add(pcl)
                c.execute(
                    "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                    "VALUES (%s, %s, 'goods', '33', false, 1, %s)",
                    (pcl, f"cl-{pcl}", fid),
                )
            c.execute(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                "VALUES (%s, %s, %s, 2, 'title', 0.9)",
                (pcl, fid, sid),
            )
        c.commit()

    with reqctx.use(reqctx.service("test")), dom_db.tx() as conn:
        for fid, sid, _nt, pcl, _ts, _title, _b_raw, _b_amt, _aw_amt, doc in docs:
            sync_award_lines_for_notice(conn, doc, source_id=sid, cluster_id=pcl, project_id=pp, recompute_cluster=False)
        for pcl in {x[3] for x in docs}:
            recompute_cluster_award_lines(conn, pcl, excluded_sources=frozenset())

    srcs = frozenset({"zhejiang-zfcg"})
    hw_ids = [hw_uscc_oid, hw_name_oid]
    with reqctx.use(reqctx.Context(reqctx.Principal("u1", "user"), "tnt_1", "cell-01", "interactive")):
        # 1. Exact counts batch (USCC + sibling name_only, joint buyer via buyer_org_ids, revoked-src excluded)
        cnts = q.org_award_and_buyer_counts_batch(
            {"hw": hw_ids, "buyer_b": [buyer_b_oid]},
            allowed_sources=srcs,
        )
        assert cnts["hw"] == (3, 0)
        assert cnts["buyer_b"] == (0, 3)

        cnts_by_src = q.org_award_and_buyer_counts_by_sources(
            {"hw": hw_ids, "buyer_b": [buyer_b_oid], "unlisted": [buyer_b_oid]},
            allowed_sources_by_cid={
                "hw": frozenset({"zhejiang-zfcg"}),
                "buyer_b": frozenset({"zhejiang-zfcg", "revoked-src"}),
            },
        )
        assert cnts_by_src["hw"] == (3, 0)
        assert cnts_by_src["buyer_b"] == (0, 4)
        assert cnts_by_src["unlisted"] == (0, 0)

        # 2. won_history inline enrichment & multi-lot/consortium aggregation
        won = q.org_won_history_lines(hw_ids, allowed_sources=srcs, limit=20)
        assert len(won) == 3
        won_by_fid = {w["notice_id"]: w for w in won}
        assert f_revoked not in won_by_fid
        w_multi = won_by_fid[f_multi]
        assert w_multi["lot_count"] == 2
        assert "lot_name" not in w_multi
        assert w_multi["award_amount_cny"] == 8000000.0
        assert w_multi["pro_rata_amount_cny"] == 8000000.0
        assert w_multi["buyer_name"] == buyer_a
        assert w_multi["brands"] == ["华为"]
        assert w_multi["project_stage"] == "awarded"
        w_cons = won_by_fid[f_cons]
        assert w_cons["is_consortium"] is True
        assert w_cons["consortium_role"] == "member"
        assert w_cons["consortium_member_count"] == 2
        assert w_cons["pro_rata_amount_cny"] == 3000000.0

        # 3. procured_history via joint buyer_org_ids &&
        proc = q.org_procured_history_lines([buyer_b_oid], allowed_sources=srcs, limit=20)
        assert {p["notice_id"] for p in proc} == {f_cons, f_sup, f_mr_ch}
        assert all(p["lot_count"] == 1 for p in proc)

        # 4. statistics matches won/procured counts & amounts accurately
        st_hw = q.org_statistics_from_award_lines(hw_ids, allowed_sources=srcs)
        assert st_hw["award_count"] == 3
        assert st_hw["supplier_count"] == 1
        assert st_hw["solo_award_cny"] == 9200000.0
        assert st_hw["consortium_award_cny"] == 6000000.0
        assert st_hw["consortium_award_pro_rata_cny"] == 3000000.0
        assert st_hw["total_award_cny"] == 15200000.0
        st_b = q.org_statistics_from_award_lines([buyer_b_oid], allowed_sources=srcs)
        assert st_b["buyer_count"] == 3
        assert st_b["total_budget_cny"] == 2000000.0

        # 5. supplied_brands: cluster tender inheritance + OEM oem_channel
        sb_partner = q.org_supplied_brands_from_award_lines([partner_oid], owner_brands=[], allowed_sources=srcs)
        assert [(r["brand"], r["fact_id"]) for r in sb_partner["direct_rows"]] == [("迈瑞", f_aw_inh)]

        mr_brands = owner_brands_for_org(mr_name)
        assert "迈瑞" in mr_brands
        sb_mr = q.org_supplied_brands_from_award_lines([mr_oid], owner_brands=mr_brands, allowed_sources=srcs)
        assert sb_mr["direct_rows"] == []
        assert any(r["brand"] == "迈瑞" and r["notice_count"] == 1 for r in sb_mr["channel_rows"])

        # 6. org_summary_meta_from_award_lines: channel-only OEMs (Mindray & GE Healthcare)
        ge_name = "通用电气医疗系统贸易发展(上海)有限公司"
        ge_oid = ids.new("org")
        ge_brands = owner_brands_for_org(ge_name)
        assert "GE" in ge_brands

        # Mindray has 0 dom_award_lines rows, 1 active channel brand row in zhejiang-zfcg
        meta_mr_ok = q.org_summary_meta_from_award_lines([mr_oid], owner_brands=mr_brands, allowed_sources=srcs)
        assert meta_mr_ok["has_rows"] is True
        assert meta_mr_ok["latest_recorded_at"] == ts_late
        assert meta_mr_ok["channel_source_latest"] == {"zhejiang-zfcg": ts_late}

        # Fail-closed when channel source is not in allowed_sources
        meta_mr_denied = q.org_summary_meta_from_award_lines(
            [mr_oid], owner_brands=mr_brands, allowed_sources=frozenset({"other-src"}),
        )
        assert meta_mr_denied["has_rows"] is False
        assert meta_mr_denied["latest_recorded_at"] is None
        assert meta_mr_denied["channel_source_latest"] == {"zhejiang-zfcg": ts_late}

        # Temporal cutoff excludes brand rows recorded after cutoff
        from datetime import timedelta
        meta_mr_cut = q.org_summary_meta_from_award_lines(
            [mr_oid], owner_brands=mr_brands, allowed_sources=srcs,
            recorded_cutoff=ts_late - timedelta(seconds=1),
        )
        assert meta_mr_cut["has_rows"] is False
        assert meta_mr_cut["latest_recorded_at"] is None
        assert meta_mr_cut["channel_source_latest"] == {}

        # GE Healthcare with 1 active award brand row + 1 inactive/tender-only brand row (must ignore tender-only)
        f_ge_aw = ids.new("ntc")
        f_ge_ten = ids.new("ntc")
        pcl_ge_aw = ids.new("pcl")
        pcl_ge_ten = ids.new("pcl")
        ts_ge = datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc)
        ts_ge_ten = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
        ge_docs = [
            (
                f_ge_aw, "award", pcl_ge_aw, ts_ge, "省医院CT采购中标公告",
                {
                    "id": f_ge_aw, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
                    "classification": "public", "notice_type": "award",
                    "title": {"value": "省医院CT采购中标公告", "prov": {"evidence_ref": ev}},
                    "buyer": {"name_raw": buyer_a, "prov": {"evidence_ref": ev}},
                    "published_at": {"value": "2026-12-11T05:00:00Z", "prov": {"evidence_ref": ev}},
                    "observed_at": "2026-12-11T06:00:00Z", "recorded_at": "2026-12-11T06:00:00Z",
                    "lots": [{"lot_key": "1", "bid_results": [{
                        "stage": "award", "is_winner": True, "price_kind": "total",
                        "bidder": {"name_raw": "杭州经销公司", "prov": {"evidence_ref": ev}},
                        "price": {"value": "3500000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                        "awarded_items": [{"name": {"value": "CT", "prov": {"evidence_ref": ev}}, "brand": {"value": "GE", "prov": {"evidence_ref": ev}}}],
                    }]}],
                },
            ),
            (
                f_ge_ten, "tender", pcl_ge_ten, ts_ge_ten, "省医院MRI招标公告",
                {
                    "id": f_ge_ten, "version": 1, "info_domain": "INF-PROC", "object_type": "tendering.notice",
                    "classification": "public", "notice_type": "tender",
                    "title": {"value": "省医院MRI招标公告", "prov": {"evidence_ref": ev}},
                    "buyer": {"name_raw": buyer_a, "prov": {"evidence_ref": ev}},
                    "published_at": {"value": "2026-12-12T08:00:00Z", "prov": {"evidence_ref": ev}},
                    "observed_at": "2026-12-12T09:00:00Z", "recorded_at": "2026-12-12T09:00:00Z",
                    "lots": [{"lot_key": "1", "budget_cny": {"value": "5000000", "currency": "CNY", "prov": {"evidence_ref": ev}},
                              "awarded_items": [{"name": {"value": "MRI", "prov": {"evidence_ref": ev}}, "brand": {"value": "GE", "prov": {"evidence_ref": ev}}}]}],
                },
            ),
        ]
        with psycopg.connect(dom_cfg["owner"]) as c:
            for j, (fid, ntype, pcl, ts, title, doc) in enumerate(ge_docs):
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'zhejiang-zfcg', %s, 0, 1)",
                    (fid, f"ge-ch-{j}"),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 1, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:zhejiang-zfcg\"]'::jsonb, %s, %s)",
                    (fid, json.dumps(doc, ensure_ascii=False), "sha256:" + f"9{j:063x}", ids.new("snp"), ids.new("exr"), ts, ts),
                )
                c.execute(
                    "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                    "VALUES (%s, %s, 'goods', '33', false, 1, %s)",
                    (pcl, f"cl-{pcl}", fid),
                )
                c.execute(
                    "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                    "VALUES (%s, %s, 'zhejiang-zfcg', 2, 'title', 0.9)",
                    (pcl, fid),
                )
            c.commit()
        with dom_db.tx() as conn:
            for fid, _nt, pcl, _ts, _t, doc in ge_docs:
                sync_award_lines_for_notice(conn, doc, source_id="zhejiang-zfcg", cluster_id=pcl, project_id=pp, recompute_cluster=False)
                recompute_cluster_award_lines(conn, pcl, excluded_sources=frozenset())

        meta_ge = q.org_summary_meta_from_award_lines([ge_oid], owner_brands=ge_brands, allowed_sources=srcs)
        assert meta_ge["has_rows"] is True
        assert meta_ge["latest_recorded_at"] == ts_ge  # ignores tender-only ts_ge_ten


def test_ws4_amount_slot_policy_and_multilot_prefer_max_price():
    """WS4: NoticeAmountSlotPolicy blocks KV macro total investment, enables full-project multi-lot prefer_max_price, and passes categories."""
    from miaoqia.domain_intelligence.domain.notice_projection import extract_fact_amounts_cny
    from miaoqia.sdk.canon.amount_policy import NoticeAmountSlotPolicy

    # 1) KV-table label '项目总投资' rejected even with empty cell prefix and no max_price.
    assert NoticeAmountSlotPolicy.is_macro_total_investment_context("项目总投资", "", "") is True
    assert NoticeAmountSlotPolicy.is_macro_total_investment_context("工程概算", "", "") is True
    assert NoticeAmountSlotPolicy.is_macro_total_investment_context("本次招标预算金额", "", "") is False

    # 2) Multi-lot project with top-level full-project max_price prefers 718M over inflated 1.081B budget.
    ml_fact = {
        "id": "pp_01M91CEE4N7KZ9QF8PDT2DT52R",
        "title": {"value": "某市政配套道路建设工程项目"},
        "procurement_category": "works",
        "budget": {"value": "1081000000", "currency": "CNY", "raw": "项目总投资108100万元"},
        "max_price": {"value": "718000000", "currency": "CNY", "raw": "71800万元"},
        "lots": [
            {"lot_key": "1", "name": {"value": "标段一"}},
            {"lot_key": "2", "name": {"value": "标段二"}},
        ],
    }
    amts = extract_fact_amounts_cny(ml_fact)
    assert amts["effective_amount_cny"] == 718000000.0

    # 3) Multi-lot project where max_price comes from only 1 lot (NOT full project) must NOT override project budget.
    partial_mp_fact = {
        "id": "pp_01WS4PARTIALMP000000000000",
        "title": {"value": "某医院设备采购项目"},
        "procurement_category": "goods",
        "budget": {"value": "5000000", "currency": "CNY", "raw": "500万元"},
        "lots": [
            {"lot_key": "1", "max_price": {"value": "2000000", "currency": "CNY", "raw": "200万元"}},
            {"lot_key": "2"},
        ],
    }
    amts2 = extract_fact_amounts_cny(partial_mp_fact)
    assert amts2["effective_amount_cny"] == 5000000.0

    # 4) Category collector feeds subject_categories + item gov-procurement-catalog (no empty ()).
    cat_fact = {
        "id": "ntc_01WS4CATS00000000000000001",
        "notice_type": "tender",
        "title": {"value": "某园区综合配套改造"},
        "budget": {"value": "12000000", "currency": "CNY"},
        "max_price": {"value": "10000000", "currency": "CNY"},
        "lots": [{"lot_key": "1", "items": [{"categories": [{"scheme": "gov-procurement-catalog", "code": "B01010000"}]}]}],
    }
    amts3 = extract_fact_amounts_cny(cat_fact)
    assert amts3["effective_amount_cny"] == 10000000.0


def test_accept_snapshot_allows_active_snapshot_ref_when_progress_ahead(plane):
    """No-op seq=2 fetch bumped dom_snapshot_progress; overlay on active seq=1 snapshot_ref must still materialize."""
    from sqlalchemy import text

    _evd_db, dom_db, _pipeline, materializer, _dsns = plane
    _deliver(plane, [CORPUS / "official-award-20261014"])
    f1 = _facts(dom_db)[0]
    ref = _events(_evd_db, "evidence.extraction.revised.v1")[0]["data"]["revision_ref"]
    rev = materializer.extractions.revision(ref)

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        # Simulate a later no-op snapshot bumping dom_snapshot_progress to seq=2 while dom stays on rev.snapshot_ref (seq=1)
        conn.execute(
            text(
                "INSERT INTO dom_snapshot_progress (info_domain, source_id, source_key, snapshot_seq) "
                "VALUES (:d, :s, :k, :seq) "
                "ON CONFLICT (info_domain, source_id, source_key) DO UPDATE SET snapshot_seq = EXCLUDED.snapshot_seq"
            ),
            {"d": rev.pack_id, "s": rev.source_id, "k": rev.source_key, "seq": (rev.snapshot_seq or 1) + 1},
        )
        # Active snapshot_ref MUST be accepted
        assert materializer._accept_snapshot(conn, dataclasses.replace(rev, snapshot_seq=1)) is True
        # Superseded/different snapshot_ref MUST still be rejected
        assert materializer._accept_snapshot(
            conn,
            dataclasses.replace(rev, snapshot_ref="snp_" + "0" * 26, snapshot_seq=1),
        ) is False
        assert f1["id"]


def test_materialize_allows_historical_revision_only_when_effective_head(plane):
    """Content-addressed head rollback to an older exr_ must materialize as v3 when is_effective_head=True."""
    _evd_db, dom_db, _pipeline, materializer, _dsns = plane
    _deliver(plane, [CORPUS / "official-award-20261014"])
    v1 = _facts(dom_db)[0]
    ref_v1 = _events(_evd_db, "evidence.extraction.revised.v1")[0]["data"]["revision_ref"]
    rev_v1 = materializer.extractions.revision(ref_v1)

    # Write a newer v2 with modified price
    changed = copy.deepcopy(list(rev_v1.facts))
    changed[0]["lots"][0]["bid_results"][0]["price"]["value"] = "999999"
    rev_v2 = dataclasses.replace(rev_v1, id="exr_" + "2" * 26, facts=tuple(changed), is_effective_head=False)
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        materializer.materialize(conn, rev_v2)
    assert _facts(dom_db)[0]["version"] == 2
    assert _facts(dom_db)[0]["lots"][0]["bid_results"][0]["price"]["value"] == "999999"

    # Replaying rev_v1 with is_effective_head=False MUST be skipped (stale replay protection)
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        materializer.materialize(conn, dataclasses.replace(rev_v1, is_effective_head=False))
    assert _facts(dom_db)[0]["version"] == 2

    # Replaying rev_v1 with is_effective_head=True MUST materialize v3 restoring original clean price
    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        materializer.materialize(conn, dataclasses.replace(rev_v1, is_effective_head=True))
    v3 = _facts(dom_db)[0]
    assert v3["id"] == v1["id"]
    assert v3["version"] == 3
    assert v3["lots"][0]["bid_results"][0]["price"]["value"] == v1["lots"][0]["bid_results"][0]["price"]["value"]


